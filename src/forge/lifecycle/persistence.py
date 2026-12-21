"""Concrete SQLite-backed lifecycle persistence layer (TASK-PSM-005).

This module is the **producer side** of the FEAT-FORGE-001
``PERSISTENCE_PROTOCOLS`` integration contract — every Sqlite* class
declared here implements one of the runtime-checkable Protocols already
defined in :mod:`forge.pipeline.cli_steering`, so the CLI steering
handler can be wired against in-memory fakes in tests and against these
Sqlite-backed concrete implementations in production.

It also enforces concern **sc_001** (state-mutation exclusivity) at the
implementation level: :func:`SqliteLifecyclePersistence.apply_transition`
is the *only* public function in the entire ``src/forge`` tree that
issues ``UPDATE builds SET status = ?``. Every other write that needs
to change ``builds.status`` composes a :class:`~forge.lifecycle.state_machine.Transition`
via :func:`forge.lifecycle.state_machine.transition` and routes it
through ``apply_transition``.

Design rules baked into this module:

* **Single SQL writer** of ``builds.status`` — :func:`apply_transition`.
* **BEGIN IMMEDIATE** for every write — avoids busy-retry contention
  under concurrent CLI / agent-runtime activity (review finding F7).
* **read-only connections for reads** — every read path opens a fresh
  ``read_only_connect()`` against the writer's database file so the CLI
  side cannot accidentally hold a write lock while listing status.
* **Strict typing at the boundary** — ``apply_transition`` accepts only
  :class:`Transition` value objects. Raw ``status=`` kwargs are refused
  by signature.
* **Domain-shaped errors** — ``IntegrityError`` on the unique
  ``(feature_id, correlation_id)`` index is translated to
  :class:`DuplicateBuildError` rather than leaking ``sqlite3.IntegrityError``
  to callers.

References:
    - TASK-PSM-005 — this task brief.
    - TASK-PSM-002 — schema + connection helpers (consumed via
      ``SCHEMA_INITIALIZED`` integration contract).
    - TASK-PSM-004 — ``Transition`` value object + ``transition()``
      composer (consumed via ``STATE_TRANSITION_API`` integration
      contract).
    - TASK-PSM-007 — consumer of ``pending_approval_request_id`` for
      PAUSED-recovery idempotency.
    - ``forge/pipeline/cli_steering.py`` — Protocol seams this module
      satisfies.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Final, Iterator, Sequence

from pydantic import BaseModel, ConfigDict, Field

from forge.adapters.sqlite.connect import read_only_connect
from forge.lifecycle.identifiers import derive_build_id
from forge.lifecycle.modes import BuildMode
from forge.lifecycle.state_machine import (
    BuildState,
    Transition,
    transition as compose_transition,
)
from forge.pipeline.cli_steering import BuildLifecycle, BuildSnapshot
from forge.pipeline.stage_taxonomy import StageClass

logger = logging.getLogger(__name__)


__all__ = [
    "ACTIVE_STATES",
    "MAX_HISTORY_LIMIT",
    "AsyncTaskCanceller",
    "AsyncTaskUpdater",
    "Build",
    "BuildMode",
    "BuildRow",
    "BuildStartPoint",
    "BuildStatusView",
    "DuplicateBuildError",
    "SqliteBuildCanceller",
    "SqliteBuildModeReader",
    "SqliteBuildResumer",
    "SqliteBuildSnapshotReader",
    "SqliteLifecyclePersistence",
    "SqlitePauseRejectResolver",
    "SqliteStageLogReader",
    "SqliteStageSkipRecorder",
    "StageLogEntry",
]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Active (non-terminal, non-INTERRUPTED) lifecycle states. Any build whose
#: status is in this set blocks a new ``record_pending_build`` for the same
#: feature (Group C "active in-flight duplicate" check) and shows up at the
#: top of ``forge status`` (per ``API-cli.md §4.2``).
ACTIVE_STATES: Final[frozenset[BuildState]] = frozenset(
    {
        BuildState.QUEUED,
        BuildState.PREPARING,
        BuildState.RUNNING,
        BuildState.PAUSED,
        BuildState.FINALISING,
    }
)

#: Hard cap on ``read_history(limit=...)`` to prevent unbounded queries
#: from a misbehaving CLI invocation.
MAX_HISTORY_LIMIT: Final[int] = 1000

#: Number of recent terminal builds appended to ``read_status`` output.
_RECENT_TERMINAL_LIMIT: Final[int] = 5

#: Annotation appended to ``builds.budget_breach`` by
#: :meth:`SqliteLifecyclePersistence.clear_budget_breach` when a human ruling
#: (the FEAT-UBS-002 stage-3 pre-dispatch gate's approve) authorises a re-queue
#: of a feature whose prior build hit a budget cap. Clearing is
#: history-preserving — the detected record stays as the prefix and this marker
#: records that a human cleared it — so the enforcement reader
#: (:meth:`~SqliteLifecyclePersistence.latest_breach_for_feature`) treats a
#: breach carrying it as CLEARED (no longer an active breach). The marker holds
#: no SQL ``LIKE`` wildcards (``%`` / ``_``), so the readers pattern-match it
#: verbatim.
_BUDGET_BREACH_CLEARED_MARKER: Final[str] = " (cleared @ "


# ---------------------------------------------------------------------------
# Domain errors
# ---------------------------------------------------------------------------


class DuplicateBuildError(RuntimeError):
    """Raised by :func:`record_pending_build` for a duplicate build row.

    Signals that a build with the same ``(feature_id, correlation_id)``
    already exists. Group B "duplicate refused" — surfaces an
    ``IntegrityError`` on the unique index as a domain-level error so
    the CLI / NATS consumer can issue a structured response without
    importing :mod:`sqlite3`.
    """

    def __init__(self, feature_id: str, correlation_id: str) -> None:
        super().__init__(
            f"duplicate build for feature_id={feature_id!r}, "
            f"correlation_id={correlation_id!r}"
        )
        self.feature_id = feature_id
        self.correlation_id = correlation_id


# ---------------------------------------------------------------------------
# Value types
# ---------------------------------------------------------------------------


class StageLogEntry(BaseModel):
    """One row in the ``stage_log`` table.

    Frozen Pydantic model so callers can compare entries by value and
    pass them across thread boundaries without defensive copies.

    Attributes mirror the ``stage_log`` schema (TASK-PSM-002 §2.2)
    one-for-one. ``details`` is a Python ``dict`` here for ergonomics —
    the persistence layer JSON-encodes it on write and decodes on read.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    build_id: str = Field(min_length=1)
    stage_label: str = Field(min_length=1)
    target_kind: str
    target_identifier: str
    status: str
    gate_mode: str | None = None
    coach_score: float | None = None
    threshold_applied: float | None = None
    started_at: datetime
    completed_at: datetime
    duration_secs: float
    details: dict[str, Any] = Field(default_factory=dict)


class BuildRow(BaseModel):
    """One row from the ``builds`` table.

    The full row form, used by :meth:`SqliteLifecyclePersistence.read_history`
    and by the recovery pass.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    build_id: str
    feature_id: str
    repo: str
    branch: str
    feature_yaml_path: str
    project: str | None = None
    status: BuildState
    triggered_by: str
    originating_adapter: str | None = None
    originating_user: str | None = None
    correlation_id: str
    parent_request_id: str | None = None
    queued_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    worktree_path: str | None = None
    pr_url: str | None = None
    error: str | None = None
    max_turns: int = 5
    sdk_timeout_seconds: int = 1800
    pending_approval_request_id: str | None = None
    # FEAT-FORGE-008 / TASK-MBC8-001 — pipeline build mode. Defaults to
    # ``BuildMode.MODE_A`` so pre-FEAT-FORGE-008 callers (and historical
    # rows that backfilled to ``"mode-a"`` via ``schema_v2.sql``) keep
    # working unchanged.
    mode: BuildMode = BuildMode.MODE_A
    # FEAT-UBS-002 / TASK-UBS-002-integration — budget-guard profile
    # selected by ``forge queue --profile`` (``schema_v5.sql``). ``None``
    # means "no per-build profile requested"; the daemon resolves it via
    # ``config.budget.resolve(profile)``, which maps ``None`` to
    # ``default_profile`` (``attended`` = caps off, ASSUM-010). Historical
    # rows that pre-date the column read back as ``None``.
    profile: str | None = None
    # Conductor revival Stage 2 (``schema_v8.sql``) — the fix journey's
    # DURABLE subject. ``forge queue --mode c TASK-XXX`` puts the task
    # identifier on the wire (``BuildQueuedPayload.task_id``, required iff
    # mode-c); this column is where it lands so every stage of the journey
    # — and a daemon that restarts mid-journey — can name the same subject.
    # ``None`` for every Mode A / Mode B build and every historical row.
    task_id: str | None = None
    # Monitored-supervision lane / timeout truth (``schema_v9.sql``) — WHICH
    # of the five deaths a FAILED build died: the semantic monitor's kill, the
    # budget cap's kill, the runner's own wall clock, guardkit's in-band task
    # clock, or none of those (an ordinary broken build). One of
    # ``forge.subagents.build_monitor.TERMINAL_CLASSES``.
    #
    # ``None`` means NOT CLASSIFIED, and that is the common case by design:
    # every historical row, every non-failed build, and every ORDINARY failure
    # (the runner never writes the ``error`` class — its absence is its value).
    # ``status`` is untouched by this column: a timeout is still ``FAILED``.
    terminal_class: str | None = None
    # The branch the merge word merges (``schema_v11.sql``; rewrite-on-refusal
    # spec Part M, rule 54). The conductor writes the fix journey's own branch
    # (``fix/<task id>-<build8>``) here the moment it cuts it, so a repair's
    # commits reach main. ``None`` for every feature build and every
    # historical row: the readers (the merge offer, the candidate check, the
    # landed-merge detection, the merge command) fall back to
    # ``autobuild/<feature id>`` exactly as before. Distinct from ``branch``,
    # which is the branch the build was queued ON.
    merge_branch: str | None = None
    # Where this build's work started (``schema_v12.sql``; one true copy, item
    # 1, 2026-09-21). ``start_commit`` is the commit the project's remote had
    # its default branch at when the planning run started; ``target_branch``
    # is that branch's name, decided once. Copied onto the build from its
    # planning run at the single INSERT site. ``None`` on both means NOT
    # RECORDED — every row written before the starting rule, and every build
    # queued by hand with no planning run — and it is read as that, never as a
    # guess at where the work started.
    start_commit: str | None = None
    target_branch: str | None = None
    # Which memory this build's work belongs to (``schema_v13.sql``; the
    # project's own memory, item 2, 2026-09-21). The name the project declares
    # in its own ``.guardkit/config.yaml``, read AT ``start_commit`` and handed
    # to the build on purpose when it is launched. Copied onto the build from
    # its planning run at the same single INSERT site. ``None`` means NOT
    # RECORDED — a historical row, or a build queued by hand with no planning
    # run — and it is read as that, never as "guardkit".
    memory_project: str | None = None
    # The setting NAMES this build's project declared its builds need
    # (``schema_v14.sql``, 22 September 2026), as a JSON list of text, read out
    # of the same file at the same ``start_commit`` and copied on from the same
    # planning run. NAMES ONLY — no value a project declared has ever been
    # here, because a project declares none. ``None`` means NOT DECLARED (a
    # historical row, or a build queued by hand), which is not the same fact as
    # ``"[]"``: the project was read and asked for nothing extra.
    launch_settings: str | None = None
    # The exact commit a PREPARED feature was admitted at (``schema_v17.sql``,
    # 4 October 2026): a feature planned elsewhere, queued straight to a build
    # with no planning run. Equal to ``start_commit`` for such a build, and the
    # runner builds exactly it. ``None`` for every other build, which launches
    # exactly as it always has.
    source_commit: str | None = None
    # Which mission this build belongs to, and the part it plays in it
    # (missions, 17 October 2026): ``'feature'`` for a feature built inside a
    # mission, ``'mission-merge'`` for the mission's own merge into main.
    # Columns outside the migration ladder, added only when missing
    # (``forge.lifecycle.missions.ensure_tables``); ``None`` for every other
    # build and every ledger without them.
    mission_id: str | None = None
    mission_role: str | None = None


#: The stage row a prepared build's admission writes beside its build row
#: (17 October 2026): what the admission found at the admitted commit.
PREPARED_ADMISSION_STAGE = "prepared-admission"


class BuildStartPoint(BaseModel):
    """Where a build's work started, or the honest absence of that fact.

    ``recorded`` is False for every build queued before the starting rule and
    for every build with no planning run behind it. ``sentence`` is what a
    person is shown either way, so nothing has to turn a missing commit into a
    guess.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    build_id: str
    recorded: bool = False
    start_commit: str | None = None
    target_branch: str | None = None

    @property
    def sentence(self) -> str:
        if not self.recorded:
            return "not recorded"
        return f"{self.start_commit} on {self.target_branch}"


