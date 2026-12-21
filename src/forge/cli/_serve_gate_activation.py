"""Daemon-side pre-dispatch approval gate (TASK-GATE-D659, Wave 2 / plan §D1).

This module holds the **first production call site of** ``gate_check``.
:func:`maybe_gate_build` runs inside the daemon's ``dispatch_build`` flow —
after ``record_pending_build`` mints the ``build_id`` but **before** any
bridge observer exists and before the sidecar run is launched (the R1
observer-lifecycle repair). Approve → the caller registers the observer and
launches; reject / expiry / hard-stop → terminal before any runner exists.

Honesty posture (ADR-ARCH-019 / ADR-ARCH-026, plan "Gate mechanics"): the
gate runs against :mod:`forge.gating.degraded`'s empty adjustments/rules
readers plus :func:`degraded_dispatch_gate_model`, which returns a static
``MANDATORY_HUMAN_APPROVAL`` decision. Priors are the exception: every
activation path reads ``parts.priors_reader`` (composed env-gated at serve
boot — the fleet-memory reader when memory is ON, ``EmptyPriorsReader``
otherwise), and retrieved priors ride the decision as *evidence* only.
Consequence: **every dispatched build pauses for phone approval** until
evidence-based gating lands (DF-009 "v1 never auto-approves" ratchet) —
exactly what JNB-107 needs.

Envelope contract (plan §D2): :class:`_MirroredApprovalPublisher` wraps the
publish step of :func:`forge.gating.wrappers._atomic_pause_and_publish` so the
AGENTS ``agents.approval.forge.{build_id}`` request publishes **first** (jarvis
must capture the ``request_id`` before the Slack post renders), then
``emitter.emit_paused(...)`` publishes ``pipeline.build-paused.{feature_id}``.
SQLite-before-wire is preserved untouched (the SQLite PAUSED row + request_id
are written by ``_atomic_pause_and_publish`` before either publish). Defer
re-publishes flow through the same wrapper, so each attempt gets a fresh
build-paused.

Restart recovery (:func:`rearm_paused_gates`, plan §D4.2) re-arms every PAUSED
build's approval round-trip on boot: per PAUSED row it starts
``await_and_dispatch`` (reusing the shipped four-step chain verbatim), CONFIRMS
the response subscription is live (arm-before-post), THEN re-emits the AGENTS
approval request (verbatim persisted ``request_id``, correlation stamped via the
recovery envelope builder) FIRST and the PIPELINE build-paused SECOND. On
approve it launches via the injected ``resume_launcher``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable

from forge.gating.degraded import (
    EmptyAdjustmentsReader,
    EmptyRulesReader,
    degraded_dispatch_gate_model,
    degraded_dispatch_gate_model_saying,
)
from forge.gating.wrappers import GateOutcome, await_and_dispatch, gate_check
from forge.lifecycle.persistence import (
    Build,
    SqliteLifecyclePersistence,
    StageLogEntry,
)
from forge.lifecycle.state_machine import (
    BuildState,
    InvalidTransitionError,
    transition_chain,
)
from forge.pipeline import BuildContext
from forge.planning.notifications import (
    BuildThreadReply,
    answer_build_thread,
    build_not_restarted_reply,
    build_refused_reply,
    build_started_reply,
    gate_ended_reason,
)
from forge.pipeline.merge_offer import (
    approval_subject_for,
    card_line_about_the_after_deploy_check,
    merge_request_id,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from nats_core.envelope import MessageEnvelope

    from forge.cli._serve_deps_gating import ApprovalGateParts
    from forge.gating.wrappers import GateRepository, PausedBuildSnapshot, StateMachine
    from forge.pipeline import PipelineLifecycleEmitter

logger = logging.getLogger(__name__)

__all__ = [
    "ALREADY_PAUSED",
    "HOLD_SLOT",
    "GateDispatchOutcome",
    "MergeCardNotPublished",
    "EXISTING_FILES_NAMED_ON_THE_CARD",
    "card_line_about_files_that_already_existed",
    "card_line_about_the_merge_check",
    "card_line_about_scope",
    "card_line_about_tests",
    "make_merge_card_publisher",
    "merge_card_words",
    "maybe_gate_build",
    "outcome_launches",
    "rearm_paused_gates",
]

#: Upper bound (seconds) on how long the boot sweep waits for a per-build
#: response subscription to arm before giving up on that build's re-emit.
#: Without a bound a per-build ``subscribe`` that raises (transient broker
#: error / closed conn) leaves ``armed`` unset, so ``await armed.wait()``
#: would block FOREVER — wedging the whole sweep and, with it, ``_run_serve``
#: boot (no dispatch, no healthz), unrecoverable without a kill and recurring
#: every restart for a persistently-bad row. On timeout the sweep logs, skips
#: that build's re-emit (arm-before-post: never post into a dead subscription),
#: and moves on; the next boot retries the still-PAUSED row.
_REARM_ARM_TIMEOUT_SECONDS: float = 10.0

#: Strong references to the per-build rearm background tasks. ``asyncio``
#: only keeps a weak reference to a bare :func:`asyncio.create_task` result,
#: so a rearmed await could be garbage-collected mid-pause without this set.
#: Each task removes itself via a done-callback (see :func:`_track_rearm_task`).
_REARM_TASKS: set["asyncio.Task[Any]"] = set()


def _track_rearm_task(task: "asyncio.Task[Any]") -> None:
    """Hold a strong reference to ``task`` until it completes."""
    _REARM_TASKS.add(task)
    task.add_done_callback(_REARM_TASKS.discard)


def _log_rearm_task_exception(task: "asyncio.Task[Any]") -> None:
    """Retrieve + log a background rearm task's exception so it is not orphaned.

    Without this, a ``_rearm_dispatch`` that dies (e.g. a per-build
    ``subscribe`` raising a transient broker error) leaves an unretrieved
    exception that asyncio surfaces as a noisy "Task exception was never
    retrieved" at GC. The arm-wait timeout already skipped the re-emit for
    that build (next boot retries the still-PAUSED row), so here we only
    surface the underlying cause. Cancelled tasks carry no error to retrieve.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "rearm_paused_gates: background task %s died: %s",
            task.get_name(),
            exc,
        )


#: The pre-dispatch gate always targets the autobuild runner subagent. These
#: are the plan "Gate mechanics" call constants — a fixed target rather than
#: a static stage registry (ADR-ARCH-019 compliant).
_GATE_STAGE_LABEL: str = "autobuild"
_GATE_TARGET_KIND: str = "subagent"
_GATE_TARGET_IDENTIFIER: str = "autobuild_runner"

#: ``stage_log.target_identifier`` of the row the merge-ready checkpoint
#: writes when its card goes out. Same target KIND as the pre-dispatch gate
#: (a subagent), different identifier, so the checkpoint's card and the
#: dispatch gate's are distinguishable in the build's own records. Two
#: readers key on it and neither may lose it: the one-card latch (a restart
#: mid-journey must never card twice) and the measure that counts how many
#: repairs the factory closed by itself.
_MERGE_CARD_TARGET_IDENTIFIER: str = "merge_ready_checkpoint"

#: ``stage_log.details_json`` key under which that row keeps the card's facts.
_MERGE_CARD_DETAILS_KEY: str = "merge_card"

#: :class:`GateOutcome` members that mean "permission granted — launch the
#: build". The remaining members (``FAILED`` / ``CANCELLED`` / ``TIMED_OUT``)
#: are terminal: the caller acks the queue slot and never launches.
_LAUNCH_OUTCOMES: frozenset[GateOutcome] = frozenset(
    {
        GateOutcome.AUTO_APPROVED,
        GateOutcome.RESUMED,
        GateOutcome.OVERRIDDEN,
    }
)


class GateDispatchOutcome:
    """Sentinel returned by :func:`maybe_gate_build` for the already-paused case.

    Distinct from every :class:`GateOutcome` member so the dispatch flow can
    tell "the gate already owns this build (a rearm/redelivery re-entry) —
    hold the slot, do not launch, do not ack" apart from a fresh gate result.
    Instances compare by identity; only :data:`ALREADY_PAUSED` is used.
    """

    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"GateDispatchOutcome.{self._name}"


#: The builds row was already PAUSED with a ``pending_approval_request_id``
#: when ``maybe_gate_build`` ran — the (Wave-3) rearm path owns it. The
#: dispatch flow must NOT start a second gate, NOT launch, and NOT ack (the
#: FEAT-FORGE-010 held-slot invariant).
ALREADY_PAUSED: GateDispatchOutcome = GateDispatchOutcome("ALREADY_PAUSED")

#: The gate committed the SQLite PAUSED row but a downstream step failed in a
#: way that must NOT surface as a build failure: the AGENTS approval publish
#: raised :class:`ApprovalPublishError` (transport down — the PAUSED row is
#: durable, rearm re-emits next boot), or a synthetic pre-gate hop lost the
#: optimistic-concurrency race to a concurrent terminal write (the other writer
#: is authoritative). Either way the dispatch flow holds the slot exactly like
#: :data:`ALREADY_PAUSED` — NO launch, NO ack, and crucially NO ``build-failed``
#: emit (which would be factually wrong for a PAUSED / already-terminal build).
HOLD_SLOT: GateDispatchOutcome = GateDispatchOutcome("HOLD_SLOT")


def outcome_launches(outcome: "GateOutcome | GateDispatchOutcome") -> bool:
    """Return True when ``outcome`` grants permission to launch the build."""
    return isinstance(outcome, GateOutcome) and outcome in _LAUNCH_OUTCOMES


# ---------------------------------------------------------------------------
# Mirrored approval publisher — AGENTS request FIRST, then build-paused.
# ---------------------------------------------------------------------------


class _MirroredApprovalPublisher:
    """Wrap an :class:`ApprovalPublisher` to also emit ``build-paused``.

    Satisfies ``forge.gating.wrappers.ApprovalPublisherProto`` (``publish_request``
    only). :func:`_atomic_pause_and_publish` calls ``publish_request`` as its
    wire step — after the SQLite PAUSED row + ``pending_approval_request_id``
    are committed. This wrapper turns that single call into the jarvis
    dual-envelope contract (plan §D2 / ground truth #8):

    1. publish the AGENTS ``agents.approval.forge.{build_id}`` request via the
       inner publisher (jarvis captures the ``request_id`` from it), THEN
    2. ``emitter.emit_paused(...)`` → ``pipeline.build-paused.{feature_id}``
       (the PIPELINE envelope that triggers the Slack post).

    Request BEFORE build-paused so jarvis has the ``request_id`` before the
    Slack message renders its buttons. The defer round-trip re-enters
    ``publish_request`` per attempt, so each attempt produces a fresh
    build-paused (jarvis ``chat.update`` supersede refreshes the buttons).
    """

    def __init__(
        self,
        inner: Any,
        *,
        emitter: "PipelineLifecycleEmitter",
        build_context: BuildContext,
        clock: Callable[[], datetime],
        amendment_pool: Any = None,
    ) -> None:
        self._amendment_pool = amendment_pool
        self._inner = inner
        self._emitter = emitter
        self._ctx = build_context
        self._clock = clock

    async def publish_request(self, envelope: "MessageEnvelope") -> None:
        if self._amendment_pool is not None:
            from forge.planning.requirement_amendment_store import project_approval
            envelope = project_approval(self._amendment_pool.connection, envelope)
        # 1. AGENTS approval request FIRST (jarvis captures request_id).
        await self._inner.publish_request(envelope)

        # 2. PIPELINE build-paused SECOND. Derive the emit fields from the
        #    just-published approval envelope so the two envelopes describe
        #    the same pause (details are the canonical eleven-key dict built
        #    by ``approval_publisher._build_approval_details``).
        payload: Any = envelope.payload if isinstance(envelope.payload, dict) else {}
        details: dict[str, Any] = (
            payload.get("details", {}) if isinstance(payload, dict) else {}
        )
        if not isinstance(details, dict):  # pragma: no cover - defensive
            details = {}

        await self._emitter.emit_paused(
            self._ctx,
            stage_label=details.get("stage_label", _GATE_STAGE_LABEL),
            gate_mode=details.get("gate_mode", "MANDATORY_HUMAN_APPROVAL"),
            coach_score=details.get("coach_score"),
            rationale=details.get("rationale", ""),
            approval_subject=f"agents.approval.forge.{self._ctx.build_id}",
            paused_at=self._clock().isoformat(),
        )


# ---------------------------------------------------------------------------
# The first production gate_check call site.
# ---------------------------------------------------------------------------


def _bind_amendment_transport(publisher: Any, subscriber: Any, pool: Any) -> None:
    if not hasattr(pool, "connection"):
        return
    from forge.planning.requirement_amendment_store import project_approval, accept_response, validate_response_identity
    publisher.amendment_projector = lambda envelope: project_approval(pool.connection, envelope)
    subscriber.amendment_identity_validator = lambda build_id, envelope, response, expected, additional: validate_response_identity(pool.connection, build_id, envelope, response, expected, additional)
    subscriber.amendment_validator = lambda build_id, envelope, response, expected, additional: accept_response(pool.connection, build_id, envelope, response, expected, additional)


def _planning_card_lines(sqlite_pool: Any, correlation_id: str | None) -> str | None:
    """The plain lines the planning run left for the build gate's card, in
    order: the line about files the plan names that the builder may not
    change (13 December 2026: first, so it is not lost in the notes below),
    the line about task names left as the planner wrote them (21 December
    2026), the repository line, the plan review line, then the planner's own notes
    for the approver (step 2, 26 October 2026: display only).
    ``None`` when there are
    none. A ledger that cannot answer is no line: a card line must never stop
    the gate."""
    lines: list[str] = []
    for name in (
        "read_planning_read_only_note",
        "read_planning_task_ids_note",
        "read_planning_repository_unavailable",
        "read_planning_plan_review_note",
        "read_planning_plan_advice_note",
    ):
        reader = getattr(sqlite_pool, name, None)
        try:
            line = reader(correlation_id) if callable(reader) else None
        except Exception:  # noqa: BLE001 — a card line must never stop the gate
            line = None
        if isinstance(line, str) and line.strip():
            lines.append(line.strip())
    return " ".join(lines) if lines else None


def _memory_grant_of(
    sqlite_pool: Any, forge_config: Any, build_id: str
) -> tuple[str | None, tuple[str, ...]]:
    """``(the build's recorded memory name, its repository's granted names)``.

    The name is the one the ledger recorded on the build
    (``read_memory_project``); the grant is the ``memory_projects`` of the
    build's repository's ``planning.sandboxes`` entry (design section 2.4a).
    Never raises: anything that cannot be read is "no name" or "no grant",
    and either one means the card reads no priors.
    """
    from forge.config.sandboxes import sandbox_for

    name: str | None = None
    repo: str | None = None
    try:
        reader = getattr(sqlite_pool, "read_memory_project", None)
        name = reader(build_id) if callable(reader) else None
        row = sqlite_pool.get_build_row(build_id)
        if row is not None:
            repo = str(getattr(row, "repo", "") or "").strip() or None
    except Exception as exc:  # noqa: BLE001 — a card never fails over its priors
        logger.warning(
            "maybe_gate_build: the memory name or repository of build_id=%s "
            "could not be read (%s: %s); its card reads no priors",
            build_id,
            type(exc).__name__,
            exc,
        )
        return None, ()
    entry = sandbox_for(forge_config, repo) if forge_config is not None else None
    granted = tuple(
        str(item) for item in (getattr(entry, "memory_projects", None) or ())
    )
    return (str(name).strip() or None) if name else None, granted


def advance_to_running(
    sqlite_pool: SqliteLifecyclePersistence,
    build_id: str,
    status: BuildState | None = None,
    *,
    who: str = "dispatch",
) -> bool:
    """Drive the builds row to RUNNING through the synthetic hops; False to hold the slot.

    QUEUED → PREPARING → RUNNING (or INTERRUPTED → PREPARING → RUNNING), via
    :func:`transition_chain`, the single producer of transition values. The
    approval gate does this before it pauses a build, and a mission feature's
    build does it before its runner launches (missions, 17 October 2026): a
    live build must never sit at QUEUED, or a redelivered build-queued message
    would be read as runless and launched a second time. Nothing to do for a
    row already RUNNING. A concurrent terminal write landing mid-chain makes a
    hop illegal (``InvalidTransitionError``) or lose the optimistic-concurrency
    race (0-row ``RuntimeError``); the other writer is authoritative, so the
    answer is False — hold the slot: no launch, no ack, no build-failed.
    """
    if status is None:
        status, _pending = _read_status_and_pending(sqlite_pool, build_id)
    try:
        for hop in transition_chain(
            Build(build_id=build_id, status=status), BuildState.RUNNING
        ):
            sqlite_pool.apply_transition(hop)
    except (InvalidTransitionError, RuntimeError) as exc:
        logger.warning(
            "%s: synthetic hop to RUNNING for build_id=%s failed (%s) — a "
            "concurrent terminal write is authoritative; holding the slot (no "
            "launch, no ack, no build-failed)",
            who,
            build_id,
            exc,
        )
        return False
    return True