class BuildStatusView(BaseModel):
    """Narrow projection used by ``forge status``.

    Carries only the columns the CLI status table renders so we don't
    waste bandwidth marshalling the full :class:`BuildRow` for every
    build.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    build_id: str
    feature_id: str
    status: BuildState
    queued_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    pr_url: str | None = None
    error: str | None = None
    # FEAT-FORGE-008 / TASK-MBC8-001 — surface ``mode`` to ``forge status``
    # so operators can see at a glance whether a build is Mode A / B / C
    # without joining against the full ``BuildRow``.
    mode: BuildMode = BuildMode.MODE_A
    # Timeout truth (``schema_v9.sql``) — rendered by ``forge status`` as the
    # CLASS column so an operator can tell "this ran out of time" from "this
    # is broken" without opening the failure pack. ``None`` renders as a dash:
    # not classified, which is what every ordinary FAILED build stays.
    terminal_class: str | None = None
    # The mission whose merge into main this row is (missions, 17 October
    # 2026): set only on a ``mission-merge`` row, so ``forge status`` shows it
    # as the mission's merge rather than as a build of its last feature.
    mission_merge_of: str | None = None
    # The build's repository (one sandbox per project, 17 October 2026), so
    # ``forge status`` reads a running build's heartbeat from its own
    # project's receipts. Left out of every dump, so the JSON is unchanged.
    repo: str | None = Field(default=None, exclude=True)


@dataclass(frozen=True, slots=True)
class Build:
    """Minimal build value object compatible with :func:`state_machine.transition`.

    The state machine only reads ``status`` and ``build_id`` off its
    ``build`` argument (TASK-PSM-004); this dataclass exposes exactly
    those two fields so we can compose a :class:`Transition` for an
    existing row without needing the TASK-PSM-003 ``Build`` Pydantic
    model.

    ``mode`` is added by TASK-MBC8-001 so callers that hold a ``Build``
    value object can route through mode-aware planners without
    re-deriving it from the SQLite row. It defaults to
    :attr:`BuildMode.MODE_A` to keep every Mode A call site
    backwards-compatible.
    """

    build_id: str
    status: BuildState
    mode: BuildMode = BuildMode.MODE_A


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _row_to_build_row(row: sqlite3.Row | tuple[Any, ...]) -> BuildRow:
    """Hydrate a ``builds`` row into :class:`BuildRow`."""
    if isinstance(row, sqlite3.Row):
        data = {key: row[key] for key in row.keys()}
    else:
        # Defensive: the row factory might not be ``sqlite3.Row`` in
        # exotic test wirings. We expect the exact column ordering of
        # ``SELECT *`` against the schema in ``schema.sql``.
        keys = (
            "build_id",
            "feature_id",
            "repo",
            "branch",
            "feature_yaml_path",
            "project",
            "status",
            "triggered_by",
            "originating_adapter",
            "originating_user",
            "correlation_id",
            "parent_request_id",
            "queued_at",
            "started_at",
            "completed_at",
            "worktree_path",
            "pr_url",
            "error",
            "max_turns",
            "sdk_timeout_seconds",
            "pending_approval_request_id",
            "mode",
            "profile",
            # The additive columns, in ``ALTER TABLE`` order — which is the
            # order SQLite returns them for ``SELECT *``: v6, v7, v8's
            # ``task_id`` (the fix journey's durable subject), then v9's
            # ``terminal_class`` (timeout truth). The tail was short by two
            # before v8 added a third, which would have shifted ``task_id``
            # onto ``last_coach_score``'s value. EVERY future ALTER TABLE
            # must append here in the same breath — this tuple is positional,
            # so an omission silently reads the WRONG COLUMN's value rather
            # than failing.
            "last_coach_score",
            "budget_breach",
            "task_id",
            "terminal_class",
            "merge_branch",
            "start_commit",
            "target_branch",
            "memory_project",
            "launch_settings",
            "source_commit",
            # v20 (requirement amendments, 24 October 2026).
            "requirement_amendment_required",
            # NOT the two mission columns (17 October 2026): they are outside
            # the migration ladder, added only when a probe finds them
            # missing, so this tuple stays the ladder's columns and a plain
            # tuple row reads them as not recorded. A ``sqlite3.Row`` (every
            # production read) carries them by name.
        )
        data = dict(zip(keys, row, strict=False))

    return BuildRow(
        build_id=data["build_id"],
        feature_id=data["feature_id"],
        repo=data["repo"],
        branch=data["branch"],
        feature_yaml_path=data["feature_yaml_path"],
        project=data.get("project"),
        status=BuildState(data["status"]),
        triggered_by=data["triggered_by"],
        originating_adapter=data.get("originating_adapter"),
        originating_user=data.get("originating_user"),
        correlation_id=data["correlation_id"],
        parent_request_id=data.get("parent_request_id"),
        queued_at=datetime.fromisoformat(data["queued_at"]),
        started_at=(
            datetime.fromisoformat(data["started_at"])
            if data.get("started_at")
            else None
        ),
        completed_at=(
            datetime.fromisoformat(data["completed_at"])
            if data.get("completed_at")
            else None
        ),
        worktree_path=data.get("worktree_path"),
        pr_url=data.get("pr_url"),
        error=data.get("error"),
        max_turns=int(data.get("max_turns") or 5),
        sdk_timeout_seconds=int(data.get("sdk_timeout_seconds") or 1800),
        pending_approval_request_id=data.get("pending_approval_request_id"),
        mode=BuildMode(data.get("mode") or BuildMode.MODE_A.value),
        profile=data.get("profile"),
        task_id=data.get("task_id"),
        terminal_class=data.get("terminal_class"),
        merge_branch=data.get("merge_branch"),
        start_commit=data.get("start_commit"),
        target_branch=data.get("target_branch"),
        memory_project=data.get("memory_project"),
        launch_settings=data.get("launch_settings"),
        source_commit=data.get("source_commit"),
        mission_id=data.get("mission_id"),
        mission_role=data.get("mission_role"),
    )


def _row_to_status_view(row: sqlite3.Row) -> BuildStatusView:
    """Hydrate a narrow status-projection row into :class:`BuildStatusView`."""
    # ``sqlite3.Row`` raises IndexError for unknown keys, so we tolerate
    # legacy rows that pre-date the ``mode`` column by falling back to
    # MODE_A. This keeps ``forge status`` working through the upgrade
    # window even if the additive migration has not yet run.
    try:
        raw_mode = row["mode"]
    except (IndexError, KeyError):
        raw_mode = None
    # Same tolerance for v9's ``terminal_class``: a projection built before
    # this lane (or a database that has not yet run the v9 migration) simply
    # has no such key, and "not classified" is the honest read.
    try:
        raw_terminal_class = row["terminal_class"]
    except (IndexError, KeyError):
        raw_terminal_class = None
    return BuildStatusView(
        build_id=row["build_id"],
        feature_id=row["feature_id"],
        status=BuildState(row["status"]),
        queued_at=datetime.fromisoformat(row["queued_at"]),
        started_at=(
            datetime.fromisoformat(row["started_at"]) if row["started_at"] else None
        ),
        completed_at=(
            datetime.fromisoformat(row["completed_at"]) if row["completed_at"] else None
        ),
        pr_url=row["pr_url"],
        error=row["error"],
        mode=BuildMode(raw_mode) if raw_mode else BuildMode.MODE_A,
        terminal_class=str(raw_terminal_class) if raw_terminal_class else None,
    )


def _row_to_stage_entry(row: sqlite3.Row) -> StageLogEntry:
    """Hydrate a ``stage_log`` row into :class:`StageLogEntry`."""
    raw_details = row["details_json"]
    try:
        details = json.loads(raw_details) if raw_details else {}
    except json.JSONDecodeError:
        # Malformed legacy rows are surfaced as empty details; callers
        # that need to see the raw bytes can read the table directly.
        logger.warning(
            "stage_log row for build_id=%r has malformed details_json; "
            "returning empty dict",
            row["build_id"],
        )
        details = {}

    return StageLogEntry(
        build_id=row["build_id"],
        stage_label=row["stage_label"],
        target_kind=row["target_kind"],
        target_identifier=row["target_identifier"],
        status=row["status"],
        gate_mode=row["gate_mode"],
        coach_score=row["coach_score"],
        threshold_applied=row["threshold_applied"],
        started_at=datetime.fromisoformat(row["started_at"]),
        completed_at=datetime.fromisoformat(row["completed_at"]),
        duration_secs=row["duration_secs"],
        details=details,
    )


# ---------------------------------------------------------------------------
# Main facade
# ---------------------------------------------------------------------------


class SqliteLifecyclePersistence:
    """Concrete SQLite-backed lifecycle persistence.

    Holds a writer connection (the long-lived agent-runtime connection
    from :func:`forge.adapters.sqlite.connect.connect_writer`) and a
    derived ``db_path`` so reads can open fresh ``read_only_connect``
    handles (per ADR-ARCH-013 — CLI never writes).

    The class is the *facade* for every lifecycle write and read. The
    seven ``Sqlite*`` Protocol-implementing classes elsewhere in this
    module compose this facade rather than duplicating SQL.

    Args:
        connection: Writer connection produced by
            :func:`forge.adapters.sqlite.connect.connect_writer`. The
            persistence layer treats this connection as autocommit
            (``isolation_level=None``) and manages transactions via
            explicit ``BEGIN IMMEDIATE`` / ``COMMIT`` statements.
        db_path: Filesystem path to the database file. Optional; when
            omitted, derived from ``PRAGMA database_list`` on the
            writer connection. For in-memory databases the path is
            empty and reads fall back to the writer connection (tests
            only — production always has a real file).
    """

    def __init__(
        self,
        *,
        connection: sqlite3.Connection,
        db_path: Path | None = None,
    ) -> None:
        self._cx = connection
        # ``sqlite3.Row`` factory is needed by the read-side projections.
        if connection.row_factory is None:
            connection.row_factory = sqlite3.Row
        if db_path is None:
            db_path = self._derive_db_path(connection)
        self._db_path = db_path

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def connection(self) -> sqlite3.Connection:
        """Return the underlying writer connection (for tests / diagnostics)."""
        return self._cx

    @property
    def db_path(self) -> Path | None:
        """Return the database path used to open read-only connections."""
        return self._db_path

    # ------------------------------------------------------------------
    # Reader helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _derive_db_path(connection: sqlite3.Connection) -> Path | None:
        """Return the database file path from ``PRAGMA database_list``.

        Returns ``None`` for in-memory connections (file column is the
        empty string in that case).
        """
        try:
            row = connection.execute("PRAGMA database_list;").fetchone()
        except sqlite3.Error:
            return None
        if not row:
            return None
        # PRAGMA database_list rows: (seq, name, file).
        try:
            file_path = row[2] if len(row) >= 3 else None
        except (IndexError, TypeError):
            return None
        if not file_path:
            return None
        return Path(file_path)

    @contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        """Open a read-only connection (or fall back to the writer).

        AC-010: ``All read paths use ``read_only_connect()``. We open a
        fresh ro handle per call so concurrent CLI invocations do not
        contend with the writer's lock. For in-memory test databases
        (path is ``None``) we transparently fall back to the writer
        connection because in-memory SQLite is per-connection.
        """
        if self._db_path is None or str(self._db_path) in ("", ":memory:"):
            # In-memory or unresolvable path: reuse the writer connection.
            yield self._cx
            return

        cx = read_only_connect(self._db_path)
        cx.row_factory = sqlite3.Row
        try:
            yield cx
        finally:
            cx.close()

    # ------------------------------------------------------------------
    # Write API — apply_transition: SOLE writer of ``builds.status``
    # ------------------------------------------------------------------

    def apply_transition(self, transition: Transition) -> None:
        """Persist a :class:`Transition` against the ``builds`` row.

        This is the **sole** function in the entire ``src/forge`` tree
        that issues ``UPDATE builds SET status = ?`` (concern sc_001 /
        AC-002). Every other state-changing write composes a
        :class:`Transition` via
        :func:`forge.lifecycle.state_machine.transition` and routes it
        through this method.

        The signature accepts a single positional/keyword argument named
        ``transition`` whose annotation is :class:`Transition`. Raw
        ``status=`` kwargs are refused by signature (AC-003).

        Field semantics:

        * ``started_at`` is populated from ``occurred_at`` when the
          target state is ``PREPARING`` or ``RUNNING`` and the existing
          column is ``NULL`` (idempotent — a re-entry from
          ``INTERRUPTED`` does not overwrite the original start time).
        * ``completed_at`` is populated from ``transition.completed_at``
          when the target state is terminal (the state machine guarantees
          it is non-``None`` for terminal targets — Group G data
          integrity invariant).
        * ``error`` and ``pr_url`` are written verbatim when present.
        * ``pending_approval_request_id`` is set verbatim — when the
          target is ``PAUSED`` it carries the request id (F4 / AC-004);
          when the target is anything else it is cleared (the
          :class:`Transition` default is ``None``).

        The whole UPDATE happens inside a ``BEGIN IMMEDIATE`` block
        (AC-009). The optimistic-concurrency check on the
        ``WHERE status = ?`` predicate guards against another writer
        having transitioned the row in between the caller composing the
        Transition and this UPDATE — a 0-row update raises a
        :class:`RuntimeError`.

        Args:
            transition: The :class:`Transition` value object produced by
                :func:`forge.lifecycle.state_machine.transition`.

        Raises:
            TypeError: If ``transition`` is not a :class:`Transition`.
            RuntimeError: If the optimistic-concurrency UPDATE matches
                zero rows (the build's state changed underneath us, or
                the row does not exist).
            sqlite3.Error: For any other database error. The transaction
                is rolled back so the row is not partially updated.
        """
        if not isinstance(transition, Transition):
            raise TypeError(
                "apply_transition requires a Transition value object; got "
                f"{type(transition).__name__}"
            )

        # Decide whether this transition writes started_at. We use the
        # SQL ``COALESCE(started_at, ?)`` so an existing started_at is
        # never overwritten — a replay from INTERRUPTED preserves the
        # original wall-clock start.
        writes_started_at = transition.to_state in (
            BuildState.PREPARING,
            BuildState.RUNNING,
        )
        started_at_value = (
            transition.occurred_at.isoformat() if writes_started_at else None
        )
        completed_at_value = (
            transition.completed_at.isoformat()
            if transition.completed_at is not None
            else None
        )

        try:
            self._cx.execute("BEGIN IMMEDIATE;")
            cursor = self._cx.execute(
                """
                UPDATE builds
                   SET status = ?,
                       started_at = COALESCE(started_at, ?),
                       completed_at = COALESCE(?, completed_at),
                       error = COALESCE(?, error),
                       pr_url = COALESCE(?, pr_url),
                       pending_approval_request_id = ?
                 WHERE build_id = ?
                   AND status = ?
                """,
                (
                    transition.to_state.value,
                    started_at_value,
                    completed_at_value,
                    transition.error,
                    transition.pr_url,
                    transition.pending_approval_request_id,
                    transition.build_id,
                    transition.from_state.value,
                ),
            )
            if cursor.rowcount == 0:
                self._cx.execute("ROLLBACK;")
                raise RuntimeError(
                    "apply_transition: optimistic concurrency check failed "
                    f"for build_id={transition.build_id!r} "
                    f"({transition.from_state.value} -> "
                    f"{transition.to_state.value}); the row's state may "
                    "have changed underneath us, or the row does not exist"
                )
            self._cx.execute("COMMIT;")
        except sqlite3.Error:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover - rollback failure is rare
                pass
            raise

    # ------------------------------------------------------------------
    # Write API — record_pending_build
    # ------------------------------------------------------------------

    def record_pending_build(
        self,
        payload: Any,
        *,
        mode: BuildMode | str | None = None,
        profile: str | None = None,
        admitted: Any = None,
    ) -> str:
        """Insert a fresh ``builds`` row in state ``QUEUED``.

        The build_id is derived from ``payload.feature_id`` and
        ``payload.queued_at`` per :func:`forge.lifecycle.identifiers.derive_build_id`
        and returned to the caller for downstream correlation.

        Translates ``IntegrityError`` on the unique
        ``(feature_id, correlation_id)`` index into
        :class:`DuplicateBuildError` (AC-005 / Group B "duplicate
        refused"). The transaction is rolled back so neither the
        primary row nor any side rows become visible.

        Args:
            payload: Pydantic ``BuildQueuedPayload`` from
                :mod:`nats_core.events`. Typed as :class:`Any` here so
                the import does not pin the persistence layer to the
                wire-event package — the persistence layer only reads
                attributes and never instantiates the type. If the
                payload exposes a ``mode`` attribute and the keyword
                argument is omitted, that value is used.
            mode: Pipeline build mode (TASK-MBC8-001). Defaults to
                :attr:`BuildMode.MODE_A` when neither the keyword nor
                ``payload.mode`` carries a value, so existing Mode A
                callers continue to work without modification.
            profile: Budget-guard profile name selected by ``forge queue
                --profile`` (FEAT-UBS-002 / TASK-UBS-002-integration).
                Persisted to ``builds.profile`` so the daemon can resolve
                caps via ``config.budget.resolve(row.profile)``. Defaults
                to ``None`` (no per-build profile → the daemon applies
                ``config.budget.default_profile``); like ``mode`` it also
                falls back to sniffing ``payload.profile`` when the keyword
                is omitted, but ``BuildQueuedPayload`` carries no profile
                field today (option §2(b) is barred) so the CLI passes it
                explicitly.
            admitted: The facts a prepared feature's admission established
                (4 October 2026; :class:`forge.pipeline.prepared_admission.
                AdmittedBuild`, read here by attribute so this layer does not
                import it): ``start_commit``, ``target_branch``,
                ``source_commit``, ``memory_project`` and ``launch_settings``.
                Given only for a build with no planning run behind it; the row
                then records those facts instead of copying "nothing" from a
                planning run that does not exist. ``None`` (every other caller)
                copies from the planning run exactly as before.

        Returns:
            The derived ``build_id``.

        Raises:
            DuplicateBuildError: If the ``(feature_id, correlation_id)``
                pair already exists.
            sqlite3.Error: For any other database error.
        """
        feature_id: str = payload.feature_id
        correlation_id: str = payload.correlation_id
        queued_at: datetime = payload.queued_at
        build_id = derive_build_id(feature_id, queued_at)
        # Resolve the build mode: explicit kwarg wins, otherwise sniff
        # ``payload.mode``, otherwise default to MODE_A.
        if mode is None:
            mode = getattr(payload, "mode", None)
        resolved_mode: BuildMode = (
            BuildMode(mode) if mode is not None else BuildMode.MODE_A
        )
        # Resolve the budget profile: explicit kwarg wins, otherwise sniff
        # ``payload.profile`` (absent on today's nats-core payload —
        # §2(b) barred), otherwise NULL = the daemon's default_profile.
        if profile is None:
            profile = getattr(payload, "profile", None)
        # Resolve the fix journey's subject (``schema_v8.sql``). The queue has
        # always put ``task_id`` on the wire for a mode-c build (required iff
        # mode-c by the nats-core validator) and nothing persisted it, so the
        # conductor had no durable subject to dispatch ``/task-review`` against.
        # Sniffed off the payload rather than added as a kwarg: every caller
        # already passes the payload, and the wire field is the single source.
        # ``None`` for Mode A / Mode B — the routine path is untouched.
        task_id: str | None = getattr(payload, "task_id", None)
        # Where the work started (``schema_v12.sql``; one true copy, item 1).
        # The planning run wrote the commit and the target branch down before
        # it cut the first branch; the build carries the SAME two facts, copied
        # here — the one place a build row is ever inserted — from the planning
        # run with this build's correlation id. A build with no planning run
        # behind it (a hand-queued build) leaves both NULL, which reads back as
        # "not recorded" rather than as a guess.
        # A ledger that has not had the starting-rule migration applied yet has
        # neither column; the row is still written, and reads back as "not
        # recorded", which is the truth about it.
        records_start_point = self._builds_record_the_start_point()
        start_commit, target_branch = (
            self._planning_start_point(correlation_id)
            if records_start_point
            else (None, None)
        )
        # A PREPARED feature (4 October 2026): no planning run, so its own
        # admission fetched the remote and read the declarations at the commit
        # it admitted. Those facts are recorded here, at the same single INSERT
        # site, by the same columns — one admitted revision for the build, its
        # declarations, its deploy settings and its merge card.
        if admitted is not None and records_start_point:
            start_commit = getattr(admitted, "start_commit", None) or None
            target_branch = getattr(admitted, "target_branch", None) or None
        # A REPAIR (design "One sandbox per project", section 2.4a, 18 October
        # 2026). A repair's correlation id is ``fix-<the build it repairs>``
        # and no planning run is filed under it, so it used to be recorded
        # with no memory name and no start commit, and ran with no memory. It
        # now takes the memory name, start commit and launch settings of the
        # build it repairs, but only when that build is in this ledger and is
        # of the same repository. Otherwise it takes nothing, from anywhere.
        repair_source = (
            self._repair_source_facts(correlation_id, repo=payload.repo)
            if admitted is None
            else None
        )
        is_a_repair = admitted is None and self._names_a_repair(correlation_id)
        if is_a_repair and records_start_point:
            start_commit = (repair_source or {}).get("start_commit")
        columns = (
            "build_id, feature_id, repo, branch, feature_yaml_path, "
            "status, triggered_by, originating_adapter, "
            "originating_user, correlation_id, parent_request_id, "
            "queued_at, max_turns, sdk_timeout_seconds, mode, profile, "
            "task_id"
        )
        placeholders = "?, ?, ?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
        values: list[Any] = [
            build_id,
            feature_id,
            payload.repo,
            payload.branch,
            payload.feature_yaml_path,
            payload.triggered_by,
            payload.originating_adapter,
            payload.originating_user,
            correlation_id,
            payload.parent_request_id,
            queued_at.isoformat(),
            int(payload.max_turns),
            int(payload.sdk_timeout_seconds),
            resolved_mode.value,
            profile,
            task_id,
        ]
        if records_start_point:
            columns += ", start_commit, target_branch"
            placeholders += ", ?, ?"
            values += [start_commit, target_branch]
        # Which memory this work belongs to (``schema_v13.sql``; item 2), by
        # the same rule and from the same planning run: the name the project
        # declared at ``start_commit``, copied onto the build here so the
        # launch can hand it over on purpose. A ledger without the column, or
        # a build with no planning run, records nothing — which reads back as
        # "not recorded", never as "guardkit".
        records_memory_project = self._builds_record_the_memory_project()
        if records_memory_project:
            columns += ", memory_project"
            placeholders += ", ?"
            if admitted is not None:
                memory_name = getattr(admitted, "memory_project", None) or None
            elif is_a_repair:
                memory_name = (repair_source or {}).get("memory_project")
            else:
                memory_name = self._planning_memory_project(correlation_id)
            values.append(memory_name)
        # And the NAMES the project said its own builds need
        # (``schema_v14.sql``), by the same rule, out of the same file at the
        # same commit, from the same planning run. Names only; the launch takes
        # each value from the launching process, and only if it has one. A
        # ledger without the column, or a build with no planning run, records
        # nothing — which reads back as "not declared", and the build is
        # launched with the factory's own list exactly as before.
        if self._builds_record_the_launch_settings():
            columns += ", launch_settings"
            placeholders += ", ?"
            if admitted is not None:
                settings = json.dumps(
                    [str(name).strip() for name in getattr(admitted, "launch_settings", ())]
                )
            elif is_a_repair:
                settings = (repair_source or {}).get("launch_settings")
            else:
                settings = self._planning_launch_settings(correlation_id)
            values.append(settings)
        # The exact commit a prepared feature was admitted at
        # (``schema_v17.sql``). Only an admission writes it; it is what tells
        # the runner to build that commit rather than a branch that may move.
        if admitted is not None and self._builds_record_the_source_commit():
            columns += ", source_commit"
            placeholders += ", ?"
            values.append(getattr(admitted, "source_commit", None) or None)
        from forge.planning.requirement_amendment_store import _plan
        amendment = _plan(self._cx, correlation_id) if not is_a_repair and admitted is None else None
        if not is_a_repair and admitted is None:
            scope_column = any(row[1] == "requirement_amendment_paths" for row in self._cx.execute("PRAGMA table_info(planning_runs)"))
            original_scope = self._cx.execute("SELECT requirement_amendment_paths FROM planning_runs WHERE correlation_id=?", (correlation_id,)).fetchone() if scope_column else None
            if original_scope and json.loads(original_scope[0]) and amendment is None:
                raise ValueError("scoped planning request lacks explicit proposed/absent amendment binding")
        if amendment is not None:
            if amendment.get("qa_receipts") is None:
                raise ValueError("requirement amendment final planning source is not frozen")
            if amendment["repo"] != payload.repo or amendment["feature_id"] != feature_id or amendment.get("planning_branch") != payload.branch:
                raise ValueError("requirement amendment planning/build identity mismatch")
            columns += ", requirement_amendment_required"
            placeholders += ", ?"
            values.append(1)
        # Which mission this build belongs to (missions design, 17 October
        # 2026, section 5), copied here from the mission attempt filed under
        # this correlation id. A build that is no mission's records nothing.
        mission_id = self._mission_of_attempt(correlation_id)
        if mission_id is not None:
            columns += ", mission_id, mission_role"
            placeholders += ", ?, 'feature'"
            values.append(mission_id)

        try:
            self._cx.execute("BEGIN IMMEDIATE;")
            self._cx.execute(
                f"INSERT INTO builds ({columns}) VALUES ({placeholders})",
                tuple(values),
            )
            if admitted is not None:
                # WHAT THE ADMISSION FOUND (17 October 2026, Codex
                # implementation review R4), in the same transaction as the
                # row: whether the project declared a signed-off reference
                # record at the admitted commit, and its path. The merge card
                # reads it when that commit cannot be read later. A stage row,
                # not a new column, so the ledger's schema stays as it is.
                stamp = queued_at.isoformat()
                self._cx.execute(
                    "INSERT INTO stage_log (build_id, stage_label, target_kind, "
                    "target_identifier, status, started_at, completed_at, "
                    "duration_secs, details_json) VALUES "
                    "(?, ?, 'local_tool', ?, 'PASSED', ?, ?, 0.0, ?)",
                    (
                        build_id,
                        PREPARED_ADMISSION_STAGE,
                        PREPARED_ADMISSION_STAGE,
                        stamp,
                        stamp,
                        json.dumps(
                            {
                                "reference_signed_off": getattr(
                                    admitted, "reference_signed_off", None
                                )
                                or None
                            }
                        ),
                    ),
                )
            self._cx.execute("COMMIT;")
        except sqlite3.IntegrityError as exc:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover
                pass
            # Translate the unique-index violation into the domain error.
            # The IntegrityError message includes the constraint name or
            # column list — we don't parse it; we just look up whether
            # a duplicate row already exists with this (feature, corr).
            raise DuplicateBuildError(feature_id, correlation_id) from exc
        except sqlite3.Error:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover
                pass
            raise

        return build_id

    # ------------------------------------------------------------------
    # Read API — pick_next_pending (TASK-MBC8-009)
    # ------------------------------------------------------------------

    def pick_next_pending(self, project: str | None = None) -> BuildRow | None:
        """Return the oldest QUEUED build for ``project`` in FIFO order.

        TASK-MBC8-009 / FEAT-FORGE-008 acceptance criterion: the queue
        picker returns builds in their **original FIFO order regardless
        of mode**. There is no mode-based priority — every queued build
        is its own lifecycle (ASSUM-016) and a Mode A build queued at
        ``T0`` is picked before a Mode B build queued at ``T1`` even
        though the Mode B chain is shorter.

        This method is the canonical spelling referenced by the
        FEAT-FORGE-008 task brief; it composes
        :class:`forge.lifecycle.queue.SqliteSequentialQueuePicker`
        which already implements the correct ``ORDER BY queued_at ASC``
        semantics. The wrapper exists so callers asking for "the queue
        picker" via the persistence facade have one entrypoint instead
        of having to import a sibling module.

        The picker still respects sequential discipline (per-project
        blocking states from :data:`BLOCKING_STATES`); it never returns
        a row when an in-flight build for the same project is occupying
        the slot. ``project=None`` is the fleet-wide scope and uses
        ``IS NULL`` SQLite semantics — see
        :class:`SqliteSequentialQueuePicker` for the full contract.

        Args:
            project: Project name (``None`` = fleet-wide scope).

        Returns:
            The oldest QUEUED :class:`BuildRow` for ``project``, or
            ``None`` if the project is busy or has nothing queued.
        """
        # Local import to avoid a top-level circular import between
        # ``persistence`` (which queue.py composes) and ``queue`` (which
        # imports this module's facade).
        from forge.lifecycle.queue import SqliteSequentialQueuePicker

        picker = SqliteSequentialQueuePicker(self)
        return picker.next_build_to_pick(project)

    # ------------------------------------------------------------------
    # Write API — queue_build (TASK-MBC8-001)
    # ------------------------------------------------------------------

    def queue_build(
        self,
        payload: Any,
        *,
        mode: BuildMode | str | None = None,
        profile: str | None = None,
    ) -> str:
        """Mode-aware alias of :meth:`record_pending_build`.

        TASK-MBC8-001 surfaces a ``queue_build`` entry-point that accepts
        an explicit ``mode: BuildMode`` keyword so the supervisor and
        future Mode B / Mode C planners can opt in to a specific chain
        shape without depending on the ``payload.mode`` sniffing
        behaviour. The implementation forwards to
        :meth:`record_pending_build` so there is still exactly one
        ``INSERT INTO builds`` site (sc_001-style "single writer"
        cohesion).

        Args:
            payload: Same duck-typed ``BuildQueuedPayload`` accepted by
                :meth:`record_pending_build`.
            mode: Pipeline build mode. Defaults to
                :attr:`BuildMode.MODE_A` so omitting the keyword
                preserves Mode A behaviour.
            profile: Budget-guard profile name (FEAT-UBS-002). Forwarded
                to :meth:`record_pending_build`; ``None`` persists NULL so
                the daemon applies ``config.budget.default_profile``.

        Returns:
            The derived ``build_id`` string.
        """
        return self.record_pending_build(payload, mode=mode, profile=profile)

    # ------------------------------------------------------------------
    # Write API — record_stage
    # ------------------------------------------------------------------

    def record_stage(self, entry: StageLogEntry) -> None:
        """Append a row to the ``stage_log`` table.

        Used by dispatchers, the cancel/skip handler (via
        :class:`SqliteStageSkipRecorder`) and the per-turn supervisor
        recorder. The ``details`` dict is JSON-encoded into the
        ``details_json`` column.
        """
        if not isinstance(entry, StageLogEntry):
            raise TypeError(
                f"record_stage requires a StageLogEntry; got {type(entry).__name__}"
            )

        try:
            self._cx.execute("BEGIN IMMEDIATE;")
            self._cx.execute(
                """
                INSERT INTO stage_log (
                    build_id, stage_label, target_kind, target_identifier,
                    status, gate_mode, coach_score, threshold_applied,
                    started_at, completed_at, duration_secs, details_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.build_id,
                    entry.stage_label,
                    entry.target_kind,
                    entry.target_identifier,
                    entry.status,
                    entry.gate_mode,
                    entry.coach_score,
                    entry.threshold_applied,
                    entry.started_at.isoformat(),
                    entry.completed_at.isoformat(),
                    float(entry.duration_secs),
                    json.dumps(entry.details, sort_keys=True, default=str),
                ),
            )
            self._cx.execute("COMMIT;")
        except sqlite3.Error:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover
                pass
            raise

    # ------------------------------------------------------------------
    # Write API — record_last_coach_score
    # ------------------------------------------------------------------

    def record_last_coach_score(self, build_id: str, score: float) -> None:
        """Persist the most recent Coach score onto the ``builds`` row.

        Write side of the coach-score store (``schema_v6.sql``). The
        lifecycle bridge's ``build_state_recorder`` calls this per
        ``stage-complete`` / ``build-paused`` envelope that carries a
        ``coach_score``, so the last such write wins — the value read back
        by :meth:`read_last_coach_score` (the ``min_coach_score`` budget
        floor's reader) reflects the most recent gated stage.

        This is a **status-preserving** UPDATE of ``last_coach_score``
        alone — it never touches ``status``, so it is orthogonal to the
        single-transition-owner rule (``apply_transition`` remains the sole
        ``builds.status`` writer). A terminal row is a legal target: the
        score is a record of what happened, not a lifecycle change. A
        missing ``build_id`` matches zero rows and is a quiet no-op,
        consistent with the module's other concurrent-race handling.

        Args:
            build_id: The build whose latest Coach score is being recorded.
            score: The Coach score (0.0–1.0 in the UBS1C runner).

        Raises:
            ValueError: If ``build_id`` is empty.
            sqlite3.Error: For any database error. The transaction is
                rolled back so the row is not left partially updated.
        """
        if not build_id:
            raise ValueError("record_last_coach_score: build_id must be non-empty")

        try:
            self._cx.execute("BEGIN IMMEDIATE;")
            self._cx.execute(
                """
                UPDATE builds
                   SET last_coach_score = ?
                 WHERE build_id = ?
                """,
                (float(score), build_id),
            )
            self._cx.execute("COMMIT;")
        except sqlite3.Error:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover - rollback failure is rare
                pass
            raise

    # ------------------------------------------------------------------
    # Write API — record_worktree_path (conductor activation §1)
    # ------------------------------------------------------------------

    def record_worktree_path(self, build_id: str, path: str) -> None:
        """Persist the materialised worktree onto the ``builds`` row.

        ``builds.worktree_path`` had ZERO write sites before this method
        (the one INSERT omits the column and none of the UPDATEs touched
        it), which is why every production fix-journey dispatch refused
        pre-spawn: the conductor dispatcher, the commit probe and the
        gates reader all read this column and all three correctly refuse
        to guess when it is NULL. The daemon's worktree writer
        (:mod:`forge.cli._conductor_worktree`) calls this the moment the
        tree exists, before the journey is spawned.

        This is a **status-preserving** UPDATE of ``worktree_path``
        alone, deliberately narrow: ``apply_transition`` remains the sole
        writer of ``builds.status`` and its column set stays closed (the
        activation design's explicit ruling — the pattern here is
        :meth:`record_last_coach_score`, not a widened transition). A
        missing ``build_id`` matches zero rows and is a quiet no-op,
        consistent with this module's other concurrent-race handling; the
        caller proves the row exists before it materialises anything.

        Last write wins. The reuse arm re-records the same path on a
        redelivery, which is a no-op in value terms and keeps the column
        true if a partially-written row ever lost it.

        Args:
            build_id: The build whose worktree was materialised.
            path: Absolute path of the worktree. Non-blank — recording an
                empty string would read back exactly like the NULL the
                consumers refuse on, but without the honesty.

        Raises:
            ValueError: If ``build_id`` or ``path`` is empty.
            sqlite3.Error: For any database error. The transaction is
                rolled back so the row is not left partially updated.
        """
        if not build_id:
            raise ValueError("record_worktree_path: build_id must be non-empty")
        if not path or not path.strip():
            raise ValueError(
                "record_worktree_path: path must be a non-blank absolute path "
                "— a blank worktree_path reads back exactly like the NULL the "
                "dispatch refuses on"
            )

        try:
            self._cx.execute("BEGIN IMMEDIATE;")
            self._cx.execute(
                """
                UPDATE builds
                   SET worktree_path = ?
                 WHERE build_id = ?
                """,
                (path, build_id),
            )
            self._cx.execute("COMMIT;")
        except sqlite3.Error:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover - rollback failure is rare
                pass
            raise

    # ------------------------------------------------------------------
    # Write API — record_merge_branch (the branch the merge word merges,
    # schema_v11; rewrite-on-refusal spec Part M, rule 54)
    # ------------------------------------------------------------------

    def _builds_record_the_start_point(self) -> bool:
        """Does this ledger have the starting-rule columns on ``builds``?

        Asked once per facade and remembered. A ledger from before the
        migration answers no, and a build queued against it is still written —
        with nothing recorded about where it started, which is exactly what a
        reader is then told.
        """
        cached = getattr(self, "_start_point_columns", None)
        if cached is not None:
            return bool(cached)
        try:
            names = {
                row[1] for row in self._cx.execute("PRAGMA table_info(builds);")
            }
        except sqlite3.Error:
            names = set()
        answer = {"start_commit", "target_branch"} <= names
        self._start_point_columns = answer
        return answer

    def _planning_start_point(
        self, correlation_id: str
    ) -> tuple[str | None, str | None]:
        """The planning run's recorded starting point, or ``(None, None)``.

        Read-only and forgiving on purpose: a ledger that has not had the
        starting-rule migration applied, or a correlation id with no planning
        run behind it, answers "nothing recorded" rather than failing a build
        that is otherwise fine.
        """
        if not correlation_id:
            return None, None
        try:
            row = self._cx.execute(
                """
                SELECT start_commit, target_branch
                  FROM planning_runs
                 WHERE correlation_id = ?
                """,
                (correlation_id,),
            ).fetchone()
        except sqlite3.Error:
            return None, None
        if row is None:
            return None, None
        commit = row["start_commit"] if isinstance(row, sqlite3.Row) else row[0]
        branch = row["target_branch"] if isinstance(row, sqlite3.Row) else row[1]
        return (commit or None), (branch or None)

    def read_start_point(self, build_id: str) -> BuildStartPoint:
        """Where this build's work started — or, honestly, that nobody wrote it down.

        A build queued before the starting rule existed, or queued by hand
        with no planning run behind it, comes back with ``recorded=False`` and
        the sentence "not recorded". Nothing here ever substitutes a commit it
        found some other way: an unrecorded start is a fact about the record,
        not a puzzle to solve.
        """
        try:
            row = self._cx.execute(
                """
                SELECT start_commit, target_branch
                  FROM builds
                 WHERE build_id = ?
                """,
                (build_id,),
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is None:
            return BuildStartPoint(build_id=build_id, recorded=False)
        commit = row["start_commit"] if isinstance(row, sqlite3.Row) else row[0]
        branch = row["target_branch"] if isinstance(row, sqlite3.Row) else row[1]
        if not commit or not branch:
            return BuildStartPoint(build_id=build_id, recorded=False)
        return BuildStartPoint(
            build_id=build_id,
            recorded=True,
            start_commit=str(commit),
            target_branch=str(branch),
        )

    def has_planning_run(self, correlation_id: str | None) -> bool:
        """Is there a planning run filed under ``correlation_id``?

        The dispatch path asks this before it admits a build (4 October 2026):
        a build with a planning run copies that run's facts, and one without
        is a prepared feature whose own admission establishes them. Forgiving
        like its siblings: a ledger that cannot answer reads as "there is one",
        so a read fault never sends a planned build down the prepared route.
        """
        if not correlation_id:
            return False
        try:
            row = self._cx.execute(
                "SELECT 1 FROM planning_runs WHERE correlation_id = ? LIMIT 1",
                (correlation_id,),
            ).fetchone()
        except sqlite3.Error:
            return True
        return row is not None

    def _mission_of_attempt(self, correlation_id: str | None) -> str | None:
        """The mission id of the attempt filed under ``correlation_id``, or None.

        None as well on a ledger without the mission tables or the two
        ``builds`` columns, so nothing is written that could not be read.
        """
        if not correlation_id:
            return None
        from forge.lifecycle.missions import builds_record_missions

        if not builds_record_missions(self._cx):
            return None
        try:
            row = self._cx.execute(
                "SELECT mission_id FROM mission_attempts WHERE correlation_id = ?",
                (correlation_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        return str(row[0]) if row is not None else None

    def record_mission_merge_build(
        self,
        *,
        mission_id: str,
        correlation_id: str,
        feature_id: str,
        repo: str,
        branch: str,
        feature_yaml_path: str,
        originating_user: str | None,
        start_commit: str,
        target_branch: str,
        queued_at: datetime,
        memory_project: str | None = None,
        launch_settings: Sequence[str] | None = None,
    ) -> str | None:
        """The mission's own merge build: one ``builds`` row, one transaction.

        ``None``, with nothing written, for a mission with a stop asked for
        (section 11) and no merge build yet.

        Missions design, section 7. The merge card and the press are keyed by
        a build, so at READY the mission gets a row of its own, never the last
        feature's:

        * ``build_id = build-<last landed FEAT>-<timestamp>``, the usual shape;
        * ``mission_role = 'mission-merge'`` and ``mission_id``;
        * ``correlation_id`` is the mission's own (whose routing seed was
          committed when its plan was approved);
        * ``branch`` is the mission branch, and ``merge_branch`` is
          ``forge/source/<build_id>``, the frozen local copy of the tip;
        * ``feature_yaml_path`` is the last landed feature's file;
        * ``COMPLETE``, ``triggered_by = 'forge-internal'``;
        * the start point is main's tip now, on the remote's default branch;
        * ``memory_project`` and ``launch_settings`` are the last landed
          feature's (17 October 2026, the live trial): the preview's deploy
          stage and the press read the build's declared settings off this
          row, and a row without them asked for none, so the preview ran
          with no browser path and the press would have run with memory off.
          ``launch_settings`` is stored as the JSON list of names, as at the
          one build INSERT; ``None`` leaves it not declared.

        Idempotent per mission: a second call returns the row already written
        and writes nothing. Raises ``RuntimeError`` on a ledger without the
        mission columns.
        """
        from forge.lifecycle.missions import MISSION_ROLE_MERGE, builds_record_missions

        if not builds_record_missions(self._cx):
            raise RuntimeError(
                "this ledger has no builds.mission_id / builds.mission_role "
                "columns, so a mission's merge build cannot be recorded"
            )
        moment = queued_at.astimezone(UTC) if queued_at.tzinfo else queued_at
        self._cx.execute("BEGIN IMMEDIATE;")
        try:
            existing = self._cx.execute(
                "SELECT build_id FROM builds WHERE mission_id = ? AND mission_role = ?",
                (mission_id, MISSION_ROLE_MERGE),
            ).fetchone()
            if existing is not None:
                self._cx.execute("COMMIT;")
                return str(existing[0])
            # A STOP ASKED FOR FIRST (missions design, section 11): read in
            # this same transaction, so a stop that commits before it leaves
            # no merge build, and a stop after it is refused by the request.
            stopping = self._cx.execute(
                "SELECT stop_requested_at FROM missions WHERE id = ?", (mission_id,)
            ).fetchone()
            if stopping is not None and stopping[0] is not None:
                self._cx.execute("COMMIT;")
                return None
            # The usual shape; a second that is already taken moves on one.
            while True:
                build_id = derive_build_id(feature_id, moment)
                taken = self._cx.execute(
                    "SELECT 1 FROM builds WHERE build_id = ?", (build_id,)
                ).fetchone()
                if taken is None:
                    break
                moment = moment + timedelta(seconds=1)
            stamp = moment.isoformat()
            self._cx.execute(
                "INSERT INTO builds (build_id, feature_id, repo, branch, "
                "feature_yaml_path, status, triggered_by, originating_user, "
                "correlation_id, queued_at, started_at, completed_at, mode, "
                "merge_branch, start_commit, target_branch, mission_id, "
                "mission_role, memory_project, launch_settings) VALUES "
                "(?, ?, ?, ?, ?, 'COMPLETE', "
                "'forge-internal', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    build_id,
                    feature_id,
                    repo,
                    branch,
                    feature_yaml_path,
                    originating_user,
                    correlation_id,
                    stamp,
                    stamp,
                    stamp,
                    BuildMode.MODE_A.value,
                    f"forge/source/{build_id}",
                    start_commit,
                    target_branch,
                    mission_id,
                    MISSION_ROLE_MERGE,
                    memory_project or None,
                    (
                        json.dumps([str(name).strip() for name in launch_settings])
                        if launch_settings is not None
                        else None
                    ),
                ),
            )
            self._cx.execute("COMMIT;")
        except BaseException:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover
                pass
            raise
        return build_id

    def _builds_record_the_source_commit(self) -> bool:
        """Does this ledger have ``builds.source_commit`` (``schema_v17``)?

        Asked once per facade and remembered, exactly as its siblings are.
        """
        cached = getattr(self, "_source_commit_column", None)
        if cached is not None:
            return bool(cached)
        try:
            names = {
                row[1] for row in self._cx.execute("PRAGMA table_info(builds);")
            }
        except sqlite3.Error:
            names = set()
        answer = "source_commit" in names
        self._source_commit_column = answer
        return answer

    def read_source_commit(self, build_id: str) -> str | None:
        """The exact commit this prepared build was admitted at, or ``None``.

        The launch path reads this and hands it to the runner, which then
        builds exactly that commit. ``None`` — a planned build, a build queued
        by hand, a historical row, a ledger without the column — means the
        runner launches exactly as it always has.
        """
        if not self._builds_record_the_source_commit():
            return None
        try:
            row = self._cx.execute(
                "SELECT source_commit FROM builds WHERE build_id = ?",
                (build_id,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        sha = row["source_commit"] if isinstance(row, sqlite3.Row) else row[0]
        return str(sha) if sha else None

    def _builds_record_the_memory_project(self) -> bool:
        """Does this ledger have ``builds.memory_project`` (``schema_v13``)?

        Asked once per facade and remembered, exactly as the starting-rule
        columns are. A ledger from before the migration answers no, and a build
        queued against it is still written — with nothing recorded about which
        memory it belongs to, which is exactly what a reader is then told.
        """
        cached = getattr(self, "_memory_project_column", None)
        if cached is not None:
            return bool(cached)
        try:
            names = {
                row[1] for row in self._cx.execute("PRAGMA table_info(builds);")
            }
        except sqlite3.Error:
            names = set()
        answer = "memory_project" in names
        self._memory_project_column = answer
        return answer

    @staticmethod
    def _names_a_repair(correlation_id: str | None) -> bool:
        """Is this a repair's correlation id (``fix-<build id>``)?"""
        from forge.pipeline.fix_row_producer import source_build_id_from_correlation_id

        return source_build_id_from_correlation_id(correlation_id) is not None

    def _repair_source_facts(
        self, correlation_id: str | None, *, repo: Any
    ) -> dict[str, Any] | None:
        """What a repair copies from the build it repairs, or ``None``.

        ``None`` unless the correlation id names a build (``fix-<build id>``),
        that build is in this ledger, and it is of the same repository as the
        repair (design section 2.4a, Codex R1). Each fact is read only from a
        column this ledger has, and an unrecorded one stays unrecorded. Read
        only and forgiving, like its planning-run siblings: a ledger it cannot
        read answers ``None``, and the repair is recorded with nothing copied.
        """
        from forge.pipeline.fix_row_producer import source_build_id_from_correlation_id

        source = source_build_id_from_correlation_id(correlation_id)
        wanted = str(repo or "").strip()
        if not source or not wanted:
            return None
        try:
            columns = {
                row[1] for row in self._cx.execute("PRAGMA table_info(builds);")
            }
            chosen = [
                name
                for name in ("memory_project", "start_commit", "launch_settings")
                if name in columns
            ]
            row = self._cx.execute(
                f"SELECT {', '.join(['repo', *chosen])} FROM builds WHERE build_id = ?",
                (source,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        if str(row[0] or "").strip() != wanted:
            return None
        return {name: (row[index + 1] or None) for index, name in enumerate(chosen)}

    def _planning_memory_project(self, correlation_id: str) -> str | None:
        """The planning run's recorded memory name, or ``None``.

        Read-only and forgiving on purpose, like its starting-point sibling: a
        ledger without the column, or a correlation id with no planning run
        behind it, answers "nothing recorded" rather than failing a build that
        is otherwise fine.
        """
        if not correlation_id:
            return None
        try:
            row = self._cx.execute(
                """
                SELECT memory_project
                  FROM planning_runs
                 WHERE correlation_id = ?
                """,
                (correlation_id,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        name = row["memory_project"] if isinstance(row, sqlite3.Row) else row[0]
        return str(name) if name else None

    def read_planning_repository_unavailable(self, correlation_id: str | None) -> str | None:
        """The plain line the planning run recorded when its planner could not
        read the repository, or ``None`` (the 1 October planner fix, 1 October 2026).

        Written by the plan leg on its approved ``feature-plan`` record and
        read here so the build gate's card can say it. Read-only and
        forgiving, like the starting-point and memory readers beside it: no
        planning run, no such record, or a ledger that cannot answer is
        ``None`` — the gate card is then exactly what it always was.
        """
        return self._planning_plan_line(correlation_id, "repository_unavailable")


    def read_planning_plan_review_note(self, correlation_id: str | None) -> str | None:
        """The plain line the planning run recorded about the plan's review,
        or ``None``: the plan reviewer's request-traceability score, or that
        the reviewer did not approve the plan (display only). The same query
        and forgiveness as the reader above."""
        return self._planning_plan_line(correlation_id, "plan_review_note")

    def read_planning_plan_advice_note(self, correlation_id: str | None) -> str | None:
        """The planning seat's advice for the approver (its ``Missing
        prerequisite:`` lines first) as one plain line, or ``None`` (step 2,
        26 October 2026). Display only. The same query and forgiveness as the
        readers above."""
        return self._planning_plan_line(correlation_id, "plan_advice_note")

    def read_planning_read_only_note(self, correlation_id: str | None) -> str | None:
        """The plain line the planning run recorded when its plan names files
        the project declares read-only for the builder, or ``None`` (13
        December 2026, :mod:`forge.planning.read_only_plan`). Display only.
        The same query and forgiveness as the readers above."""
        return self._planning_plan_line(correlation_id, "plan_read_only_note")

    def read_planning_task_ids_note(self, correlation_id: str | None) -> str | None:
        """The plain line the planning run recorded when it left the plan's task
        ids as the planner wrote them, or ``None`` (21 December 2026,
        :mod:`forge.planning.own_task_ids`). Display only. The same query and
        forgiveness as the readers above."""
        return self._planning_plan_line(correlation_id, "plan_task_ids_note")

    def _planning_plan_line(self, correlation_id: str | None, key: str) -> str | None:
        """One plain line off the latest approved ``feature-plan`` record."""
        if not correlation_id:
            return None
        try:
            row = self._cx.execute(
                """
                SELECT details_json
                  FROM planning_run_events
                 WHERE correlation_id = ?
                   AND stage_label = 'feature-plan'
                   AND status = 'approved'
                 ORDER BY id DESC
                 LIMIT 1
                """,
                (correlation_id,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        raw = row["details_json"] if isinstance(row, sqlite3.Row) else row[0]
        try:
            details = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            return None
        line = details.get(key) if isinstance(details, dict) else None
        return str(line) if isinstance(line, str) and line.strip() else None

    def read_memory_project(self, build_id: str) -> str | None:
        """Which memory this build belongs to, or ``None`` for "not recorded".

        The launch path reads this and hands the name to the build on purpose
        (``GUARDKIT_MEMORY_PROJECT``). ``None`` is NOT "guardkit" and must never
        be turned into it: a build launched with no name reads and writes
        nothing under any name unless the project's own working folder declares
        one, which is the same file this name came out of.
        """
        try:
            row = self._cx.execute(
                "SELECT memory_project FROM builds WHERE build_id = ?",
                (build_id,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        name = row["memory_project"] if isinstance(row, sqlite3.Row) else row[0]
        return str(name) if name else None

    def _builds_record_the_launch_settings(self) -> bool:
        """Does this ledger have ``builds.launch_settings`` (``schema_v14``)?

        Asked once per facade and remembered, exactly as its two siblings are.
        A ledger from before the migration answers no, and a build queued
        against it is still written — with nothing recorded about what its
        project asked for, so it is launched with the factory's own list.
        """
        cached = getattr(self, "_launch_settings_column", None)
        if cached is not None:
            return bool(cached)
        try:
            names = {
                row[1] for row in self._cx.execute("PRAGMA table_info(builds);")
            }
        except sqlite3.Error:
            names = set()
        answer = "launch_settings" in names
        self._launch_settings_column = answer
        return answer

    def _planning_launch_settings(self, correlation_id: str) -> str | None:
        """The planning run's recorded setting names, as stored, or ``None``.

        Read-only and forgiving on purpose, like its siblings: a ledger without
        the column, or a correlation id with no planning run behind it, answers
        "not declared" rather than failing a build that is otherwise fine.
        """
        if not correlation_id:
            return None
        try:
            row = self._cx.execute(
                """
                SELECT launch_settings
                  FROM planning_runs
                 WHERE correlation_id = ?
                """,
                (correlation_id,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        raw = row["launch_settings"] if isinstance(row, sqlite3.Row) else row[0]
        return str(raw) if raw else None

    def read_launch_settings(self, build_id: str) -> tuple[str, ...]:
        """The setting NAMES this build's project asked for; empty when none.

        The launch path reads this and appends these names to the factory's own
        list, taking each value from the launching process only if it has one.
        A build with nothing recorded, a ledger without the column and a
        project that asked for nothing all answer the same way here — an empty
        list — because all three mean the same thing at a launch: the factory's
        own list, and nothing else.
        """
        try:
            row = self._cx.execute(
                "SELECT launch_settings FROM builds WHERE build_id = ?",
                (build_id,),
            ).fetchone()
        except sqlite3.Error:
            return ()
        if row is None:
            return ()
        raw = row["launch_settings"] if isinstance(row, sqlite3.Row) else row[0]
        if not raw:
            return ()
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return ()
        if not isinstance(parsed, list):
            return ()
        return tuple(str(name) for name in parsed)

    def record_merge_branch(self, build_id: str, branch: str) -> None:
        """Persist the branch the merge word must merge onto the ``builds`` row.

        The conductor's worktree writer
        (:mod:`forge.cli._conductor_worktree`) calls this the moment it cuts
        the fix journey's own branch (``fix/<task id>-<build8>``), beside
        :meth:`record_worktree_path`. Before this column every reader of the
        merge word derived ``autobuild/<feature id>``, which for a repair is
        the ORIGINAL feature's branch — already on main — so the repair's
        commits would never have reached main.

        This is a **status-preserving** UPDATE of ``merge_branch`` alone, in
        the pattern of :meth:`record_worktree_path`: ``apply_transition``
        remains the sole writer of ``builds.status``. A missing ``build_id``
        matches zero rows and is a quiet no-op; the caller proves the row
        exists before it cuts anything.

        Last write wins. The reuse arm re-records the same branch on a
        redelivery, which is a no-op in value terms.

        A whole feature build never calls this: its column stays NULL and
        every reader falls back to ``autobuild/<feature id>``, so an empty
        value is refused rather than written as a marker that reads like the
        fallback without being it. A feature build that finished on its
        approved part records ``autobuild/<feature id>-approved`` here (the
        merge offer, step 1, 24 October 2026).

        Args:
            build_id: The build whose journey branch was cut.
            branch: The branch the merge word merges. Non-blank.

        Raises:
            ValueError: If ``build_id`` or ``branch`` is blank.
            sqlite3.Error: For any database error. The transaction is
                rolled back so the row is not left partially updated.
        """
        if not build_id:
            raise ValueError("record_merge_branch: build_id must be non-empty")
        if not branch or not branch.strip():
            raise ValueError(
                "record_merge_branch: branch must be a non-blank branch name "
                "— a blank merge_branch reads back like the NULL the readers "
                "fall back from, without being it"
            )

        try:
            self._cx.execute("BEGIN IMMEDIATE;")
            self._cx.execute(
                """
                UPDATE builds
                   SET merge_branch = ?
                 WHERE build_id = ?
                """,
                (branch.strip(), build_id),
            )
            self._cx.execute("COMMIT;")
        except sqlite3.Error:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover - rollback failure is rare
                pass
            raise

    # ------------------------------------------------------------------
    # Write API — record_budget_breach (FEAT-UBS-002 stage 2, DETECT)
    # ------------------------------------------------------------------

    def record_budget_breach(self, build_id: str, detail: str) -> None:
        """Land the daemon's HONEST record of a mid-run budget cap breach.

        Write side of the budget-breach store (``schema_v7.sql``). The
        ``forge serve`` lifecycle-bridge observer calls this on the FIRST cap
        breach it detects for a build, with ``detail`` a compact human-readable
        one-liner (e.g. ``wall_clock: 3712.0s > 3600.0s @ <iso-ts>``).

        **First-write-wins** — the UPDATE carries ``AND budget_breach IS NULL``
        so a *later* breach never overwrites the first, mirroring
        :func:`forge.pipeline.budget_guard.evaluate_budget`'s first-breach-wins
        ordering. A build that has already recorded a breach (or does not
        exist) matches zero rows and is a quiet no-op.

        This is a **status-preserving** UPDATE of ``budget_breach`` alone — it
        never touches ``status``, honouring the honesty law of this lane: the
        daemon records what it *detected*, it does not claim (pause / cancel) a
        state it did not effect. ``apply_transition`` remains the sole
        ``builds.status`` writer.

        Args:
            build_id: The build whose first budget breach is being recorded.
            detail: Compact human-readable breach record (cap, measurement vs
                cap, ISO-8601 timestamp).

        Raises:
            ValueError: If ``build_id`` is empty.
            sqlite3.Error: For any database error. The transaction is rolled
                back so the row is not left partially updated.
        """
        if not build_id:
            raise ValueError("record_budget_breach: build_id must be non-empty")

        try:
            self._cx.execute("BEGIN IMMEDIATE;")
            self._cx.execute(
                """
                UPDATE builds
                   SET budget_breach = ?
                 WHERE build_id = ?
                   AND budget_breach IS NULL
                """,
                (detail, build_id),
            )
            self._cx.execute("COMMIT;")
        except sqlite3.Error:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover - rollback failure is rare
                pass
            raise

    # ------------------------------------------------------------------
    # Write API — record_terminal_class (timeout truth, schema_v9)
    # ------------------------------------------------------------------

    def record_terminal_class(self, build_id: str, terminal_class: str) -> None:
        """Land WHICH of the five deaths a FAILED build died.

        Write side of the terminal-class store (``schema_v9.sql``). The
        lifecycle-bridge observer calls this when a ``build-failed`` envelope
        arrives carrying the runner's class marker, with ``terminal_class`` one
        of ``forge.subagents.build_monitor.TERMINAL_CLASSES``.

        WHAT THIS EXISTS FOR. ``builds.status`` spells five different deaths
        the same way — ``FAILED`` — so nothing downstream could tell a build
        that ran out of time from a build that is broken, which are opposite
        verdicts with opposite next actions. This column is the machine-
        readable difference, and it is strictly BESIDE ``status``, never
        instead of it.

        **First-write-wins** — the UPDATE carries
        ``AND terminal_class IS NULL``, exactly like
        :meth:`record_budget_breach`. The first classification of a build is
        the true one: a JetStream redelivery, a fetch-on-empty replay of the
        same terminal, or a second observer racing the first all re-present
        the SAME verdict, and a later write could only be a duplicate or a
        degradation. A build already classified (or one that does not exist)
        matches zero rows and is a quiet no-op.

        This is a **status-preserving** UPDATE of ``terminal_class`` alone. It
        never touches ``status`` — a timeout stays ``FAILED`` — honouring this
        estate's honesty law: a recorder records what it observed, it does not
        mint a state it did not effect. ``apply_transition`` remains the sole
        ``builds.status`` writer.

        The ``error`` class is deliberately NOT expected here: the runner never
        stamps it, so an ordinary failure never reaches this method and its row
        keeps a NULL ``terminal_class``, which reads as "not classified". An
        empty value is refused rather than written as a meaningless marker.

        Args:
            build_id: The build being classified.
            terminal_class: The closed-vocabulary class (see
                ``build_monitor.TERMINAL_CLASSES``).

        Raises:
            ValueError: If ``build_id`` or ``terminal_class`` is empty.
            sqlite3.Error: For any database error. The transaction is rolled
                back so the row is not left partially updated.
        """
        if not build_id:
            raise ValueError("record_terminal_class: build_id must be non-empty")
        if not terminal_class:
            raise ValueError("record_terminal_class: terminal_class must be non-empty")

        try:
            self._cx.execute("BEGIN IMMEDIATE;")
            self._cx.execute(
                """
                UPDATE builds
                   SET terminal_class = ?
                 WHERE build_id = ?
                   AND terminal_class IS NULL
                """,
                (terminal_class, build_id),
            )
            self._cx.execute("COMMIT;")
        except sqlite3.Error:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover - rollback failure is rare
                pass
            raise

    # ------------------------------------------------------------------
    # Read API — read_terminal_class (timeout truth, schema_v9)
    # ------------------------------------------------------------------

    def read_terminal_class(self, build_id: str) -> str | None:
        """Return the build's recorded terminal class, or ``None``.

        Read side of the terminal-class store (``schema_v9.sql``). ``None``
        means NOT CLASSIFIED — which covers a healthy build, an ordinary
        failure (the runner never writes the ``error`` class), and every
        historical row that pre-dates the column. It never means "this was not
        a timeout" with any authority beyond "nothing said it was".

        Args:
            build_id: The build whose class is being read.

        Returns:
            The recorded class as a ``str``, or ``None`` if unset or the build
            does not exist.

        Raises:
            ValueError: If ``build_id`` is empty.
        """
        if not build_id:
            raise ValueError("read_terminal_class: build_id must be non-empty")
        with self._reader() as cx:
            row = cx.execute(
                "SELECT terminal_class FROM builds WHERE build_id = ?",
                (build_id,),
            ).fetchone()
        if row is None:
            return None
        value = row["terminal_class"] if isinstance(row, sqlite3.Row) else row[0]
        return str(value) if value is not None else None

    # ------------------------------------------------------------------
    # Write API — clear_budget_breach (FEAT-UBS-002 stage 3, GATE)
    # ------------------------------------------------------------------

    def clear_budget_breach(self, build_id: str, cleared_at: str) -> None:
        """Annotate ``build_id``'s budget breach as CLEARED (history-preserving).

        The stage-3 pre-dispatch gate calls this when a human ruling — the
        TASK-GATE-D659 approve path — authorises a re-queue of a feature whose
        prior build hit a budget cap. Approving the gated build IS the clearing
        act for the feature going forward: without it the feature's next
        re-queue would be gated again on a breach the operator already ruled on.

        Rather than DELETE the detected record, this **appends** a
        :data:`_BUDGET_BREACH_CLEARED_MARKER` ``+ cleared_at + ")"`` annotation
        to ``builds.budget_breach`` — the honest history stays (what the daemon
        detected AND that a human then cleared it). The column keeps its
        honesty-law meaning: it never claims a state the daemon did not effect —
        a human genuinely approved the re-run.

        **Status-preserving** (never touches ``builds.status``, like
        :meth:`record_budget_breach`) and **idempotent**: a breach already
        carrying the cleared marker, a build with no breach, or an absent build
        all match zero rows and are a quiet no-op — so a redelivered / re-armed
        approve never double-appends. After clearing,
        :meth:`latest_breach_for_feature` no longer surfaces this build (a
        cleared breach is history, not an active breach).

        Args:
            build_id: The breach-carrying build to annotate cleared.
            cleared_at: ISO-8601 timestamp of the clearing ruling (injected by
                the caller from its gate clock — clock hygiene, never
                ``datetime.now()`` here).

        Raises:
            ValueError: If ``build_id`` is empty.
            sqlite3.Error: For any database error. The transaction is rolled
                back so the row is not left partially updated.
        """
        if not build_id:
            raise ValueError("clear_budget_breach: build_id must be non-empty")

        annotation = f"{_BUDGET_BREACH_CLEARED_MARKER}{cleared_at})"
        already_cleared = f"%{_BUDGET_BREACH_CLEARED_MARKER}%"
        try:
            self._cx.execute("BEGIN IMMEDIATE;")
            self._cx.execute(
                """
                UPDATE builds
                   SET budget_breach = budget_breach || ?
                 WHERE build_id = ?
                   AND budget_breach IS NOT NULL
                   AND budget_breach NOT LIKE ?
                """,
                (annotation, build_id, already_cleared),
            )
            self._cx.execute("COMMIT;")
        except sqlite3.Error:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover - rollback failure is rare
                pass
            raise

    # ------------------------------------------------------------------
    # Write API — mark_paused
    # ------------------------------------------------------------------

    def mark_paused(self, build_id: str, request_id: str) -> None:
        """Transition ``build_id`` to ``PAUSED`` and record the request id atomically.

        AC-004: writes ``pending_approval_request_id`` *atomically* with
        the state transition (single ``UPDATE`` statement). This is the
        producer side of the ``PENDING_APPROVAL_REQUEST_ID`` integration
        contract consumed by TASK-PSM-007 (PAUSED-recovery
        idempotency).

        The transition is composed via
        :func:`forge.lifecycle.state_machine.transition` so the
        transition table validates ``RUNNING -> PAUSED`` (or whichever
        from-state currently holds) before any SQL runs.

        Args:
            build_id: Build to pause.
            request_id: The approval-request id to record on the row.

        Raises:
            ValueError: If either argument is empty.
            RuntimeError: If the build does not exist.
            forge.lifecycle.state_machine.InvalidTransitionError: If the
                build's current state cannot transition to ``PAUSED``.
        """
        if not build_id:
            raise ValueError("mark_paused: build_id must be non-empty")
        if not request_id:
            raise ValueError("mark_paused: request_id must be non-empty")

        # Read the current state under the writer connection so the
        # subsequent apply_transition's optimistic check sees the same
        # value. We don't hold a transaction across the read — the
        # apply_transition's BEGIN IMMEDIATE + WHERE status=? clause is
        # the concurrency guard.
        row = self._cx.execute(
            "SELECT status FROM builds WHERE build_id = ?",
            (build_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"mark_paused: no build row for build_id={build_id!r}")
        current_state = BuildState(
            row["status"] if isinstance(row, sqlite3.Row) else row[0]
        )

        transition = compose_transition(
            Build(build_id=build_id, status=current_state),
            BuildState.PAUSED,
            pending_approval_request_id=request_id,
        )
        self.apply_transition(transition)

    # ------------------------------------------------------------------
    # Write API — refresh_pending_approval_request_id (TASK-GATE-D659)
    # ------------------------------------------------------------------

    def refresh_pending_approval_request_id(
        self, build_id: str, request_id: str
    ) -> None:
        """Update a PAUSED row's ``pending_approval_request_id`` in place.

        The defer round-trip re-publishes with ``attempt_count + 1`` — a
        fresh ``request_id`` — while the build **stays PAUSED**. There is
        no state transition, so :meth:`mark_paused` (RUNNING → PAUSED) is
        illegal here; this method issues a **status-preserving** UPDATE of
        ``pending_approval_request_id`` alone. It deliberately does *not*
        touch ``status``, keeping the single-transition-owner rule intact
        (``apply_transition`` remains the sole ``builds.status`` writer).

        The UPDATE is guarded by ``AND status = 'PAUSED'`` so a concurrent
        terminal transition landing between the caller's PAUSED precheck and
        this write cannot stamp a fresh request_id onto an already-terminal
        row (single-owner discipline). On a 0-row UPDATE the row is re-read:
        a genuinely missing build is a caller bug (``RuntimeError``); a row
        that a concurrent writer moved out of PAUSED is a soft no-op (log +
        return), matching the module's other concurrent-terminal handling.

        Args:
            build_id: The paused build whose pending request id is being
                refreshed.
            request_id: The new (next-attempt) approval-request id.

        Raises:
            ValueError: If either argument is empty.
            RuntimeError: If no row matches ``build_id`` at all — a refresh
                against a non-existent build is a caller bug, not a silent
                no-op. A row that exists but is non-PAUSED (terminal) is NOT
                an error: it is logged and skipped.
        """
        if not build_id:
            raise ValueError(
                "refresh_pending_approval_request_id: build_id must be non-empty"
            )
        if not request_id:
            raise ValueError(
                "refresh_pending_approval_request_id: request_id must be non-empty"
            )

        try:
            self._cx.execute("BEGIN IMMEDIATE;")
            cursor = self._cx.execute(
                """
                UPDATE builds
                   SET pending_approval_request_id = ?
                 WHERE build_id = ?
                   AND status = ?
                """,
                (request_id, build_id, BuildState.PAUSED.value),
            )
            if cursor.rowcount == 0:
                # No PAUSED row matched. Re-read (still inside the txn) to
                # tell a missing build from a concurrent-terminal race.
                row = self._cx.execute(
                    "SELECT status FROM builds WHERE build_id = ?",
                    (build_id,),
                ).fetchone()
                self._cx.execute("ROLLBACK;")
                if row is None:
                    raise RuntimeError(
                        "refresh_pending_approval_request_id: no build row for "
                        f"build_id={build_id!r}"
                    )
                current = row["status"] if isinstance(row, sqlite3.Row) else row[0]
                logger.warning(
                    "refresh_pending_approval_request_id: refresh skipped: "
                    "build_id=%s is %s, not PAUSED (a concurrent terminal "
                    "transition is authoritative)",
                    build_id,
                    current,
                )
                return
            self._cx.execute("COMMIT;")
        except sqlite3.Error:
            try:
                self._cx.execute("ROLLBACK;")
            except sqlite3.Error:  # pragma: no cover - rollback failure is rare
                pass
            raise

    # ------------------------------------------------------------------
    # Read API — read_status
    # ------------------------------------------------------------------

    def read_status(
        self,
        feature_id: str | None = None,
    ) -> list[BuildStatusView]:
        """Return active builds plus the last 5 terminal builds.

        AC-006 / ``API-cli.md §4.2``: the status report combines all
        active builds with the most recent terminal builds, sorted
        newest-first by ``queued_at``.

        Args:
            feature_id: Optional filter — when supplied, only rows for
                that feature are returned.

        Returns:
            List of :class:`BuildStatusView` ordered by ``queued_at DESC``.
        """
        active_values = tuple(s.value for s in ACTIVE_STATES)
        terminal_values = tuple(
            s.value
            for s in (
                BuildState.COMPLETE,
                BuildState.FAILED,
                BuildState.CANCELLED,
                BuildState.SKIPPED,
            )
        )

        # Build placeholder strings that match each tuple length.
        active_placeholders = ",".join(["?"] * len(active_values))
        terminal_placeholders = ",".join(["?"] * len(terminal_values))

        feature_clause_active = " AND feature_id = ?" if feature_id else ""
        feature_clause_terminal = " AND feature_id = ?" if feature_id else ""

        active_sql = f"""
            SELECT build_id, feature_id, status, queued_at, started_at,
                   completed_at, pr_url, error, mode, terminal_class
              FROM builds
             WHERE status IN ({active_placeholders})
                   {feature_clause_active}
             ORDER BY queued_at DESC
        """
        terminal_sql = f"""
            SELECT build_id, feature_id, status, queued_at, started_at,
                   completed_at, pr_url, error, mode, terminal_class
              FROM builds
             WHERE status IN ({terminal_placeholders})
                   {feature_clause_terminal}
             ORDER BY queued_at DESC
             LIMIT ?
        """

        active_params: list[Any] = list(active_values)
        terminal_params: list[Any] = list(terminal_values)
        if feature_id:
            active_params.append(feature_id)
            terminal_params.append(feature_id)
        terminal_params.append(_RECENT_TERMINAL_LIMIT)

        with self._reader() as cx:
            active_rows = cx.execute(active_sql, active_params).fetchall()
            terminal_rows = cx.execute(terminal_sql, terminal_params).fetchall()

        combined = [_row_to_status_view(r) for r in active_rows] + [
            _row_to_status_view(r) for r in terminal_rows
        ]
        # Already ordered DESC within each bucket; re-sort the
        # concatenation so the final list is globally newest-first.
        combined.sort(key=lambda v: v.queued_at, reverse=True)
        return combined

    # ------------------------------------------------------------------
    # Read API — read_history
    # ------------------------------------------------------------------

    def read_history(
        self,
        limit: int = 50,
        feature_id: str | None = None,
    ) -> list[BuildRow]:
        """Return the most recent builds.

        AC-007: ``limit`` is clamped to :data:`MAX_HISTORY_LIMIT` (1000)
        to prevent unbounded queries. A non-positive ``limit`` returns
        an empty list.

        Args:
            limit: Maximum rows to return. Clamped to
                ``[0, MAX_HISTORY_LIMIT]``.
            feature_id: Optional feature filter.

        Returns:
            List of :class:`BuildRow` ordered by ``queued_at DESC``.
        """
        if not isinstance(limit, int):
            raise TypeError(
                f"read_history: limit must be int; got {type(limit).__name__}"
            )
        clamped = max(0, min(limit, MAX_HISTORY_LIMIT))
        if clamped == 0:
            return []

        feature_clause = " WHERE feature_id = ?" if feature_id else ""
        sql = f"""
            SELECT *
              FROM builds
              {feature_clause}
             ORDER BY queued_at DESC
             LIMIT ?
        """
        params: list[Any] = []
        if feature_id:
            params.append(feature_id)
        params.append(clamped)

        with self._reader() as cx:
            rows = cx.execute(sql, params).fetchall()
        return [_row_to_build_row(r) for r in rows]

    # ------------------------------------------------------------------
    # Read API — get_build_row (TASK-JNB-102)
    # ------------------------------------------------------------------

    def get_build_row(self, build_id: str) -> BuildRow | None:
        """Return the full builds row for ``build_id``, or ``None``.

        Read-only accessor added for the TASK-JNB-102 CLI
        build-cancelled notifier, which needs ``feature_id`` (subject
        token) and ``correlation_id`` (payload field) that
        :class:`~forge.pipeline.cli_steering.BuildSnapshot` does not
        carry. General-purpose: any caller holding only a ``build_id``
        may hydrate the row through this method.

        Raises:
            ValueError: If ``build_id`` is empty.
        """
        if not build_id:
            raise ValueError("get_build_row: build_id must be non-empty")
        with self._reader() as cx:
            row = cx.execute(
                "SELECT * FROM builds WHERE build_id = ?",
                (build_id,),
            ).fetchone()
        if row is None:
            return None
        return _row_to_build_row(row)

    # ------------------------------------------------------------------
    # Read API — read_last_coach_score
    # ------------------------------------------------------------------

    def read_last_coach_score(self, build_id: str) -> float | None:
        """Return the build's most recent Coach score, or ``None``.

        Read side of the coach-score store (``schema_v6.sql``). Returns
        the ``builds.last_coach_score`` value written by
        :meth:`record_last_coach_score`, or ``None`` when the build has no
        recorded score (a historical row that pre-dates the column, or a
        run that never emitted a gated ``coach_score``).

        The bound method matches the Supervisor's
        ``budget_coach_score_reader`` DI shape exactly — a sync
        ``Callable[[str], float | None]`` — so it can be wired directly as
        that reader when the Mode-C path is activated (activation is a
        plan-of-record decision, out of scope here; today the store is
        populated but no production caller reads it).

        Args:
            build_id: The build whose latest Coach score is being read.

        Returns:
            The recorded score as a ``float``, or ``None`` if unset or the
            build does not exist.

        Raises:
            ValueError: If ``build_id`` is empty.
        """
        if not build_id:
            raise ValueError("read_last_coach_score: build_id must be non-empty")
        with self._reader() as cx:
            row = cx.execute(
                "SELECT last_coach_score FROM builds WHERE build_id = ?",
                (build_id,),
            ).fetchone()
        if row is None:
            return None
        value = row["last_coach_score"] if isinstance(row, sqlite3.Row) else row[0]
        return float(value) if value is not None else None

    # ------------------------------------------------------------------
    # Read API — read_budget_breach (FEAT-UBS-002 stage 2, DETECT)
    # ------------------------------------------------------------------

    def read_budget_breach(self, build_id: str) -> str | None:
        """Return the build's recorded budget-breach detail, or ``None``.

        Read side of the budget-breach store (``schema_v7.sql``). Returns the
        ``builds.budget_breach`` string written by :meth:`record_budget_breach`
        (the first breach detected for the build — first-write-wins), or
        ``None`` when the build recorded no breach (a clean run, or a
        historical row that pre-dates the column).

        Args:
            build_id: The build whose breach record is being read.

        Returns:
            The recorded breach detail as a ``str``, or ``None`` if unset or
            the build does not exist.

        Raises:
            ValueError: If ``build_id`` is empty.
        """
        if not build_id:
            raise ValueError("read_budget_breach: build_id must be non-empty")
        with self._reader() as cx:
            row = cx.execute(
                "SELECT budget_breach FROM builds WHERE build_id = ?",
                (build_id,),
            ).fetchone()
        if row is None:
            return None
        value = row["budget_breach"] if isinstance(row, sqlite3.Row) else row[0]
        return str(value) if value is not None else None

    # ------------------------------------------------------------------
    # Read API — latest_breach_for_feature (stage-3 pre-dispatch gate)
    # ------------------------------------------------------------------

    def latest_breach_for_feature(self, feature_id: str) -> tuple[str, str] | None:
        """Return the most recent build with an ACTIVE (un-cleared) breach.

        The stage-3 pre-dispatch gate consults this to decide whether the
        feature's last attempt already hit a budget cap (so a re-queue should
        pause for approval rather than silently spending the budget again).
        Scans the feature's ``builds`` rows, newest first by ``queued_at``, and
        returns the ``(build_id, budget_breach)`` of the first row carrying a
        non-NULL breach record, or ``None`` when no build of the feature ever
        recorded one.

        A breach a human has **cleared** (annotated by
        :meth:`clear_budget_breach` with :data:`_BUDGET_BREACH_CLEARED_MARKER`)
        is skipped — it is retained history, not an active breach — so once the
        gate approves a re-run the feature's next re-queue is not re-gated on
        the same, already-ruled-on breach.

        Args:
            feature_id: The feature whose builds are scanned.

        Returns:
            ``(build_id, detail)`` for the most recent build carrying an active
            (un-cleared) breach, or ``None`` if the feature has no such breach.

        Raises:
            ValueError: If ``feature_id`` is empty.
        """
        if not feature_id:
            raise ValueError("latest_breach_for_feature: feature_id must be non-empty")
        with self._reader() as cx:
            row = cx.execute(
                """
                SELECT build_id, budget_breach
                  FROM builds
                 WHERE feature_id = ?
                   AND budget_breach IS NOT NULL
                   AND budget_breach NOT LIKE ?
                 ORDER BY queued_at DESC, build_id DESC
                 LIMIT 1
                """,
                (feature_id, f"%{_BUDGET_BREACH_CLEARED_MARKER}%"),
            ).fetchone()
        if row is None:
            return None
        if isinstance(row, sqlite3.Row):
            return (str(row["build_id"]), str(row["budget_breach"]))
        return (str(row[0]), str(row[1]))

    # ------------------------------------------------------------------
    # Read API — read_stages
    # ------------------------------------------------------------------

    def read_stages(self, build_id: str) -> list[StageLogEntry]:
        """Return all stage_log entries for ``build_id`` in chronological order."""
        if not build_id:
            raise ValueError("read_stages: build_id must be non-empty")
        with self._reader() as cx:
            rows = cx.execute(
                """
                SELECT build_id, stage_label, target_kind, target_identifier,
                       status, gate_mode, coach_score, threshold_applied,
                       started_at, completed_at, duration_secs, details_json
                  FROM stage_log
                 WHERE build_id = ?
                 ORDER BY started_at ASC, id ASC
                """,
                (build_id,),
            ).fetchall()
        return [_row_to_stage_entry(r) for r in rows]

    # ------------------------------------------------------------------
    # Read API — read_non_terminal_builds (TASK-PSM-007)
    # ------------------------------------------------------------------

    def read_non_terminal_builds(self) -> list[BuildRow]:
        """Return every build whose status is **not** terminal.

        Used by the boot-time crash-recovery reconciliation pass
        (TASK-PSM-007 / :func:`forge.lifecycle.recovery.reconcile_on_boot`).
        Terminal states (``COMPLETE``, ``FAILED``, ``CANCELLED``,
        ``SKIPPED``) are filtered out at the SQL layer so the recovery
        pass never iterates them. ``INTERRUPTED`` is non-terminal and is
        included — the recovery handler treats it as a no-op (the build
        is already awaiting re-pickup).

        Rows are ordered by ``queued_at ASC`` so a deterministic
        recovery order is preserved across runs (the oldest in-flight
        build is reconciled first), which keeps the recovery report's
        ``failures`` list stable across re-runs.

        Returns:
            List of :class:`BuildRow` for every non-terminal build.
        """
        terminal_values = tuple(
            s.value
            for s in (
                BuildState.COMPLETE,
                BuildState.FAILED,
                BuildState.CANCELLED,
                BuildState.SKIPPED,
            )
        )
        placeholders = ",".join(["?"] * len(terminal_values))
        sql = f"""
            SELECT *
              FROM builds
             WHERE status NOT IN ({placeholders})
             ORDER BY queued_at ASC
        """
        with self._reader() as cx:
            rows = cx.execute(sql, terminal_values).fetchall()
        return [_row_to_build_row(r) for r in rows]

    # ------------------------------------------------------------------
    # Read API — exists_active_build
    # ------------------------------------------------------------------

    def exists_active_build(self, feature_id: str) -> bool:
        """Return True iff any build for ``feature_id`` is in an active state.

        AC-008 / Group C "active in-flight duplicate" check.
        """
        if not feature_id:
            raise ValueError("exists_active_build: feature_id must be non-empty")

        active_values = tuple(s.value for s in ACTIVE_STATES)
        placeholders = ",".join(["?"] * len(active_values))
        sql = f"""
            SELECT 1
              FROM builds
             WHERE feature_id = ?
               AND status IN ({placeholders})
             LIMIT 1
        """
        params: list[Any] = [feature_id, *active_values]
        with self._reader() as cx:
            row = cx.execute(sql, params).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Read API — find_active_or_recent
    # ------------------------------------------------------------------

    def find_active_or_recent(self, feature_id: str) -> Build | None:
        """Return the most relevant build for ``feature_id``.

        Group C "cancel of unknown" check: returns the active build for
        the feature if one exists, otherwise the most recently queued
        build regardless of status. Returns ``None`` when the feature
        has never produced a build.
        """
        if not feature_id:
            raise ValueError("find_active_or_recent: feature_id must be non-empty")

        active_values = tuple(s.value for s in ACTIVE_STATES)
        active_placeholders = ",".join(["?"] * len(active_values))
        with self._reader() as cx:
            row = cx.execute(
                f"""
                SELECT build_id, status
                  FROM builds
                 WHERE feature_id = ?
                   AND status IN ({active_placeholders})
                 ORDER BY queued_at DESC
                 LIMIT 1
                """,
                (feature_id, *active_values),
            ).fetchone()
            if row is None:
                row = cx.execute(
                    """
                    SELECT build_id, status
                      FROM builds
                     WHERE feature_id = ?
                     ORDER BY queued_at DESC
                     LIMIT 1
                    """,
                    (feature_id,),
                ).fetchone()
        if row is None:
            return None
        return Build(
            build_id=row["build_id"],
            status=BuildState(row["status"]),
        )


# ---------------------------------------------------------------------------
# Protocol implementations — Sqlite* facades
# ---------------------------------------------------------------------------


class SqliteBuildSnapshotReader:
    """SQLite-backed :class:`forge.pipeline.cli_steering.BuildSnapshotReader`.

    Maps a builds row's ``status`` onto the four-way
    :class:`~forge.pipeline.cli_steering.BuildLifecycle` taxonomy. The
    SQLite layer cannot directly observe the DeepAgents async-task
    channel, so :attr:`BuildLifecycle.AUTOBUILD_RUNNING` is *not*
    produced by this reader on its own. Production wiring composes
    this reader with an in-memory ``async_tasks`` reader that overrides
    the lifecycle when an autobuild is in flight; the SqliteBuildSnapshotReader
    is the FEAT-FORGE-001 contribution to that consolidation.
    """

    def __init__(self, persistence: SqliteLifecyclePersistence) -> None:
        self._persistence = persistence

    def get_snapshot(self, build_id: str) -> BuildSnapshot:
        """Read the build's coarse lifecycle classification from SQLite."""
        if not build_id:
            raise ValueError(
                "SqliteBuildSnapshotReader.get_snapshot: build_id must be non-empty"
            )
        with self._persistence._reader() as cx:
            row = cx.execute(
                "SELECT status, feature_id FROM builds WHERE build_id = ?",
                (build_id,),
            ).fetchone()
            if row is None:
                # Treat unknown builds as terminal-no-op so the cancel
                # handler short-circuits cleanly rather than dispatching
                # a synthetic reject against a phantom row.
                return BuildSnapshot(
                    build_id=build_id,
                    lifecycle=BuildLifecycle.TERMINAL,
                )
            status = BuildState(row["status"])
            feature_id = row["feature_id"]

            paused_stage: StageClass | None = None
            if status is BuildState.PAUSED:
                # Look up the most recent gated stage_log row to find
                # which stage triggered the pause. The taxonomy enum
                # values are dash-separated strings, so we attempt a
                # round-trip; any unknown label leaves paused_stage None.
                gated_row = cx.execute(
                    """
                    SELECT stage_label
                      FROM stage_log
                     WHERE build_id = ?
                       AND gate_mode IS NOT NULL
                       AND status = 'GATED'
                     ORDER BY started_at DESC, id DESC
                     LIMIT 1
                    """,
                    (build_id,),
                ).fetchone()
                if gated_row is not None:
                    try:
                        paused_stage = StageClass(gated_row["stage_label"])
                    except ValueError:
                        paused_stage = None

        if status in (
            BuildState.COMPLETE,
            BuildState.FAILED,
            BuildState.CANCELLED,
            BuildState.SKIPPED,
        ):
            lifecycle = BuildLifecycle.TERMINAL
            return BuildSnapshot(build_id=build_id, lifecycle=lifecycle)

        if status is BuildState.PAUSED:
            return BuildSnapshot(
                build_id=build_id,
                lifecycle=BuildLifecycle.PAUSED_AT_GATE,
                paused_stage=paused_stage,
                paused_feature_id=feature_id,
            )

        # QUEUED / PREPARING / RUNNING / FINALISING / INTERRUPTED.
        return BuildSnapshot(
            build_id=build_id,
            lifecycle=BuildLifecycle.OTHER_RUNNING,
        )


class SqliteBuildModeReader:
    """SQLite-backed :class:`forge.pipeline.supervisor.BuildModeReader`.

    The conductor's revival, Stage 1b (design pass §a.1). The mode data
    already round-trips end to end — ``forge queue --mode {a|b|c}`` writes
    it, ``schema_v2.sql`` backfills historical rows to ``"mode-a"``, and
    :class:`BuildRow` hydrates it — so the only missing inch was a reader
    the conductor could hold. This is that inch, and nothing more.

    Two deliberate contract points:

    * **A missing row reads MODE_A**, not an exception. An unknown
      ``build_id`` is not evidence that a build wants the fix journey, and
      the safe answer to "which brain drives this?" is always the routine
      path.
    * **A broken pool raises**, and is *meant* to. The supervisor's
      degrade rail (:meth:`Supervisor._read_build_mode`) catches anything
      this reader throws and falls back to MODE_A with a loud log, so a
      half-wired or unhealthy conductor degrades to today's behaviour
      rather than crashing a build. Swallowing the error here would only
      hide the SQLite fault from that log.

    Args:
        persistence: The daemon's lifecycle persistence facade (the
            shared "sqlite_pool"). No second connection is opened — the
            reader goes through the facade's read-only session like every
            other adapter in this module.
    """

    __slots__ = ("_persistence",)

    def __init__(self, persistence: SqliteLifecyclePersistence) -> None:
        self._persistence = persistence

    def get_build_mode(self, build_id: str) -> BuildMode:
        """Return the :class:`BuildMode` recorded for ``build_id``.

        Args:
            build_id: Build whose mode to read. Non-empty.

        Returns:
            The row's :attr:`BuildRow.mode`, or :attr:`BuildMode.MODE_A`
            when no row exists for ``build_id``.

        Raises:
            ValueError: If ``build_id`` is empty — a caller bug, surfaced
                loudly rather than answered with a default.
        """
        if not build_id:
            raise ValueError(
                "SqliteBuildModeReader.get_build_mode: build_id must be non-empty"
            )
        row = self._persistence.get_build_row(build_id)
        if row is None:
            logger.debug(
                "SqliteBuildModeReader: no builds row for build_id=%s; "
                "answering MODE_A (the routine path)",
                build_id,
            )
            return BuildMode.MODE_A
        return row.mode


class SqliteBuildCanceller:
    """SQLite-backed :class:`~forge.pipeline.cli_steering.BuildCanceller`.

    Composes a terminal ``CANCELLED`` :class:`Transition` and routes it
    through :meth:`SqliteLifecyclePersistence.apply_transition`. The
    rationale is recorded onto ``builds.error`` so the audit trail
    captures *why* the cancel happened.
    """

    def __init__(self, persistence: SqliteLifecyclePersistence) -> None:
        self._persistence = persistence

    def mark_cancelled(self, build_id: str, rationale: str) -> Any:
        """Transition the build to terminal ``CANCELLED`` with ``rationale``."""
        if not build_id:
            raise ValueError(
                "SqliteBuildCanceller.mark_cancelled: build_id must be non-empty"
            )
        # Read the current state under the writer connection.
        row = self._persistence._cx.execute(
            "SELECT status FROM builds WHERE build_id = ?",
            (build_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError(
                f"SqliteBuildCanceller.mark_cancelled: no build row for "
                f"build_id={build_id!r}"
            )
        current_state = BuildState(
            row["status"] if isinstance(row, sqlite3.Row) else row[0]
        )
        if current_state in (
            BuildState.COMPLETE,
            BuildState.FAILED,
            BuildState.CANCELLED,
            BuildState.SKIPPED,
        ):
            # Already terminal — no-op (Group D "cancel on terminal").
            logger.info(
                "SqliteBuildCanceller.mark_cancelled: build_id=%s already "
                "terminal (%s); no-op",
                build_id,
                current_state.value,
            )
            return None

        transition = compose_transition(
            Build(build_id=build_id, status=current_state),
            BuildState.CANCELLED,
            error=rationale,
        )
        self._persistence.apply_transition(transition)
        return None


class SqliteBuildResumer:
    """SQLite-backed :class:`~forge.pipeline.cli_steering.BuildResumer`.

    Re-enters ``RUNNING`` from ``PAUSED`` after a permitted skip. If the
    build is not currently ``PAUSED`` we log a warning and return — the
    caller (the CLI steering handler) is the one that already validated
    the lifecycle, so a non-PAUSED resume is a defensive log point.
    """

    def __init__(self, persistence: SqliteLifecyclePersistence) -> None:
        self._persistence = persistence

    def resume_after_skip(
        self,
        build_id: str,
        skipped_stage: StageClass,
    ) -> Any:
        """Transition the build from ``PAUSED`` back to ``RUNNING``."""
        if not build_id:
            raise ValueError(
                "SqliteBuildResumer.resume_after_skip: build_id must be non-empty"
            )
        row = self._persistence._cx.execute(
            "SELECT status FROM builds WHERE build_id = ?",
            (build_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError(
                f"SqliteBuildResumer.resume_after_skip: no build row for "
                f"build_id={build_id!r}"
            )
        current_state = BuildState(
            row["status"] if isinstance(row, sqlite3.Row) else row[0]
        )
        if current_state is not BuildState.PAUSED:
            logger.warning(
                "SqliteBuildResumer.resume_after_skip: build_id=%s is in "
                "state %s, not PAUSED; refusing to resume after skip on %s",
                build_id,
                current_state.value,
                skipped_stage.value,
            )
            return None

        transition = compose_transition(
            Build(build_id=build_id, status=current_state),
            BuildState.RUNNING,
        )
        self._persistence.apply_transition(transition)
        return None


class SqliteStageLogReader:
    """Reader-only facade over ``stage_log`` rows.

    Wraps :meth:`SqliteLifecyclePersistence.read_stages` so the CLI
    surface (``forge status --full``) and the per-feature sequencer can
    consume a narrow read interface.
    """

    def __init__(self, persistence: SqliteLifecyclePersistence) -> None:
        self._persistence = persistence

    def read_stages(self, build_id: str) -> list[StageLogEntry]:
        """Return all stage_log entries for ``build_id`` in chronological order."""
        return self._persistence.read_stages(build_id)


class SqliteStageSkipRecorder:
    """SQLite-backed :class:`~forge.pipeline.cli_steering.StageSkipRecorder`.

    Two methods because the two skip outcomes write distinct
    ``stage_log`` rows: one carrying ``status='SKIPPED'`` (permitted
    skip) and one carrying ``status='GATED'`` with the constitutional
    refusal rationale embedded in ``details_json`` (refused skip; the
    build remains paused).
    """

    def __init__(self, persistence: SqliteLifecyclePersistence) -> None:
        self._persistence = persistence

    def _now(self) -> datetime:
        return datetime.now(UTC)

    def record_skipped(
        self,
        build_id: str,
        stage: StageClass,
        rationale: str,
    ) -> Any:
        """Append a SKIPPED stage_log row for ``stage``."""
        now = self._now()
        entry = StageLogEntry(
            build_id=build_id,
            stage_label=stage.value,
            target_kind="local_tool",
            target_identifier="cli-skip",
            status="SKIPPED",
            gate_mode=None,
            started_at=now,
            completed_at=now,
            duration_secs=0.0,
            details={"rationale": rationale, "source": "cli_steering"},
        )
        self._persistence.record_stage(entry)
        return None

    def record_skip_refused(
        self,
        build_id: str,
        stage: StageClass,
        rationale: str,
    ) -> Any:
        """Record a constitutional skip-refusal; the build remains paused."""
        now = self._now()
        entry = StageLogEntry(
            build_id=build_id,
            stage_label=stage.value,
            target_kind="local_tool",
            target_identifier="cli-skip",
            status="GATED",
            gate_mode="HARD_STOP",
            started_at=now,
            completed_at=now,
            duration_secs=0.0,
            details={
                "rationale": rationale,
                "source": "cli_steering",
                "refused": True,
            },
        )
        self._persistence.record_stage(entry)
        return None


class SqlitePauseRejectResolver:
    """SQLite-backed :class:`~forge.pipeline.cli_steering.PauseRejectResolver`.

    Synthesises an :class:`ApprovalResponsePayload` with
    ``decision='reject'`` for the cancel-on-paused pathway
    (FEAT-FORGE-004 ASSUM-005) and forwards it to an injected
    "synthetic response injector" callable. The synthetic injector is
    typed as a plain callable to keep the persistence module decoupled
    from :mod:`forge.adapters.nats`.

    Args:
        persistence: The lifecycle persistence facade. Used to read the
            currently-pending ``pending_approval_request_id`` so the
            synthetic reject carries the original request id.
        synthetic_injector: Callable invoked with the synthetic
            ``ApprovalResponsePayload`` (or a raw dict — production
            wires the
            :class:`forge.adapters.nats.synthetic_response_injector.SyntheticResponseInjector`).
    """

    def __init__(
        self,
        persistence: SqliteLifecyclePersistence,
        synthetic_injector: Callable[[Any], Any],
    ) -> None:
        self._persistence = persistence
        self._injector = synthetic_injector

    def resolve_as_reject(
        self,
        build_id: str,
        stage: StageClass,
        feature_id: str | None,
        rationale: str,
    ) -> Any:
        """Build and inject a synthetic ``ApprovalResponsePayload(reject)``."""
        if not build_id:
            raise ValueError(
                "SqlitePauseRejectResolver.resolve_as_reject: build_id "
                "must be non-empty"
            )
        # Read the pending_approval_request_id off the build row.
        row = self._persistence._cx.execute(
            "SELECT pending_approval_request_id FROM builds WHERE build_id = ?",
            (build_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError(
                f"SqlitePauseRejectResolver.resolve_as_reject: no build row "
                f"for build_id={build_id!r}"
            )
        request_id = (
            row["pending_approval_request_id"]
            if isinstance(row, sqlite3.Row)
            else row[0]
        )
        if not request_id:
            raise RuntimeError(
                f"SqlitePauseRejectResolver.resolve_as_reject: build "
                f"{build_id!r} has no pending_approval_request_id; cannot "
                "synthesise a reject for a build that is not awaiting an "
                "approval response"
            )

        # Construct the payload as a plain dict so we don't pin the
        # persistence layer to nats_core; the injector is responsible
        # for validating into ``ApprovalResponsePayload`` if it wishes.
        synthetic = {
            "request_id": request_id,
            "decision": "reject",
            "decided_by": "cli-cancel",
            "notes": rationale,
            "_metadata": {
                "build_id": build_id,
                "stage": stage.value,
                "feature_id": feature_id,
                "source": "cli_steering.cancel",
            },
        }
        return self._injector(synthetic)


# ---------------------------------------------------------------------------
# AsyncTaskCanceller / AsyncTaskUpdater — pass-through wrappers
# ---------------------------------------------------------------------------


class AsyncTaskCanceller:
    """Pass-through implementation of
    :class:`~forge.pipeline.cli_steering.AsyncTaskCanceller`.

    The DeepAgents ``cancel_async_task`` middleware tool lives in the
    LangGraph runtime; this class is a thin wrapper that forwards the
    ``task_id`` to an injected callable. No SQLite involvement — the
    class only lives in this module for cohesion with the other
    Protocol implementations the cli_steering handler is wired against.
    """

    def __init__(self, cancel_callable: Callable[[str], Any]) -> None:
        self._cancel = cancel_callable

    def cancel_async_task(self, task_id: str) -> Any:
        if not task_id:
            raise ValueError(
                "AsyncTaskCanceller.cancel_async_task: task_id must be non-empty"
            )
        return self._cancel(task_id)


class AsyncTaskUpdater:
    """Pass-through implementation of
    :class:`~forge.pipeline.cli_steering.AsyncTaskUpdater`.

    Forwards directive appends to an injected callable that wraps the
    DeepAgents ``update_async_task`` middleware tool. No SQLite
    involvement.
    """

    def __init__(
        self,
        update_callable: Callable[..., Any],
    ) -> None:
        self._update = update_callable

    def update_async_task(
        self,
        task_id: str,
        *,
        append_pending_directive: str,
    ) -> Any:
        if not task_id:
            raise ValueError(
                "AsyncTaskUpdater.update_async_task: task_id must be non-empty"
            )
        if not append_pending_directive:
            raise ValueError(
                "AsyncTaskUpdater.update_async_task: append_pending_directive "
                "must be non-empty"
            )
        return self._update(
            task_id,
            append_pending_directive=append_pending_directive,
        )