async def maybe_gate_build(
    *,
    parts: "ApprovalGateParts",
    sqlite_pool: SqliteLifecyclePersistence,
    gate_repository: "GateRepository",
    gate_state_machine: "StateMachine",
    build_id: str,
    feature_id: str,
    correlation_id: str | None,
    clock: Callable[[], datetime],
    forge_config: Any = None,
) -> "GateOutcome | GateDispatchOutcome":
    """Run the pre-dispatch approval gate for one freshly-recorded build.

    The FIRST production caller of :func:`forge.gating.wrappers.gate_check`.

    Flow:

    1. **Idempotency pre-read** (plan §R2 belt): if the ``builds`` row is
       already PAUSED with a ``pending_approval_request_id`` this is a
       rearm / redelivery re-entry — return :data:`ALREADY_PAUSED` without
       starting a second gate (the rearm path owns it).
    2. Drive the builds row QUEUED → PREPARING → RUNNING via the synthetic
       transition chain (PAUSED is only legal from RUNNING; the gate's
       ``transition_to_paused`` → ``mark_paused`` does the final RUNNING →
       PAUSED hop). Composed via :func:`transition_chain` so the single
       producer of :class:`Transition` value objects is preserved.
    3. Assemble a per-build :class:`GateCheckDeps` around ``parts`` +
       the degraded collaborators, then swap the publisher for a
       :class:`_MirroredApprovalPublisher` so the pause emits the jarvis
       dual envelope in order.
    4. ``gate_check`` runs: the honest degraded posture pauses the build for
       ``MANDATORY_HUMAN_APPROVAL``, publishes the request, awaits Rich's
       response and dispatches it (resume / cancel / override / defer).

    Args:
        parts: The boot-scoped :class:`ApprovalGateParts` (publisher,
            subscriber, injector, emitter, expected_approver).
        sqlite_pool: The shared :class:`SqliteLifecyclePersistence` facade —
            source of the builds row read + the synthetic pre-gate hops.
        gate_repository: SQLite gate repository (owns ``stage_log``).
        gate_state_machine: SQLite gate state machine (owns ``builds.status``).
        build_id: The just-recorded build's identifier.
        feature_id: ``FEAT-XXXX`` of the build.
        correlation_id: The build's pipeline correlation id (stamped on the
            approval envelope + build-paused / build-resumed / build-cancelled).
        clock: Injected ``() -> datetime`` (UTC). Clock hygiene — never
            ``datetime.now()``.
        forge_config: The validated ``ForgeConfig``, for the build's
            repository's memory grant (its ``planning.sandboxes`` entry's
            ``memory_projects``, design section 2.4a). ``None`` grants
            nothing, so the card reads no priors.

    Returns:
        A :class:`GateOutcome` when the gate ran to a decision;
        :data:`ALREADY_PAUSED` when the row was already gated (hold the slot);
        or :data:`HOLD_SLOT` when the SQLite PAUSED row is durable but a
        downstream publish / concurrent-terminal hop failed (hold the slot, no
        launch, no ack, no build-failed — the rearm sweep recovers it).
    """
    # Local import breaks the composition-time import cycle
    # (_serve_deps_gating imports gating wrappers which import sqlite_adapters).
    from forge.cli._serve_deps_gating import make_gate_check_deps

    _bind_amendment_transport(parts.publisher, parts.subscriber, sqlite_pool)
    from forge.cli._serve_deps import build_requirement_amendment_admission
    preflight = build_requirement_amendment_admission(sqlite_pool, forge_config, validate_only=True)
    if preflight is not None:
        await preflight(build_id)

    # 1. Idempotency pre-read — a rearm / duplicate re-entry.
    status, pending_request_id = _read_status_and_pending(sqlite_pool, build_id)
    if status is BuildState.PAUSED and pending_request_id:
        logger.info(
            "maybe_gate_build: build_id=%s already PAUSED with "
            "pending_approval_request_id=%s — rearm path owns it; not "
            "starting a second gate (held slot)",
            build_id,
            pending_request_id,
        )
        return ALREADY_PAUSED

    # 2. Synthetic hops QUEUED → PREPARING → RUNNING (PAUSED is only legal
    #    from RUNNING). The gate's ``transition_to_paused`` does RUNNING →
    #    PAUSED. Empty when the row is already RUNNING (idempotent re-entry).
    #    A concurrent terminal write landing mid-chain makes a hop illegal
    #    (``InvalidTransitionError``) or lose the optimistic-concurrency race
    #    (0-row ``RuntimeError``). The other writer is authoritative — hold
    #    the slot rather than let the error escape to handle_message as a
    #    (factually wrong) build-failed.
    if not advance_to_running(sqlite_pool, build_id, status, who="maybe_gate_build"):
        return HOLD_SLOT

    # 3. Assemble per-build deps against the degraded collaborators.
    ctx = BuildContext(
        feature_id=feature_id,
        build_id=build_id,
        # correlation_id is a required BuildQueuedPayload field; the
        # None → "" coercion keeps the four-step correlation guard armed.
        correlation_id=correlation_id or "",
        wave_total=1,
    )
    # The card the person taps says, in plain words, when the plan behind
    # this build was written without the repository (the 1 October planner fix),
    # and when it is much bigger than the project's usual (6 October 2026):
    # the planning run recorded both lines on its approved plan.
    reasoning_model_call = degraded_dispatch_gate_model
    planning_lines = _planning_card_lines(sqlite_pool, correlation_id)
    if planning_lines:
        reasoning_model_call = degraded_dispatch_gate_model_saying(planning_lines)
    deps = make_gate_check_deps(
        parts,
        priors_reader=parts.priors_reader,
        adjustments_reader=EmptyAdjustmentsReader(),
        rules_reader=EmptyRulesReader(),
        repository=gate_repository,
        state_machine=gate_state_machine,
        reasoning_model_call=reasoning_model_call,
        ctx=ctx,
        clock=clock,
    )
    # Swap the raw approval publisher for the mirrored one so the pause
    # emits the AGENTS request AND the PIPELINE build-paused, in order. The
    # emitter is present on the production parts; when absent (unit tiers)
    # keep the raw publisher (approval request only, no build-paused).
    if parts.emitter is not None:
        deps.publisher = _MirroredApprovalPublisher(
            parts.publisher,
            emitter=parts.emitter,
            build_context=ctx,
            clock=clock,
            amendment_pool=sqlite_pool if hasattr(sqlite_pool, "connection") else None,
        )

    # 4. Run the gate. Degraded posture ⇒ MANDATORY_HUMAN_APPROVAL ⇒ pause.
    #    ``_atomic_pause_and_publish`` commits the SQLite PAUSED row + request_id
    #    BEFORE the wire publish (SQLite-before-wire), then publishes the AGENTS
    #    approval request. A transport failure there raises
    #    ``ApprovalPublishError`` AFTER the durable PAUSED row is committed
    #    (no-rollback contract) — hold the slot; the rearm sweep re-emits on the
    #    next boot. Letting it escape to handle_message would emit a
    #    (factually wrong) build-failed and prematurely ack a PAUSED build.
    from forge.adapters.nats.approval_publisher import ApprovalPublishError

    # The card's priors come only from this build's own memory, and only when
    # its repository was granted that name at registration (design section
    # 2.4a): the build's recorded name and the repository's grant go to the
    # reader, which searches nothing otherwise.
    memory_project, granted_memory_projects = _memory_grant_of(
        sqlite_pool, forge_config, build_id
    )

    try:
        outcome, _decision = await gate_check(
            deps=deps,
            build_id=build_id,
            feature_id=feature_id,
            stage_label=_GATE_STAGE_LABEL,
            target_kind=_GATE_TARGET_KIND,  # type: ignore[arg-type]
            target_identifier=_GATE_TARGET_IDENTIFIER,
            coach_score=None,
            criterion_breakdown={},
            detection_findings=[],
            attempt_count=0,
            memory_project=memory_project,
            granted_memory_projects=granted_memory_projects,
        )
    except ApprovalPublishError as exc:
        logger.warning(
            "maybe_gate_build: approval publish failed for build_id=%s (%s) — "
            "the SQLite PAUSED row is durable; holding the slot, rearm re-emits "
            "next boot (no launch, no ack, no build-failed)",
            build_id,
            exc,
        )
        return HOLD_SLOT
    logger.info(
        "maybe_gate_build: gate decided build_id=%s outcome=%s",
        build_id,
        outcome.value,
    )
    return outcome


# ---------------------------------------------------------------------------
# The merge-ready checkpoint's card — the card the merge press consumes.
# ---------------------------------------------------------------------------


class MergeCardNotPublished(RuntimeError):
    """Raised when the merge-ready checkpoint's card did not go out.

    The checkpoint treats a raise here as terminal and never asks again,
    which is what we want: every reason the offer refuses is either a
    missing fact (no builds row, no repository path, no correlation id, no
    commit to pin the merge to) or a card that is already on record for
    this build. None of them get better by trying a second time, and a
    second card for one merge word is the thing the whole one-card rule
    exists to prevent.

    ``card_reached_the_wire`` is ``False`` and says the one thing the
    checkpoint's record needs: NOTHING was published. Every refusal that
    raises this happens before the offer touches the wire, so the journey
    must write "no card was published, and here is why" rather than the
    hedge it writes for a raise mid-publish ("the card may be on the
    wire"). The checkpoint reads the attribute rather than this class, so
    it keeps its no-import-edge discipline.
    """

    card_reached_the_wire = False


def _names_the_files(files: "tuple[str, ...]") -> str:
    """The files to look in, said the way a person would say them.

    Three at most, then a count: a card that lists twenty file names is a
    card nobody reads to the end.
    """
    from forge.pipeline.merge_check_reading import shown_path

    shown = [shown_path(name) for name in files if str(name).strip()][:3]
    rest = len([name for name in files if str(name).strip()]) - len(shown)
    if not shown:
        return "its tests"
    named = shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]
    if rest > 0:
        named += f" and {rest} more file{'s' if rest != 1 else ''}"
    return named


def card_line_about_tests(counts: Any) -> str:
    """The ONE line about what this branch did to the repository's tests.

    Rich's ruling, 2026-09-10: ordinary unit tests are not fenced — legs
    write and change tests constantly and legitimately — so this REPORTS.
    The risk it reports on points one way: an assertion that quietly goes
    away makes bad code pass and no check goes red, so the card says what
    went away and invites the look before the merge word.

    Four shapes, and the quiet ones are kept short on purpose, because this
    line is read on every card:

    * something went away — what, how much, where, and "worth a look";
    * tests changed and nothing went away — said in a few words, never as a
      row of zeros;
    * no test touched at all — one short clause;
    * the branch's own diff could not be read here — said plainly, because a
      count nobody took must never read as a count of nothing.

    ``""`` when nobody counted, which is what every card looked like before
    this ruling.

    Whatever the shape, a test file that was already there before the branch
    and that it changed is NAMED (repair 2 part B, 12 October 2026). An
    existing test whose assertion was rewritten, or whose setup changed with
    no assertion touched at all, has moved what the passing result was
    measured against, and "changed 1 test file" alone would hide which.
    """
    if counts is None:
        return ""
    files = int(getattr(counts, "files_changed", 0) or 0)
    deleted = int(getattr(counts, "tests_deleted", 0) or 0)
    removed = int(getattr(counts, "assertions_removed", 0) or 0)
    existing = tuple(
        str(path) for path in (getattr(counts, "existing_files", ()) or ()) if str(path).strip()
    )
    if deleted or removed:
        said: list[str] = []
        if deleted:
            said.append(f"deleted {deleted} test{'s' if deleted != 1 else ''}")
        if removed:
            said.append(
                # "removed or changed": the count includes an assertion whose
                # words changed (a rewrite), and "removed" alone would say
                # something false about a rewritten check.
                f"removed or changed {removed} "
                f"assertion{'s' if removed != 1 else ''}"
            )
        named = tuple(getattr(counts, "files", ()) or ())
        where = _names_the_files(named)
        line = (
            f"This branch {' and '.join(said)} in {where} — worth a look "
            "before you merge."
        )
        also = tuple(path for path in existing if path not in named)
        if also:
            line += (
                f" It also changed {len(also)} test "
                f"file{'s' if len(also) != 1 else ''} that already existed: "
                f"{_names_the_files(also)}."
            )
        return line
    if not getattr(counts, "read_whole", True):
        if files:
            return (
                f"This branch changed {files} test file"
                f"{'s' if files != 1 else ''}, and what it changed in them "
                f"could not be read here.{_which_already_existed(existing, files)}"
            )
        return "What this branch changed in the tests could not be read here."
    if not files:
        return "This branch changed no test files."
    return (
        f"This branch changed {files} test file{'s' if files != 1 else ''} "
        f"and removed no tests or assertions.{_which_already_existed(existing, files)}"
    )


def _which_already_existed(existing: "tuple[str, ...]", files: int) -> str:
    """The sentence naming the changed test files that were already there.

    Starts with a space so it can follow the test line's own sentence, and is
    ``""`` when every changed test file is new.
    """
    if not existing:
        return ""
    names = _names_the_files(existing)
    if len(existing) >= files:
        if files == 1:
            return f" That file already existed: {names}."
        return f" All of them already existed: {names}."
    return f" {len(existing)} of them already existed: {names}."


#: How many files that already existed the card names. Every one is named up
#: to this bound, because here the names are the point: a changed dependency
#: file or a rewritten test is exactly what the person deciding needs to see,
#: and a short cut could hide one. Jarvis does not cut a long card, it splits
#: it into 2,900-character blocks, so the bound is only for readability: forty
#: ordinary paths are about one such block. Past it, the card says where the
#: complete list is, never a bare count.
EXISTING_FILES_NAMED_ON_THE_CARD: int = 40


def card_line_about_files_that_already_existed(report: Any) -> str:
    """The ONE line naming the files this branch changed that were already
    there (repair 2 part B, 12 October 2026).

    In the four-worker trial both builds that counted had rewritten an
    existing test and changed the dependency declarations, and the card
    showed only a passing suite. That suite was run WITH those changes, so it
    was not evidence that the original tests passed unchanged. This line says
    so, and names the files. It is disclosure only: it never stops a merge.

    ``report`` is the build's scope report (it carries
    ``files_that_already_existed``, read from the branch's own file list).
    Three shapes:

    * files that already existed were changed — how many, which (a test file
      marked as one, a deleted file as deleted), and what that means for any
      passing result on the card. Every file is named, test files first, then
      deleted files, then the rest. Only past
      :data:`EXISTING_FILES_NAMED_ON_THE_CARD` names does the card stop, and
      then it says exactly where the complete list is: the scope receipt the
      pass wrote (``report.receipt_path``), or the build's merge offer record
      when no receipt could be written;
    * the branch could not be read — said plainly, never as "nothing";
    * ``""`` when the branch only added files, or nobody read it at all.
    """
    if report is None:
        return ""
    if not bool(getattr(report, "read", False)):
        return (
            "Whether this branch changes files that already existed could not "
            "be read here, so any passing result on this card is not evidence "
            "that the original tests pass unchanged."
        )
    existing = list(getattr(report, "files_that_already_existed", ()) or ())
    if not existing:
        return ""
    read: list[tuple[str, bool, bool]] = []
    for item in existing:
        if isinstance(item, Mapping):
            read.append(
                (
                    str(item.get("path", "") or ""),
                    bool(item.get("is_test")),
                    bool(item.get("deleted")),
                )
            )
        else:
            read.append(
                (
                    str(getattr(item, "path", item) or ""),
                    bool(getattr(item, "is_test", False)),
                    bool(getattr(item, "deleted", False)),
                )
            )
    # TEST FILES FIRST, then deleted files, then the rest. git lists files in
    # path order, so a test file usually sorts late, and if a very long list
    # ever has to stop, the tests and deletions must not be what is left off.
    # The sort is stable, so each group keeps git's order.
    read.sort(key=lambda entry: (not entry[1], not entry[2]))
    from forge.pipeline.merge_check_reading import shown_path

    named: list[str] = []
    for path, is_test, deleted in read[:EXISTING_FILES_NAMED_ON_THE_CARD]:
        notes = (["a test file"] if is_test else []) + (["deleted"] if deleted else [])
        # A file name is shown, never obeyed (review R7).
        path = shown_path(path)
        named.append(f"{path} ({', '.join(notes)})" if notes else path)
    listing = ", ".join(named)
    count = len(existing)
    if count == 1:
        line = (
            f"This branch changes 1 file that already existed: {listing}. Any "
            "passing result on this card was measured with this change, so it "
            "is not evidence that the original tests pass unchanged."
        )
    else:
        line = (
            f"This branch changes {count} files that already existed"
            f"{'' if count <= len(named) else f' (the first {len(named)} named here)'}"
            f": {listing}. Any passing result on this card was measured with "
            "these changes, so it is not evidence that the original tests pass "
            "unchanged."
        )
    if not bool(getattr(report, "test_files_checked", True)):
        line += (
            " Which of these are test files could not be fully checked: this "
            "repository's own test settings could not be read in time, so only "
            "the usual test locations were used."
        )
    if count > len(named):
        where = shown_path(str(getattr(report, "receipt_path", "") or "").strip())
        line += (
            f" The complete list of all {count} is in {where}."
            if where
            else (
                f" The complete list of all {count} is kept on this build's "
                "merge offer record."
            )
        )
    return line


def card_line_about_scope(report: Any) -> str:
    """The ONE line about the files this build changed beyond its plan.

    The planner fix, 2026-09-15: files this build changed that no task
    document named. That is the blast radius; a sentence names no files, so
    "the plan did not name it" is the only test that says anything true.

    Facts, not verdicts (step 2, 26 October 2026): the lines about web
    addresses and capabilities "the request did not name" were deleted. They
    read an ``echo`` line and a file path as routes and CORS headers as
    permissions, and the card stated them as fact. The card's changed files
    and diff are what the person or the local merge judge reads.

    Four shapes:

    * something outside the plan — what, how much, where, and "worth a look";
    * nothing outside the plan — said in one short sentence;
    * the branch could not be read here — said plainly;
    * ``""`` when nobody counted, which is byte for byte the card that
      shipped before this existed.

    A count nobody took is never published as a count of nothing: when the
    plan named no files at all, that is simply left unsaid and the receipt
    carries the reason in ordinary words.
    """
    if report is None:
        return ""
    read = bool(getattr(report, "read", False))
    plan_read = bool(getattr(report, "plan_read", False))
    outside_the_plan = tuple(getattr(report, "files_the_plan_did_not_name", ()) or ())

    if read and plan_read and outside_the_plan:
        count = len(outside_the_plan)
        return (
            f"This build also changed {count} file"
            f"{'s' if count != 1 else ''} the plan did not name: "
            f"{_names_the_files(outside_the_plan)} — worth a look before you "
            "merge."
        )
    if not read:
        return "Which files this build changed could not be read here."
    if plan_read:
        return "Every file this build changed was named in the plan."
    return ""


def _named(paths: Sequence[str]) -> str:
    """``a``, ``a and b``, ``a, b and c``, each name as a person reads it."""
    from forge.pipeline.merge_check_reading import shown_path

    items = [shown_path(p) for p in paths]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def card_line_about_the_merge_check(reading: Mapping[str, Any] | None) -> str:
    """What the merge card says about the files that judge the merge, or ``""``.

    Design "The merge check uses main's copy of a check script the build
    changed" (15 October 2026), item 7. ``reading`` is the offer's
    ``merge_check_reading`` record. The words say only what the merge WILL
    run, and claim nothing about what ran anywhere else (review round 1,
    R2): at most one sentence per case. No reading, or nothing to say, is
    ``""``, and the card is byte for byte what it was.
    """
    if not isinstance(reading, Mapping):
        return ""
    if not reading.get("read"):
        at = str(reading.get("declared_at") or "").strip()
        where = f"main ({at[:10]})" if at else "main"
        return (
            f"Which files run the project's checks on {where} could not be read "
            "here, so this card cannot say whether the merge will use main's "
            "versions of any of them."
        )
    judges = [j for j in reading.get("judge_files") or [] if isinstance(j, Mapping)]

    # What the merge does with a judge file comes only from the target's own
    # tree (review R3): main's copy when it has the file, left out when it
    # does not. A record from before that carries no ``on_target`` reads as
    # the build's own change implies: added means left out.
    def on_target(j: Mapping[str, Any]) -> bool | None:
        if "on_target" in j:
            value = j.get("on_target")
            return None if value is None else bool(value)
        return j.get("how") != "added"

    # Only a judge file under the project's protected paths is checked with
    # main's copy (28 October 2026); the merge runs the build's own copy of
    # any other. A record from before carries no ``main_copy``.
    def own(j: Mapping[str, Any]) -> bool:
        return j.get("how") != "link" and j.get("main_copy") is False

    def paths(how: str, *roles: str, target: bool | None = True) -> list[str]:
        return [
            str(j.get("path"))
            for j in judges
            if j.get("how") == how
            and not own(j)
            and (not roles or j.get("role") in roles)
            and (j.get("how") == "link" or on_target(j) is target)
        ]

    sentences: list[str] = []
    for verb, hows, will in (
        ("changes", ("changed", "added"), "keep this build's version of"),
        ("deletes", ("deleted",), "run without"),
    ):
        mine = [str(j.get("path")) for j in judges if own(j) and j.get("how") in hows]
        if mine:
            many = len(mine) > 1
            sentences.append(
                f"This build {verb} {_named(mine)}, named by the project's declared "
                f"commands. {'They are' if many else 'It is'} not under the "
                f"project's protected paths, so the merge will {will} "
                f"{'them' if many else 'it'}."
            )
    checks = paths("changed", "check")
    if checks:
        many = len(checks) > 1
        sentences.append(
            f"This build changes {_named(checks)}, which "
            f"{'run' if many else 'runs'} the project's checks. The merge will "
            "check the joined code with main's "
            f"{'versions of those files' if many else 'version of that file'} "
            f"and will not run this build's changes to {'them' if many else 'it'}."
        )
    named_like = paths("changed", "check-named-like")
    if named_like:
        many = len(named_like) > 1
        sentences.append(
            f"This build changes {_named(named_like)}, "
            f"{'files' if many else 'a file'} named like one the project's checks "
            "run. The merge will check the joined code with main's "
            f"{'versions of those files' if many else 'version of that file'} "
            f"and will not run this build's changes to {'them' if many else 'it'}."
        )
    installs = paths("changed", "install")
    if installs:
        many = len(installs) > 1
        sentences.append(
            f"This build changes {_named(installs)}, which the project's install "
            f"runs. The merge will install with main's "
            f"{'versions of those files' if many else 'version of that file'} "
            f"and will not run this build's changes to {'them' if many else 'it'}."
        )
    deleted = paths("deleted")
    if deleted:
        many = len(deleted) > 1
        sentences.append(
            f"This build deletes {_named(deleted)}, which the project's declared "
            f"commands run. The merge uses main's "
            f"{'versions of them' if many else 'version of it'}, and after the "
            "merge main's declared commands will name "
            f"{'files that are' if many else 'a file that is'} gone."
        )
    added = paths("added", target=False)
    if added:
        many = len(added) > 1
        sentences.append(
            f"This build adds {_named(added)}, which "
            f"{'have' if many else 'has'} the same name as a file the project's "
            f"declared commands run. The merge will run without "
            f"{'them' if many else 'it'}."
        )
    install_like = paths("changed", "install-named-like")
    if install_like:
        many = len(install_like) > 1
        sentences.append(
            f"This build changes {_named(install_like)}, "
            f"{'files' if many else 'a file'} named like one the project's "
            "install runs. The merge will install with main's "
            f"{'versions of those files' if many else 'version of that file'} "
            f"and will not run this build's changes to {'them' if many else 'it'}."
        )
    lists = paths("changed", "install-list")
    if lists:
        many = len(lists) > 1
        sentences.append(
            f"This build changes {_named(lists)}, which the project's install "
            f"names. The merge will install with main's "
            f"{'versions of them' if many else 'version of it'}, so a dependency "
            "this build adds will be missing in the merge check."
        )
    both_added = paths("added", target=True)
    if both_added:
        many = len(both_added) > 1
        sentences.append(
            f"This build adds {_named(both_added)}, which "
            f"{'have' if many else 'has'} the same name as a file the project's "
            f"declared commands run. Main has its own "
            f"{'copies' if many else 'copy'}, so the merge will use main's "
            f"{'versions of them' if many else 'version of it'} and will not run "
            f"this build's {'copies' if many else 'copy'}."
        )
    verbs = (("changed", "changes"), ("deleted", "deletes"))
    for how, verb in verbs:
        gone = paths(how, target=False)
        if gone:
            many = len(gone) > 1
            sentences.append(
                f"This build {verb} {_named(gone)}, which "
                f"{'have' if many else 'has'} the same name as a file the "
                f"project's declared commands run. Main does not have "
                f"{'them' if many else 'it'}, so the merge will run without "
                f"{'them' if many else 'it'}."
            )
    for how, verb in (("added", "adds"), *verbs):
        unknown = paths(how, target=None)
        if unknown:
            many = len(unknown) > 1
            sentences.append(
                f"This build {verb} {_named(unknown)}, which "
                f"{'have' if many else 'has'} the same name as a file the "
                f"project's declared commands run. Main's files could not be "
                "listed here, so this card cannot say whether the merge will "
                f"use main's {'versions of them' if many else 'version of it'} "
                f"or run without {'them' if many else 'it'}."
            )
    links = paths("link")
    if links:
        many = len(links) > 1
        sentences.append(
            f"{_named(links)} {'are symbolic links' if many else 'is a symbolic link'}, "
            "so the merge will not be able to check this build. Approving will "
            "join it but publish nothing."
        )
    unlisted = [
        str(at) for at in reading.get("listing_unreadable") or [] if str(at or "").strip()
    ]
    if unlisted:
        shown = [
            at[:10] if len(at) == 40 and all(c in "0123456789abcdef" for c in at) else at
            for at in unlisted
        ]
        sentences.append(
            f"The files at {_named(shown)} could not be listed here, so this card "
            "cannot say whether a file the project's declared commands run is a "
            "symbolic link there."
        )
    if reading.get("changes_read") is False:
        sentences.append(
            "Which files this build changed could not be read here, so this card "
            "cannot say whether it changes a file the project's declared commands "
            "run."
        )
    if reading.get("config_changed"):
        sentences.append(
            "This build also changes .guardkit/config.yaml, where the project "
            "declares its commands. The merge uses main's declarations."
        )
    from forge.pipeline.merge_check_reading import shown_sentence

    return "\n".join(shown_sentence(sentence) for sentence in sentences)


def merge_card_words(
    *,
    feature_id: str,
    branch: str,
    gates: Any = None,
    scope: Any = None,
    after_deploy_check_skip: Any = None,
    supplied_plan: str = "",
    prototype: str = "",
) -> str:
    """The sentences on the face of the merge-ready checkpoint's card.

    Five things a person needs and nothing else: what was checked and what
    it said, what this branch did to the tests, what was NOT checked here
    and who checks it, which branch the merge word merges, and what the
    merge word does. No codenames, no counters, no house words — this text
    goes straight onto a Slack card.

    Args:
        feature_id: ``FEAT-XXXX`` of the build, as the card names it.
        branch: The branch the merge word will merge.
        gates: The checkpoint's own :class:`GatesReport`, read for its
            ``detail`` (what the declared suite did), for what the branch
            did to the tests (``test_changes``, counted while the branch was
            read — see :func:`card_line_about_tests`) and for WHETHER its
            ``deferred_detail`` says anything at all. Only the fact that
            something was left unproved reaches the card, said here in
            ordinary words; the internal sentence — which names the
            checks by their own ids and their homes — stays on the
            decision and in the log, because a card is read by a person.
            Anything missing simply leaves that sentence out — the card
            never claims a check it cannot name.
        scope: The build's own scope report, when one was taken — what this
            build changed beyond the files the plan named, and what it built
            beyond what the request asked for (see
            :func:`card_line_about_scope`). ``None`` means nobody counted,
            and the card is then byte for byte the card that shipped before
            the scope pass existed.
        after_deploy_check_skip: Planning's record that it registered no
            after-deploy check for this feature (read by
            :func:`forge.pipeline.merge_offer.read_after_deploy_check_skip`,
            the same reader the routine card uses). It adds the one shared
            sentence with the recorded reason; ``None`` — a check was
            registered, or nothing could be read — leaves the card byte for
            byte as it was.
        supplied_plan: The one sentence a PREPARED build's card carries
            (:func:`forge.pipeline.merge_offer.card_line_about_the_supplied_plan`,
            the routine card's own line): where its spec and plan were
            supplied. ``""`` — every other build — leaves the card byte for
            byte as it was (4 October 2026).
        prototype: The one sentence naming the signed-off prototype version
            the build was made from
            (:meth:`forge.pipeline.merge_offer.MergeOfferService.card_line_about_the_prototype`,
            the routine card's own line). ``""`` — a project that declares no
            ``reference.signed_off`` — leaves the card byte for byte as it was
            (17 October 2026).
    """
    detail = str(getattr(gates, "detail", "") or "").strip().rstrip(".")
    deferred = str(getattr(gates, "deferred_detail", "") or "").strip()
    named = feature_id or "this repair"
    checked = detail or "the checks this repository declares came back green"
    sentences = [f"{named} is ready to merge on branch {branch}."]
    if supplied_plan:
        sentences.append(supplied_plan)
    if prototype:
        sentences.append(prototype)
    # A check that could not run offers no card at all (1 November 2026), so
    # a card always says what was checked.
    sentences.append(f"What was checked: {checked}.")
    tests = card_line_about_tests(getattr(gates, "test_changes", None))
    if tests:
        sentences.append(tests)
    already_there = card_line_about_files_that_already_existed(scope)
    if already_there:
        sentences.append(already_there)
    in_scope = card_line_about_scope(scope)
    if in_scope:
        sentences.append(in_scope)
    if deferred:
        # Ordinary words for the fact, never the internal sentence: that one
        # names check ids and their homes, which mean nothing to the person
        # holding the card. The full sentence is on the decision and the log.
        sentences.append(
            "Some of the checks this repository asks for could not be proved "
            "on this branch here; they are run against the candidate in the "
            "sandbox before anything is merged."
        )
    about_the_check = card_line_about_the_after_deploy_check(after_deploy_check_skip)
    if about_the_check:
        sentences.append(about_the_check)
    sentences.append(
        "Approve = check the candidate in the sandbox, merge the branch into "
        "main and promote it."
    )
    sentences.append("Reject = nothing changes; the branch is kept either way.")
    # One line, whatever any sentence carried (review R7).
    from forge.pipeline.merge_check_reading import shown_sentence

    return shown_sentence(" ".join(sentences))


def make_merge_card_publisher(
    *,
    offer_service: Any,
    sqlite_pool: SqliteLifecyclePersistence,
    clock: Callable[[], datetime],
    config: Any = None,
    scope_pass: Callable[..., Any] | None = None,
    after_deploy_check_reader: Callable[[Any, Any], Any] | None = None,
) -> Callable[..., Any]:
    """Compose the merge card's ``publish_card`` seam (design pass §c.2).

    The conductor's merge-ready checkpoint must deliver "the SAME
    approve-click merge card the consumer path already delivers"
    (DF-021, settled live 2026-07-23). It now delivers literally that
    card: this seam calls :meth:`~forge.pipeline.merge_offer.MergeOfferService.offer`,
    the routine build's own merge-card publisher, handing it the
    checkpoint's own words. Nothing here builds an envelope, writes a
    request id, or talks to jarvis.

    Why it changed (2026-09-09, the twentieth attempt at the fix journey).
    This seam used to publish through the ordinary approval gate, which
    mints its own request id (``<build id>:<stage label>:0``) and writes
    no merge-offer row. The merge press listens for a request id beginning
    ``merge-`` backed by a durable ``merge_deploy_offer`` row, so it
    ignored the card completely: the owner answered approve in Slack,
    forge logged that the card was published, the journey reported
    delivered — and nothing checked the candidate, nothing merged, nothing
    promoted. The owner's merge word fell on the floor. There are no
    longer two merge cards in this estate.

    What follows from sharing the routine path's card:

    * the request id is ``merge-<build id>`` and the durable
      ``merge_deploy_offer`` row is latched before the card reaches the
      wire — the press's own double-run fence and its match check;
    * the ``build-paused`` envelope carries the synthetic
      ``merge-<feature id>`` join key, so the tap works in Slack on a
      build the terminal registry has already seen;
    * the owner's answer goes to the merge press and NOT back through
      this seam, so nothing here waits for it and the build is not paused
      and resumed around it. The journey's own record says a card was
      delivered, which is exactly what happened; what the owner then said
      is the press's story, told in the press's own receipts.

    One durable row is written here after the card goes out, carrying the
    merge-ready checkpoint's own identifier: it is the one-card latch's
    durable half (a restart mid-journey must never card twice) and the row
    the self-closed-defect measure counts a raised card by. It is written
    after the publish so it can never claim a card that was refused.

    The scope line (the planner fix, 2026-09-15). The design says both merge
    cards carry the same sentence about what a build did beyond its plan and
    beyond the request. The routine build's card takes that pass in
    :meth:`~forge.pipeline.merge_offer.MergeOfferService._maybe_offer`; this
    one takes the very same pass, :func:`forge.pipeline.merge_offer.run_the_scope_pass`,
    with the very same four things — the settings, the pool, the build id and
    the build's own row, all of which are already in hand here. It runs off
    the event loop because it runs git, and it never raises: a pass that
    cannot be taken gives nothing, and the card is then byte for byte the card
    that shipped before the scope pass existed.

    Args:
        offer_service: The routine path's own merge-card publisher.
        sqlite_pool: The shared persistence facade; the build's row is read
            from it, and the scope pass reads the request behind the build
            through it.
        clock: Wall-clock seam for the stage row's stamp.
        config: The validated ``ForgeConfig``, for the scope pass — it needs
            the repository's path and its sandbox. ``None`` (the default, and
            what every test that does not care passes) means no scope pass is
            taken and the card says nothing about scope.
        scope_pass: Injectable ``(config, pool, build_id, feature_id, row) ->
            report | None`` seam; defaults to
            :func:`~forge.pipeline.merge_offer.run_the_scope_pass`.
        after_deploy_check_reader: Injectable ``(pool, row) -> skip | None``
            seam; defaults to
            :func:`~forge.pipeline.merge_offer.read_after_deploy_check_skip`,
            the reader the routine card uses, so both cards say the same
            sentence when planning registered no after-deploy check.

    Returns:
        ``async (*, build_id, feature_id, rationale, branch, gates) ->
        None`` — the seam
        :class:`~forge.pipeline.merge_ready_checkpoint.MergeReadyCheckpointPublisher`
        calls once its gates-green precondition has passed. It returns
        nothing because there is no verdict to return; it raises
        :class:`MergeCardNotPublished` when no card went out.
    """
    from forge.pipeline.merge_offer import (
        after_deploy_check_skip_for,
        card_line_about_the_supplied_plan,
        read_after_deploy_check_skip,
        run_the_scope_pass,
    )
    from forge.pipeline.merge_ready_checkpoint import MERGE_READY_CHECKPOINT_LABEL

    take_the_scope_pass = scope_pass if scope_pass is not None else run_the_scope_pass
    read_the_check = (
        after_deploy_check_reader
        if after_deploy_check_reader is not None
        else read_after_deploy_check_skip
    )

    async def _scope_of(build_id: str, feature_id: str, row: Any) -> Any:
        """Read this branch once against its plan and against the request.

        Never raises and never holds up a card: every way this can go wrong
        ends in a logged sentence and a card that says nothing about scope,
        which is exactly the card that shipped before this existed.
        """
        if config is None or row is None:
            return None
        try:
            return await asyncio.to_thread(
                take_the_scope_pass,
                config=config,
                pool=sqlite_pool,
                build_id=build_id,
                feature_id=feature_id,
                row=row,
            )
        except Exception as exc:  # noqa: BLE001 — a report never stops a card
            logger.warning(
                "the scope pass: nothing was counted for %s (%s: %s) — the "
                "merge card says nothing about scope",
                build_id,
                type(exc).__name__,
                exc,
            )
            return None

    async def publish_card(
        *,
        build_id: str,
        feature_id: str = "",
        rationale: str = "",
        branch: str | None = None,
        gates: Any = None,
    ) -> Any:
        # ``rationale`` is the journey's own note to itself
        # ("mode-c-commits-present" and the like). It stays off the card on
        # purpose: the card is read by a person, and the words it carries
        # are built below from what the checkpoint actually checked.
        del rationale
        row = sqlite_pool.get_build_row(build_id)
        resolved_feature = feature_id or (
            getattr(row, "feature_id", "") or "" if row is not None else ""
        )
        gated_branch = str(branch or "").strip() or None
        scope = await _scope_of(build_id, resolved_feature, row)
        no_check = after_deploy_check_skip_for(
            read_the_check, sqlite_pool, build_id, row
        )
        # A prepared build reaches this card only if it was queued as a fix
        # journey with no row written ahead (the fix journey's own admission
        # writes its row first, with no source commit). The line is the
        # routine card's, so both cards say the same thing (4 October 2026).
        try:
            supplied = card_line_about_the_supplied_plan(row)
        except Exception:  # noqa: BLE001 — a reader never stops a card
            supplied = ""

        def _prototype() -> str:
            """The routine card's prototype line, as the offer read it inside
            its guard (17 October 2026); an offer service without it adds
            nothing."""
            ask = getattr(offer_service, "prototype_line", None)
            try:
                line = ask(build_id) if callable(ask) else ""
            except Exception:  # noqa: BLE001 — a reader never stops a card
                line = ""
            return line if isinstance(line, str) else ""

        def _words(merge_target: str, _merge_branch: str | None) -> str:
            if gated_branch is not None and gated_branch != merge_target:
                logger.warning(
                    "merge card: the checkpoint ran its checks on branch %s "
                    "but the merge word merges %s (that is the branch on the "
                    "build's own row, and the press reads the row) — the card "
                    "names the branch that will be merged",
                    gated_branch,
                    merge_target,
                )
            return merge_card_words(
                feature_id=resolved_feature,
                branch=merge_target,
                gates=gates,
                scope=scope,
                after_deploy_check_skip=no_check,
                supplied_plan=supplied,
                prototype=_prototype(),
            )

        logger.info(
            "merge card: publishing %s for build_id=%s branch=%s (feature_id=%s)",
            MERGE_READY_CHECKPOINT_LABEL,
            build_id,
            branch,
            resolved_feature,
        )
        # The scope report rides on the merge offer's durable row, as it does
        # for the routine card, so the files that already existed are on the
        # record for every build that reaches a card (12 October 2026).
        published = await offer_service.offer(
            build_id=build_id,
            feature_id=resolved_feature,
            card_words=_words,
            extra_details=(
                {"scope_report": scope.to_dict()}
                if scope is not None and hasattr(scope, "to_dict")
                else None
            ),
            changed_files=(
                getattr(scope, "changes", None)
                if scope is not None and getattr(scope, "read", False)
                else None
            ),
        )
        if not published:
            raise MergeCardNotPublished(
                f"no merge card was published for build_id={build_id}: the "
                "merge offer refused before anything reached the wire (the "
                "reason is the logged sentence just above this one). Nothing "
                "is retried from here — a second card would be a second act "
                "for one merge word"
            )

        # The checkpoint's own durable row, written only now that a card is
        # really out. Two readers need it and both key on the identifier:
        # the one-card latch (a restart must not card twice) and the measure
        # that counts how many repairs reached a merge card.
        now = clock()
        try:
            sqlite_pool.record_stage(
                StageLogEntry(
                    build_id=build_id,
                    stage_label=MERGE_READY_CHECKPOINT_LABEL,
                    target_kind=_GATE_TARGET_KIND,
                    target_identifier=_MERGE_CARD_TARGET_IDENTIFIER,
                    status="GATED",
                    gate_mode="MANDATORY_HUMAN_APPROVAL",
                    started_at=now,
                    completed_at=now,
                    duration_secs=0.0,
                    details={
                        _MERGE_CARD_DETAILS_KEY: {
                            "build_id": build_id,
                            "feature_id": resolved_feature,
                            "branch": gated_branch,
                            "request_id": merge_request_id(build_id),
                            "approval_subject": approval_subject_for(
                                resolved_feature
                            ),
                        }
                    },
                )
            )
        except Exception as exc:  # noqa: BLE001 — the card is out either way
            logger.error(
                "merge card: the card for build_id=%s is published, but "
                "recording the checkpoint's own row raised %s: %s — the "
                "merge press is unaffected (it reads the offer's row), and "
                "the one-card latch falls back to the offer's own refusal "
                "to card a build twice",
                build_id,
                type(exc).__name__,
                exc,
            )
        # Nothing to return: the owner's answer goes to the merge press.
        return None

    return publish_card


def _read_status_and_pending(
    pool: SqliteLifecyclePersistence, build_id: str
) -> tuple[BuildState, str | None]:
    """Read ``(status, pending_approval_request_id)`` off the writer connection."""
    row = pool.connection.execute(
        "SELECT status, pending_approval_request_id FROM builds WHERE build_id = ?",
        (build_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"maybe_gate_build: no build row for build_id={build_id!r}")
    try:
        status_raw = row["status"]
        pending = row["pending_approval_request_id"]
    except (TypeError, IndexError):  # pragma: no cover - non-Row fallback
        status_raw, pending = row[0], row[1]
    return BuildState(status_raw), pending


# ---------------------------------------------------------------------------
# Restart recovery — rearm_paused_gates (plan §D4.2).
# ---------------------------------------------------------------------------


class _ArmSignallingClient:
    """Wrap a NATS client so ``subscribe`` fires an :class:`asyncio.Event`.

    :func:`rearm_paused_gates` must re-emit the approval request only AFTER the
    per-build response subscription is provably live — on core NATS a response
    posted before the subscription exists is silently dropped (the C1
    boot-order tap-drop the arch review flagged). :meth:`ApprovalSubscriber.await_response`
    subscribes as its FIRST action and then blocks on the response queue, so
    wrapping the client's ``subscribe`` gives the rearm coroutine a clean
    "subscription is live" signal to gate the re-emit on (arm-before-post).
    Every other attribute proxies straight through to the wrapped client.
    """

    def __init__(self, inner: Any, armed: "asyncio.Event") -> None:
        self._inner = inner
        self._armed = armed

    async def subscribe(self, subject: str, callback: Any) -> Any:
        sub = await self._inner.subscribe(subject, callback)
        # Interest is registered client-side once ``subscribe`` returns; fire
        # the arm signal so the rearm coroutine may re-emit the request.
        self._armed.set()
        return sub

    def __getattr__(self, name: str) -> Any:  # pragma: no cover - passthrough
        return getattr(self._inner, name)


async def rearm_paused_gates(
    *,
    parts: "ApprovalGateParts",
    sqlite_pool: SqliteLifecyclePersistence,
    gate_repository: "GateRepository",
    gate_state_machine: "StateMachine",
    resume_launcher: Callable[..., Any],
    client: Any,
    clock: Callable[[], datetime],
    forge_config: Any = None,
    reply_in_thread: BuildThreadReply | None = None,
    feature_routing_gate: Any | None = None,
    feature_routing_required: bool = False,
) -> list["asyncio.Task[Any]"]:
    """Re-arm every PAUSED build's approval round-trip after a daemon restart.

    This is the boot-time owner of BOTH PAUSED re-emits (plan §D4.1-2,
    arch-review C1): ``recovery.reconcile_on_boot`` is bound with a no-op
    ``ApprovalRepublisher`` and the consumer twin seam suppresses its PAUSED
    scan, so this function is the single actor that re-arms a live response
    subscriber and re-emits the jarvis dual envelope.

    Per PAUSED row from :meth:`GateRepository.list_paused_builds` (which already
    parses the persisted ``request_id`` and skips + logs ERROR on a legacy /
    unparseable id):

    1. Rebuild the build's :class:`BuildContext` + per-build
       :class:`GateCheckDeps` (degraded collaborators; the persisted decision
       snapshot, or a degraded fallback, is carried on the snapshot).
    2. Swap in an arm-signalling subscriber and the
       :class:`_MirroredApprovalPublisher` so re-emits carry the dual envelope.
    3. Start :func:`forge.gating.wrappers.await_and_dispatch` as a background
       task — it subscribes to the response mirror (arming the subscription)
       and then blocks awaiting the operator's decision.
    4. **Arm-before-post**: wait for the subscription to be live, THEN re-emit
       FIRST the AGENTS approval request (verbatim persisted ``request_id`` +
       correlation, via :func:`build_recovery_approval_envelope`) and SECOND
       the PIPELINE build-paused (via the mirrored publisher). request-before-
       paused preserves the jarvis button-join order.
    5. On approve/override/auto the background task launches the build via the
       injected ``resume_launcher`` (dispatch minus ``record_pending_build``;
       R1 no-op ack handle post-restart — the terminal ack rides the
       duplicate-terminal redelivery of the still-held build-queued message).

    DDR-027: the rearm window rebases to a full per-attempt window (in-memory
    posture) — a restart mid-pause restarts the clock, which is the safe
    default when the pre-crash elapsed time is unknown.

    Args:
        parts: The boot-scoped :class:`ApprovalGateParts` (publisher,
            subscriber template, injector, emitter, expected_approver).
        sqlite_pool: Shared :class:`SqliteLifecyclePersistence` facade — source
            of the :class:`BuildRow` for the recovery envelope builder.
        gate_repository: SQLite gate repository (``list_paused_builds``).
        gate_state_machine: SQLite gate state machine (PAUSED → RUNNING /
            CANCELLED on the operator's decision).
        resume_launcher: ``async (*, build_id, feature_id, correlation_id)``
            launch closure (``build_serve_resume_launcher``) — dispatch minus
            ``record_pending_build``; invoked on the approve path.
        client: The daemon's shared NATS client — wrapped per build in an
            :class:`_ArmSignallingClient` so the re-emit waits for a live
            subscription.
        clock: Injected ``() -> datetime`` (UTC). Clock hygiene.
        reply_in_thread: The build route's thread answer
            (``forge.planning.notifications.make_build_thread_reply``). A
            build handed over from Slack and waiting at its build-start card
            when the forge stopped is answered from its persisted row
            (``parent_request_id``, ``originating_adapter``) once its card is
            decided here: "Building …" after the launch, or the declined /
            timed-out / stopped line. ``None`` answers nothing.

    Returns:
        The list of per-build background tasks (one per re-armed PAUSED build).
        Callers may hold them for observability; a strong reference is already
        retained internally (see :data:`_REARM_TASKS`) so they survive GC.
    """
    # Local imports break the composition-time import cycle (the gating parts
    # and subscriber pull in wrappers → sqlite_adapters).
    from forge.adapters.nats.approval_publisher import (
        build_recovery_approval_envelope,
    )
    from forge.adapters.nats.approval_subscriber import (
        ApprovalSubscriber,
        ApprovalSubscriberDeps,
    )
    from forge.cli._serve_deps_gating import (
        _BoundContextSubscriber,
        make_gate_check_deps,
    )

    if parts.emitter is None:
        # Without the emitter the mirrored publisher cannot emit build-paused,
        # so jarvis would never re-render the pause. Skip rather than re-emit a
        # buttonless half-envelope (production always wires the emitter).
        logger.warning(
            "rearm_paused_gates: parts.emitter is None — cannot re-emit the "
            "jarvis dual envelope; no PAUSED build re-armed this boot"
        )
        return []

    snapshots = await gate_repository.list_paused_builds()
    tasks: list["asyncio.Task[Any]"] = []

    async def _rearm_one(snap: Any) -> "asyncio.Task[Any] | None":
        """Interrupt, re-arm and (on approve) relaunch one PAUSED build: the
        sandbox-facing recovery of one build, as one unit."""
        # One persistently-bad row must never abort the whole sweep (and with
        # it daemon boot): wrap the per-snapshot body so any unexpected error
        # logs and continues to the next PAUSED build.
        try:
            if feature_routing_required:
                routing_id = snap.correlation_id or ""
                try:
                    if feature_routing_gate is None:
                        raise RuntimeError("required feature routing gate is not wired")
                    feature_routing_gate.require_committed_success(routing_id)
                except Exception as exc:  # noqa: BLE001 — recovery authority
                    from forge.cli._conductor_outcome import fail_mode_c_build

                    fail_mode_c_build(
                        sqlite_pool,
                        snap.build_id,
                        summary=f"feature routing recovery refused: {exc}",
                        what="a paused build recovery without a committed pin",
                        log=logger,
                    )
                    logger.error(
                        "rearm_paused_gates: build_id=%s has no committed "
                        "routing authority; settled without interrupting its "
                        "recorded run or showing a card",
                        snap.build_id,
                    )
                    return None
            ctx = BuildContext(
                feature_id=snap.feature_id,
                build_id=snap.build_id,
                # correlation_id is a required BuildQueuedPayload field; the
                # None → "" coercion keeps the correlation guard armed.
                correlation_id=snap.correlation_id or "",
                wave_total=1,
            )

            build_row = sqlite_pool.get_build_row(snap.build_id)
            if build_row is None:
                logger.error(
                    "rearm_paused_gates: no builds row for PAUSED build_id=%s; "
                    "skipping (corrupt state)",
                    snap.build_id,
                )
                return None
            # A recovered build's card: its recorded run (which may still be
            # going after a factory-only restart) is interrupted before the
            # card is shown again. If that cannot be sent, the card is not
            # re-armed this boot: the build stays PAUSED and its message held,
            # and the next boot tries again. A build never launched has no
            # recorded run, and this is a no-op.
            from forge.cli._recorded_run import interrupt_recorded_run

            if not await interrupt_recorded_run(
                sqlite_pool, forge_config, snap.build_id
            ):
                logger.error(
                    "rearm_paused_gates: the earlier run of build_id=%s could "
                    "not be interrupted; its card is not re-armed this boot",
                    snap.build_id,
                )
                return None
            try:
                recovery_envelope = build_recovery_approval_envelope(build_row)
            except ValueError as exc:  # pragma: no cover - guarded by list scan
                logger.error(
                    "rearm_paused_gates: cannot build recovery envelope for "
                    "build_id=%s (%s); skipping",
                    snap.build_id,
                    exc,
                )
                return None

            deps = make_gate_check_deps(
                parts,
                priors_reader=parts.priors_reader,
                adjustments_reader=EmptyAdjustmentsReader(),
                rules_reader=EmptyRulesReader(),
                repository=gate_repository,
                state_machine=gate_state_machine,
                reasoning_model_call=degraded_dispatch_gate_model,
                ctx=ctx,
                clock=clock,
            )

            # Per-build arm signal — fires once the response subscription is
            # live. TASK-JNB-109: the raw daemon client must be adapted to
            # the envelope-aware subscribe surface the subscriber expects
            # (same fix as build_approval_gate_parts — without it the
            # rearm-path callback binds to the raw client's ``queue``
            # parameter and no response is ever received).
            from forge.adapters.nats.envelope_subscribe import (
                EnvelopeSubscribeClient,
            )

            armed = asyncio.Event()
            arming_subscriber = ApprovalSubscriber(
                ApprovalSubscriberDeps(
                    nats_client=_ArmSignallingClient(
                        EnvelopeSubscribeClient(client), armed
                    ),
                    config=parts.approval_config,
                    publish_refresh=None,
                    expected_approver=parts.expected_approver,
                    project=None,
                    bridge_registry_lookup=None,
                    # The rearm wait honours the SAME build-gate total-wait
                    # knob the live gate uses (0 = wait indefinitely,
                    # 2026-08-26) — a daemon restart mid-pause must not turn
                    # an indefinite wait back into a give-up.
                    max_total_wait_seconds=parts.gate_approval_max_wait_seconds,
                )
            )
            _bind_amendment_transport(parts.publisher, arming_subscriber, sqlite_pool)
            from forge.cli._serve_deps import build_requirement_amendment_admission
            preflight = build_requirement_amendment_admission(sqlite_pool, forge_config, validate_only=True)
            if preflight is not None:
                await preflight(snap.build_id)
            # Wrap the arm-signalling subscriber in the per-build bound context
            # so the FW10-010 resume emit + the four-step correlation guard stay
            # live on the re-armed await (same behaviour the live path gets from
            # make_gate_check_deps).
            deps.subscriber = _BoundContextSubscriber(
                arming_subscriber,
                lifecycle_emitter=parts.emitter,
                build_context=ctx,
                expected_correlation_id=ctx.correlation_id,
            )
            # Re-emits (initial + any defer) flow through the mirrored publisher
            # so each attempt refreshes the jarvis buttons (fresh build-paused).
            deps.publisher = _MirroredApprovalPublisher(
                parts.publisher,
                emitter=parts.emitter,
                build_context=ctx,
                clock=clock,
                amendment_pool=sqlite_pool if hasattr(sqlite_pool, "connection") else None,
            )

            # Start the response-await + dispatch (+ launch on approve). It
            # subscribes FIRST (arming the subscription), then blocks awaiting
            # the decision. ``armed`` is only set once that subscribe RETURNS,
            # so a subscribe that raises leaves it unset — hence the bounded
            # wait below. The done-callback retrieves any exception the task
            # dies with so asyncio does not warn about an orphaned failure.
            # SECOND-REPO LAW: the boot-rearm launch must name its repo. The
            # sweep already holds ``build_row`` (fetched above for the recovery
            # envelope) and ``builds.repo`` is a REQUIRED column, so the value
            # is right here — the historical ``repo=None`` was a gap, not a
            # shortage of information. Without it the runner's repo-less
            # refusal would terminate every re-armed build (and, before that
            # refusal existed, it silently built FORGE_DEFAULT_REPO — repo #1 —
            # whatever repo the feature actually belonged to).
            task = asyncio.create_task(
                _rearm_dispatch(
                    deps=deps,
                    snap=snap,
                    resume_launcher=resume_launcher,
                    repo=getattr(build_row, "repo", None),
                    # R4 (3 October 2026, concurrent builds): and its recorded
                    # branch, also a required column, so the resumed build gets
                    # its own worktree like a fresh dispatch. Without it the
                    # runner took the repository's shared checkout, and two
                    # resumed builds of one repository would share one folder.
                    branch=getattr(build_row, "branch", None),
                    sqlite_pool=sqlite_pool,
                    build_row=build_row,
                    reply_in_thread=reply_in_thread,
                ),
                name=f"rearm-gate-{snap.build_id}",
            )
            _track_rearm_task(task)
            task.add_done_callback(_log_rearm_task_exception)

            # Arm-before-post with a BOUND: block until the subscription is
            # provably live, THEN re-emit (request FIRST via the inner
            # publisher, build-paused SECOND). If the per-build subscribe
            # raised / hung, ``armed`` never fires — time out, skip this
            # build's re-emit (never post into a dead subscription), cancel the
            # stuck/dead task, and move on; the next boot retries the row.
            try:
                await asyncio.wait_for(armed.wait(), timeout=_REARM_ARM_TIMEOUT_SECONDS)
            except (asyncio.TimeoutError, TimeoutError):
                logger.error(
                    "rearm_paused_gates: build_id=%s request_id=%s subscription "
                    "did not arm within %ss — skipping re-emit, will retry next "
                    "boot",
                    snap.build_id,
                    snap.request_id,
                    _REARM_ARM_TIMEOUT_SECONDS,
                )
                # Cancel the task whose subscribe never armed so we do not leak
                # a hung await; if it already died, cancel is a harmless no-op
                # and _log_rearm_task_exception has surfaced the cause.
                task.cancel()
                return None

            try:
                await deps.publisher.publish_request(recovery_envelope)
            except Exception as exc:  # noqa: BLE001 — operational signal
                logger.error(
                    "rearm_paused_gates: re-emit failed build_id=%s "
                    "request_id=%s err=%s — will retry on next boot",
                    snap.build_id,
                    snap.request_id,
                    exc,
                )
            else:
                logger.info(
                    "rearm_paused_gates: re-armed build_id=%s stage=%s "
                    "request_id=%s attempt=%d (verbatim id + correlation=%s)",
                    snap.build_id,
                    snap.stage_label,
                    snap.request_id,
                    snap.attempt_count,
                    snap.correlation_id,
                )
            return task
        except Exception as exc:  # noqa: BLE001 — one bad row must not abort sweep
            logger.error(
                "rearm_paused_gates: unexpected error re-arming build_id=%s "
                "(%s); skipping to next PAUSED build",
                snap.build_id,
                exc,
            )
            return None

    # A PROJECT'S OWN SANDBOX THAT DID NOT COME UP AT BOOT (one sandbox per
    # project, stage S2, Codex S2 implementation review 2, R3): every
    # sandbox-facing recovery step of a build of that repository — the
    # interrupt of its recorded run, the card's re-arm and the relaunch on
    # approve — waits, as one unit, until the sandbox is ready. Every other
    # repository's builds are re-armed now. With no sandbox gate installed
    # nothing is deferred.
    from forge.sandbox_gate.gate import defer as _defer_for_its_sandbox

    async def _rearm_later(snap: Any) -> None:
        task = await _rearm_one(snap)
        if task is not None:
            logger.info(
                "rearm_paused_gates: build_id=%s re-armed once its sandbox was ready",
                snap.build_id,
            )

    for snap in snapshots:
        row = sqlite_pool.get_build_row(snap.build_id)
        repo = getattr(row, "repo", None) if row is not None else None
        if _defer_for_its_sandbox(repo, lambda snap=snap: _rearm_later(snap)):
            logger.info(
                "rearm_paused_gates: build_id=%s waits for its sandbox before its "
                "recorded run is interrupted and its card re-armed",
                snap.build_id,
            )
            continue
        task = await _rearm_one(snap)
        if task is not None:
            tasks.append(task)

    logger.info("rearm_paused_gates: re-armed %d PAUSED build(s)", len(tasks))
    return tasks


async def _rearm_dispatch(
    *,
    deps: Any,
    snap: "PausedBuildSnapshot",
    resume_launcher: Callable[..., Any],
    repo: str | None = None,
    branch: str | None = None,
    sqlite_pool: Any = None,
    build_row: Any = None,
    reply_in_thread: BuildThreadReply | None = None,
) -> "GateOutcome":
    """Await the re-armed decision and launch on approve.

    Reuses :func:`forge.gating.wrappers.await_and_dispatch` verbatim (the
    shipped four-step chain / dedup / resume+cancel emits) so the rearm path
    and the live pre-dispatch path stay behaviourally identical. On an approve/
    override/auto outcome the build is launched via ``resume_launcher`` (R1
    deferred launch); a terminal outcome (reject / expiry) needs no launch —
    its ack rides the duplicate-terminal redelivery of the held build-queued
    message.

    ``repo`` is the ``builds.repo`` of the row being re-armed, threaded so the
    resumed launch names its own target repository instead of leaning on the
    daemon's environment default. It is forwarded verbatim (``None`` only when
    the caller could not read a row, which the sweep already treats as corrupt
    state).

    ``branch`` is the row's ``builds.branch``, threaded the same way (R4,
    3 October 2026): with it the runner cuts the resumed build its own
    worktree, as it does for a fresh dispatch, instead of running it in the
    repository's shared checkout.

    ``build_row`` and ``reply_in_thread`` answer a Slack hand-over that was
    waiting at its build-start card when the forge stopped, in the thread it
    came from (the row's persisted ``parent_request_id`` and
    ``originating_adapter``): "Building …" once the launch has gone out, or
    the declined / timed-out / stopped line on a terminal outcome. Each
    outcome is decided once — afterwards the row is no longer PAUSED, so no
    later boot re-arms it — and so is answered once. The answer follows the
    launch or the state change; nothing about acknowledgement changes.

    A build that had already launched before this card — it was answered
    "Building" then, and was recovered into this card after a restart — is
    never told "Building" again; if the card ends it, it is told once that it
    was not restarted. The persisted fact is the launch's ``async_tasks`` row
    (``had_recorded_launch``), read here, before the replacement launch
    deletes it.
    """
    answers = (
        reply_in_thread is not None
        and build_row is not None
        and sqlite_pool is not None
        and snap.stage_label == _GATE_STAGE_LABEL
    )
    answered_before = False
    if answers:
        from forge.cli._recorded_run import had_recorded_launch

        answered_before = had_recorded_launch(sqlite_pool, snap.build_id)
    outcome, _decision = await await_and_dispatch(
        deps=deps,
        build_id=snap.build_id,
        stage_label=snap.stage_label,
        decision=snap.decision_snapshot,
        feature_id=snap.feature_id,
        attempt_count=snap.attempt_count,
        artefact_paths=snap.artefact_paths,
    )
    if outcome_launches(outcome):
        logger.info(
            "rearm_paused_gates: build_id=%s approved post-restart "
            "(outcome=%s); launching via resume_launcher",
            snap.build_id,
            outcome.value,
        )

        async def _launch() -> None:
            await resume_launcher(
                build_id=snap.build_id,
                feature_id=snap.feature_id,
                correlation_id=snap.correlation_id,
                repo=repo,
                branch=branch,
            )

        launched = True
        if sqlite_pool is None:
            await _launch()
        else:
            # A recovered build is relaunched in place of its recorded run,
            # exactly as dispatch_build relaunches one (one code path).
            from forge.cli._recorded_run import launch_replacing_recorded_run

            if not await launch_replacing_recorded_run(
                sqlite_pool, snap.build_id, _launch
            ):
                launched = False
                # Nothing launched and the earlier run's identity is kept: the
                # build is picked up again by the next boot's recovery.
                logger.error(
                    "rearm_paused_gates: build_id=%s was approved but not "
                    "relaunched; held for the next boot's recovery",
                    snap.build_id,
                )
        if answers and launched and not answered_before:
            await answer_build_thread(
                reply_in_thread,
                build_row,
                build_started_reply(
                    str(build_row.feature_id),
                    str(build_row.repo),
                    str(build_row.branch),
                    getattr(build_row, "source_commit", None),
                ),
            )
    elif answers:
        ended = build_not_restarted_reply if answered_before else build_refused_reply
        await answer_build_thread(
            reply_in_thread,
            build_row,
            ended(str(build_row.feature_id), gate_ended_reason(outcome)),
            level="warning",
        )
    return outcome
