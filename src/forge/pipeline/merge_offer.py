"""The merge offer — the card that makes the merge word a mechanism.

Make-merge-work build spec (2026-08-24): when a routine build's terminal
publish succeeds, this module offers the owner a [Merge & deploy] card. A
build with a failed task finishes complete only when GuardKit named the
approved tasks' commit (step 1, 24 October 2026); the card then offers that
approved branch, and no Forge check refuses it for the failed task.

Since 2026-09-09 it offers the fix journey's card too. The merge-ready
checkpoint used to build its own card through the ordinary approval gate,
which mints a different request id and writes no offer row, so the merge
press — which matches on both — ignored it: the owner said approve and
nothing merged. :meth:`MergeOfferService.offer` is now the one publisher
behind both cards, and each caller supplies only its own words.

The offer is a DUAL envelope, published in order:

1. The AGENTS :class:`~nats_core.events.ApprovalRequestPayload` on
   ``agents.approval.forge.merge-{feature_id}`` — the same approval-response
   plumbing the build gate's tap uses, so the press comes back on the
   ``.response`` mirror subject that :mod:`forge.pipeline.merge_executor`
   consumes.
2. The pipeline ``build-paused`` envelope — the card jarvis renders. Its
   ``build_id`` is deliberately ``merge-{feature_id}`` (NOT the real
   build_id): that is the join key jarvis uses, and the synthetic id keeps
   jarvis's terminal registry from refusing the tap on an already-terminal
   build.

Ordering laws (all load-bearing):

* **Durable latch FIRST.** The offer's stage row (target_identifier
  ``merge_deploy_offer``) is written via the same ``record_stage`` path the
  gate uses BEFORE any wire write — so a crash between latch and publish
  leaves an honest "offered" record and the offer is never doubled.
* **ONE publish attempt ever.** A raise mid-publish is an honest terminal
  log ("the card may be on the wire") — never retried; retrying could put
  two cards on the wire against one latch.
* **Fire-and-forget.** The wireup invokes :meth:`MergeOfferService.maybe_offer`
  via ``asyncio.create_task`` after the terminal publish + build-state
  write-back succeed; nothing here may delay ``_on_terminal``'s ack.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

from nats_core.envelope import EventType, MessageEnvelope
from nats_core.events import (
    ApprovalRequestPayload,
    BuildCompletePayload,
    BuildPausedPayload,
)

from forge.lifecycle.persistence import StageLogEntry
from forge.project_git import run_git_async
from forge.receipts import receipts_root_for

logger = logging.getLogger(__name__)

__all__ = [
    "TargetRead",
    "AFTER_DEPLOY_CHECK_STAGE",
    "AfterDeployCheckSkip",
    "CHECK_COULD_NOT_RUN",
    "CHECK_RAN",
    "CHECK_RAN_AND_PASSED",
    "CODE_CHECKS_FOR_ANOTHER_FEATURE",
    "CODE_CHECKS_UNAVAILABLE",
    "EVIDENCE_UNAVAILABLE",
    "FINISHED_FEATURE_BUDGET",
    "FINISHED_FEATURE_DETAILS_KEY",
    "FINISHED_FEATURE_READ_SECONDS",
    "MERGE_AGENT_ID",
    "MERGE_BASE_REF",
    "MERGE_OFFER_DETAILS_KEY",
    "MERGE_OFFER_STAGE_LABEL",
    "MERGE_OFFER_TARGET_IDENTIFIER",
    "MergeOfferService",
    "NO_AFTER_DEPLOY_CHECK_SENTENCE",
    "NO_CHECK_DECLARED",
    "NO_EXAMPLE_NAMED",
    "NO_NOT_CHECKED_LIST",
    "SKIP_NO_ENDPOINT_NAMED",
    "SKIP_NO_PASS_BARS",
    "SKIP_NO_REGISTRY",
    "SKIP_NO_TEMPLATE",
    "SKIP_REGISTRATION_FAILED",
    "SKIP_PLACEHOLDER_IN_ADDRESS",
    "SKIP_UNSUPPORTED_ADDRESS",
    "SKIP_UNSUPPORTED_METHOD",
    "WhatWasChecked",
    "after_deploy_check_skip_for",
    "approval_subject_for",
    "branch_to_merge",
    "card_line_about_the_after_deploy_check",
    "card_line_about_the_preview",
    "card_line_about_the_supplied_plan",
    "default_merge_branch",
    "git_rev_parse_main",
    "merge_request_id",
    "placeholders_in",
    "read_what_was_checked",
    "read_after_deploy_check_skip",
    "request_behind_the_build",
    "run_the_scope_pass",
    "what_was_checked",
]

#: ``stage_log.target_identifier`` of the durable offer latch.
MERGE_OFFER_TARGET_IDENTIFIER: str = "merge_deploy_offer"

#: The card's stage label — plain words, per the estate's no-jargon law.
MERGE_OFFER_STAGE_LABEL: str = "the merge word"

#: ``stage_log.details_json`` key holding the offer snapshot.
MERGE_OFFER_DETAILS_KEY: str = "merge_offer"

#: ``agent_id`` stamped on the approval request payload.
MERGE_AGENT_ID: str = "merge-deploy-executor"

#: ``source_id`` on every envelope this module emits (the forge identity).
SOURCE_ID: str = "forge"

#: What a build's branch is held against when the scope pass asks what it
#: changed AND the record names no commit the build started from. The same
#: branch the merge word merges into, and the same one
#: :func:`git_rev_parse_main` pins the offer to. Normally the scope pass uses
#: the recorded start commit instead (see :func:`run_the_scope_pass`).
MERGE_BASE_REF: str = "main"

#: How the scope pass says where it found the person's own sentence, in
#: ordinary words, on the receipt.
REQUEST_FROM_THE_RUN: str = "planning_runs.request_text via builds.correlation_id"
REQUEST_FROM_THE_PARENT: str = (
    "planning_runs.request_text via the parent build's correlation_id"
)


def merge_request_id(build_id: str) -> str:
    """The offer's ``request_id`` — ``merge-{build_id}`` (spec-pinned)."""
    return f"merge-{build_id}"


def default_merge_branch(feature_id: str) -> str:
    """``autobuild/<feature id>`` — the branch every feature build is made on."""
    return f"autobuild/{feature_id}"


def branch_to_merge(feature_id: str, merge_branch: Any) -> str:
    """The branch the merge word merges for this build.

    Rewrite-on-refusal spec Part M, rule 54: the build row's ``merge_branch``
    when the conductor recorded one (a repair's commits land on the fix
    journey's own branch, ``fix/<task id>-<build8>``), else the feature's own
    ``autobuild/<feature id>`` — so every feature build, whose column is
    empty, behaves byte for byte as it always has. Every reader of the branch
    (the offer, the candidate check, the landed-merge detection, the merge
    command) goes through this one function so they can never disagree.
    """
    recorded = str(merge_branch or "").strip()
    return recorded or default_merge_branch(feature_id)


def approval_subject_for(feature_id: str) -> str:
    """The AGENTS subject the card's press answers on (spec-pinned)."""
    return f"agents.approval.forge.merge-{feature_id}"


async def git_rev_parse_main(
    repo_root: Path, branch: str | None = None
) -> str | None:
    """Read the BUILD'S RECORDED target branch in ``repo_root`` for the card.

    ``branch`` is the branch of the remote the work was recorded against when
    it started. A project whose branch is ``trunk``, or a release line, or
    anything at all, is read by its own name.

    THE NAME "main" IS NO LONGER WRITTEN INTO THIS (23 September 2026, carried
    from stage 4a's list). This function read the branch literally called
    ``main`` and answered ``None`` when there was none, and the caller makes no
    card at all on a ``None`` — so a project whose recorded branch is anything
    else got no merge card, ever. Nothing about this factory knows what a
    project calls its branches. ``branch`` left unset still reads ``main``,
    because a build with nothing recorded is a build from before the starting
    rule and ``main`` is the only thing there is to try; the caller says so in
    its own log rather than pretending it was told.

    Returns ``None`` on any failure (missing repo, no such branch, git
    absent): the caller refuses to make an offer it cannot pin, loudly.
    """
    wanted = str(branch or "").strip() or "main"
    try:
        # Through the factory's one git helper (in a worker thread): on a
        # failure its ``stderr`` is a fixed sentence, so git's own text never
        # reaches the log.
        proc = await run_git_async(["rev-parse", wanted], cwd=str(repo_root))
    except Exception as exc:  # noqa: BLE001 — best-effort probe, honest None
        logger.warning(
            "merge-offer: git rev-parse %s failed to run in %s (%s)",
            wanted,
            repo_root,
            exc,
        )
        return None
    if proc.returncode != 0:
        logger.warning(
            "merge-offer: git rev-parse %s exited %s in %s (%s)",
            wanted,
            proc.returncode,
            repo_root,
            (proc.stderr or "").strip(),
        )
        return None
    sha = (proc.stdout or "").strip()
    return sha or None


def head_reader_takes_a_branch(read_head: Callable[..., Any]) -> bool:
    """Does this ``git_head`` collaborator take the branch to read?

    The same shape as :func:`normalizer_accepts_rules_only` above, and for the
    same reason: this is an injected seam, a caller may have bound one that
    predates the recorded target branch, and a ``TypeError`` at the moment a
    card would be made costs the card. True when the signature names a second
    positional parameter or takes ``**kwargs``; a signature that cannot be
    read is taken as NOT taking it, so the old call is made.
    """
    try:
        signature = inspect.signature(read_head)
    except (TypeError, ValueError):
        return False
    for name, parameter in signature.parameters.items():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if name == "branch" and parameter.kind in (
            inspect.Parameter.KEYWORD_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            return True
    positional = [
        parameter
        for parameter in signature.parameters.values()
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 2


async def _ask_the_head_reader(
    read_head: Callable[..., Any], repo_root: Path, branch: str | None
) -> str | None:
    """Read the recorded branch's commit, whichever seam is bound.

    A seam that predates the recorded target branch is called the way it was
    always called, and the log says so — never a crash, and never a silently
    different branch.
    """
    if head_reader_takes_a_branch(read_head):
        return await read_head(repo_root, branch)
    if branch:
        logger.warning(
            "merge-offer: the bound head reader does not take a branch, so "
            "the card's pin is read the way it always was rather than from "
            "the recorded branch %s",
            branch,
        )
    return await read_head(repo_root)


@dataclass(frozen=True)
class TargetRead:
    """The offer's one read of the recorded target branch, whatever it found.

    ``commit`` when the fetch answered, ``refusal`` when it did not. Handed to
    the preview and the merge-check reading so they use the very same read as
    the card's pin and never fetch again: a read that failed is reported as
    that failure, and is not retried behind the pin's back.
    """

    commit: str | None = None
    refusal: str | None = None


def _the_default_branch_was_renamed(refusal: str | None) -> bool:
    """Is this ``target_branch_now``'s refusal for a renamed default branch?

    That refusal cannot clear by itself (which branch the work belongs on is
    a decision for a person), unlike a remote that could not be reached.
    """
    return "now says its default branch is" in str(refusal or "")


# ---------------------------------------------------------------------------
# What was actually checked about the finished feature — the card's own words
# ---------------------------------------------------------------------------
#
# WHY THIS EXISTS (21 September 2026). A build that reached this point is a
# build nothing refused. Until now that was the whole of what the card said,
# and "nothing was reported" read exactly like "nothing was wrong": the one
# build that answered with an empty list where seven entries were asked for,
# and whose own examples were never checked at all, offered a card that read
# "built clean". (That word was taken off the opening sentence on
# 21 September 2026; the sentence still counts the build's own tasks.)
#
# So the card gains a reading of two records the build leaves behind and the
# runner already exports: the whole-feature record (what the project's own
# check did, what it left unchecked, and what it saw when it asked the
# finished product something) and the code-checks summary (what the checks
# inside the build did, or did not do).
#
# THREE PROPERTIES THIS MUST KEEP, in order of importance:
#
# 1. It REPORTS and never refuses. Every way this can go wrong ends in a
#    sentence on the card and a card that is still offered. It is called the
#    way the scope pass is called and it never raises past itself.
# 2. "Not checked" is never worded as a pass. Four wordings, below, and none
#    of them can be mistaken for another.
# 3. It knows nothing about any language, test runner, protocol, database or
#    product. It carries the project's own TEXT and never reads, compares or
#    judges it. The one word here that belongs to anybody's toolchain is the
#    key ``shell_command_count``, which is the name of a field in a record
#    written elsewhere; this module repeats its number and says nothing about
#    what a command is.

#: Everything parts 1, 2 and 3a add to the card fits in this many characters
#: (design pass 21 September 2026, revision item 4). Jarvis does not cut long
#: text — it splits it into 2,900-character blocks — so the limit has to be
#: ours, and it is counted here over the whole block this reading adds.
FINISHED_FEATURE_BUDGET: int = 900

#: ``details`` key carrying the same reading as structured data.
FINISHED_FEATURE_DETAILS_KEY: str = "finished_feature_check"

#: The mark left wherever words were cut, so a reader can see it happened.
CUT_MARK: str = " …(cut)"

#: THE FOUR WORDINGS. They open the block, exactly one of them appears, and
#: no two of them can be read for each other. A check that ran and found
#: nothing wrong is NEVER worded like any of the last three.
CHECK_RAN: str = "The project's check of the finished feature ran."
CHECK_COULD_NOT_RUN: str = (
    "The project's check of the finished feature could not run:"
)
NO_CHECK_DECLARED: str = "This project declares no check of the finished feature."
EVIDENCE_UNAVAILABLE: str = "Feature-check evidence unavailable:"

#: A check that ran and came back red. It belongs to the first wording's
#: family ("it ran"), and a build whose check failed is not offered a card at
#: all — this is here so an unexpected record is still said plainly.
CHECK_RAN_AND_FAILED: str = (
    "The project's check of the finished feature ran and did not pass."
)

#: Said instead of "it left nothing on its not-checked list" when the record
#: carries no list that could be read (21 September 2026, the Stage C review).
#: An empty list is a statement; a list that is not there is not one, and the
#: difference has to be on the card or an absence reads as a clean run.
NO_NOT_CHECKED_LIST: str = "Its not-checked list could not be read."

#: Said instead of "ran" and "it left nothing on its not-checked list" when a
#: check that passed left an empty not-checked list but named none of the
#: feature's examples it ran (25 December 2026). The record carries an empty
#: list either way, so "left nothing" said more than the check did.
CHECK_RAN_AND_PASSED: str = (
    "The project's check of the finished feature ran and passed."
)
NO_EXAMPLE_NAMED: str = "It did not say which of the feature's examples it ran."

#: Said when the summary of the checks inside the build could not be read at
#: all (21 September 2026, the Stage C review). GuardKit writes that summary
#: on every finished build and never raises, so an absence means something
#: went wrong — and a missing line would cost the card a sentence and read as
#: nothing to report.
CODE_CHECKS_UNAVAILABLE: str = (
    "Code checks: no summary of them could be read, so nothing here says "
    "whether anything looked at the code."
)

#: Said instead when the only summary exported was written for a different
#: feature (21 September 2026, the coordinator's review of parts 1 and 2).
#: It is refused rather than shown, and the card says whose it was: another
#: feature's checks say nothing about this one, and a silent swap would read
#: as this feature's.
CODE_CHECKS_FOR_ANOTHER_FEATURE: str = (
    "Code checks: the summary exported was written for {other}, not for this "
    "feature, so nothing here says whether anything looked at this code."
)

#: How long the card will wait for the two records to be read. It is a disk
#: read of a small tree, so this is not a budget, it is a stop: a records
#: folder that has stopped answering must cost the owner a sentence on the
#: card and not a card that never arrives.
FINISHED_FEATURE_READ_SECONDS: float = 15.0

#: The record names, as the build leaves them. Only the file NAME is used:
#: nothing here assumes where in the exported tree they landed.
FEATURE_CHECK_RECORD_NAME: str = "feature_check.json"
CODE_CHECKS_RECORD_NAME: str = "code_checks.json"

#: The states one check reports about itself in that summary, in the record's
#: own words. Only these two mean a check actually looked at something; every
#: other state means it did not, and none of them may be worded as if it had.
#: Nothing here works out what a check is or what it looked at.
_CHECK_LOOKED: tuple[str, ...] = ("ran_and_found_nothing", "found_something")
#: The one state that says the check has nothing to say about a project of
#: this kind. It is counted and said in so many words, because a summary full
#: of it used to come out as "no findings" (21 September 2026, Stage C review).
_CHECK_KIND_NOT_SUPPORTED: str = "kind_of_project_not_supported"

#: Caps, applied before the budget is counted.
MAX_OBSERVATIONS_ON_THE_CARD: int = 6
_OBSERVATION_SIDE_CHARS: int = 260
_NOT_CHECKED_LINE_CHARS: int = 300
_CODE_CHECKS_LINE_CHARS: int = 220
_NAMES_ON_THE_CARD: int = 3
_REASON_CHARS: int = 160
#: How many entries of each list the DETAILS carry (the card's own words are
#: capped much harder by the budget above; the details are the full record's
#: shape for anyone reading the row afterwards).
_DETAILS_LIST_CAP: int = 50


@dataclass(frozen=True)
class WhatWasChecked:
    """The card's sentences about the finished feature, and the same as data.

    ``lines`` is what goes on the face of the card, already inside
    :data:`FINISHED_FEATURE_BUDGET`. ``details`` is the same reading as
    structured data for the durable row and the approval envelope. ``state``
    is which of the four wordings was used.
    """

    state: str
    lines: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """The block as it goes on the card: ONE SENTENCE PER LINE.

        Joined with a line break and not a space (21 September 2026). Read
        as one paragraph, the four wordings, the not-checked list, each
        observation and the code-checks line ran together into a wall of
        text a person skims past — and the whole point of this reading is
        that a person reads it. A line break costs exactly what a space
        cost, so :data:`FINISHED_FEATURE_BUDGET` is unchanged and the
        breaks are counted inside it.
        """
        return "\n".join(self.lines)


def _tidy(value: Any) -> str:
    """One line of whitespace-collapsed text, never ``None``."""
    return " ".join(str(value if value is not None else "").split())


def _shorten(value: Any, limit: int) -> str:
    """``value`` as one line, cut at ``limit`` with a visible mark."""
    text = _tidy(value)
    if len(text) <= limit:
        return text
    keep = max(limit - len(CUT_MARK), 0)
    return text[:keep].rstrip() + CUT_MARK


def _feature_a_record_names(data: Mapping[str, Any]) -> str:
    """The feature a record says it is about, or ``""`` when it names none.

    ``"none"`` and ``"null"`` are read as naming none: the record is written
    from whatever the build was given, and a build with no feature name in
    hand writes the word rather than leaving the field out.
    """
    named = _tidy(data.get("feature"))
    return "" if named.casefold() in _NAMES_NO_FEATURE else named


#: What a record's ``feature`` field can say that is not a feature's name.
_NAMES_NO_FEATURE: tuple[str, ...] = ("", "none", "null")


def _read_one_record(
    build_id: str, name: str, feature_id: str | None, repo: str | None = None
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """One exported record by FILE NAME. Never raises.

    Returns ``(record, why not, the other feature it was written for)``.

    Globs ``<receipts of repo>/<build_id>/**/<name>`` (one sandbox per
    project: :func:`forge.receipts.receipts_root_for`), so nothing here knows
    or assumes where in the exported tree a record landed.

    **A record that names a DIFFERENT feature is refused, never returned**
    (21 September 2026, after the coordinator's review of parts 1 and 2). It
    used only to lose a preference, so when this build's own record was
    missing another feature's answers were shown as this feature's — the one
    reading on the card an owner cannot check for himself. When every copy
    found is refused, the reading is "evidence unavailable" with the other
    feature named, and the card is still offered.

    A record that names NO feature is ACCEPTED, because the build's own
    folder already scopes it and nothing about it is a mismatch that can be
    shown. GuardKit does always write the field — ``feature_check.py``
    (``to_dict``) and ``code_checks.py`` both put the build's feature in
    every record they write — so an unnamed record is an older or foreign
    shape, not this build's neighbour. A record naming this feature still
    wins over an unnamed one, then the shallowest path, then alphabetical
    order — a rule with no ties in it, so two runs can never disagree.
    """
    try:
        root = receipts_root_for(repo) / build_id
        if not root.is_dir():
            return None, "nothing was exported for this build", None
        found = sorted(
            root.glob(f"**/{name}"), key=lambda p: (len(p.parts), str(p))
        )
        if not found:
            return None, f"no {name} was exported for this build", None
        wanted = _tidy(feature_id)
        records: list[tuple[int, Path, dict[str, Any]]] = []
        refused: list[str] = []
        first_trouble: str | None = None
        for path in found:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                if first_trouble is None:
                    first_trouble = (
                        f"{name} could not be read ({type(exc).__name__})"
                    )
                continue
            if not isinstance(data, dict):
                if first_trouble is None:
                    first_trouble = f"{name} is not a record this could read"
                continue
            named = _feature_a_record_names(data)
            if wanted and named and named.casefold() != wanted.casefold():
                if named not in refused:
                    refused.append(named)
                continue
            records.append((0 if named else 1, path, data))
        if records:
            records.sort(key=lambda item: item[0])
            return records[0][2], None, None
        if refused:
            others = ", ".join(_shorten(other, 60) for other in refused[:3])
            if len(refused) > 3:
                others = f"{others} and {len(refused) - 3} more"
            reason = (
                f"the only {name} exported was written for {others}, not for "
                f"this feature"
                if len(refused) == 1
                else f"every {name} exported was written for another feature "
                f"({others})"
            )
            logger.warning(
                "the finished-feature reading: every %s exported under %s "
                "names another feature (%s) — it is refused and the card "
                "says the evidence was unavailable",
                name,
                build_id,
                others,
            )
            return None, reason, others
        return None, first_trouble or f"no {name} could be read", None
    except Exception as exc:  # noqa: BLE001 — a reader never stops a card
        logger.debug(
            "the finished-feature reading: %s could not be looked for under "
            "%s (%s)",
            name,
            build_id,
            exc,
        )
        return None, f"{name} could not be looked for ({type(exc).__name__})", None


# ---------------------------------------------------------------------------
# The build reviewer's notes (the build reviewer design of 29 October 2026)
# ---------------------------------------------------------------------------

#: GuardKit writes what each task's final review left (at most ten findings,
#: each with its pattern, place and one sentence) beside the code-checks
#: summary, in the folder the runner exports.
BUILD_REVIEW_NOTES_NAME = "build_review_notes.json"

#: The card's line, the way the build card shows the planner's notes. Advice
#: for the person deciding: nothing waits or refuses on it.
BUILD_REVIEW_NOTES_LINE = "The build reviewer's notes for you: {notes}"


def card_line_about_the_build_review(record: Any) -> str:
    """The reviewer's leftover findings as one card line, or ``""`` for none."""
    if not isinstance(record, Mapping):
        return ""
    notes = record.get("notes")
    if not isinstance(notes, list):
        return ""
    parts = []
    for note in notes[:10]:
        if not isinstance(note, Mapping):
            continue
        where = " ".join(
            _tidy(note.get(key)) for key in ("task_id", "pattern", "location")
            if _tidy(note.get(key))
        )
        what = _shorten(note.get("description"), 200).rstrip(".")
        if where or what:
            parts.append(f"{where}: {what}." if where and what else f"{where or what}.")
    total = record.get("total")
    if parts and isinstance(total, int) and total > len(parts):
        parts.append(f"({total - len(parts)} more in the build's records.)")
    # GuardKit's last look over the finished code (3 November 2026): the
    # notes it did not report again are only counted. Older files have none.
    rechecked = record.get("rechecked")
    gone = rechecked.get("no_longer_apply") if isinstance(rechecked, Mapping) else None
    if isinstance(gone, int) and not isinstance(gone, bool) and gone > 0:
        noun = "note no longer applies" if gone == 1 else "notes no longer apply"
        parts.append(f"({gone} earlier {noun} to the finished code.)")
    if not parts:
        return ""
    return BUILD_REVIEW_NOTES_LINE.format(notes=" ".join(parts))


#: GuardKit's list of the changes in the offered commit that no review read,
#: with its sentence about them (``end_review.unreviewed``, 5 December 2026),
#: in the same file.
UNREVIEWED_KEY = "unreviewed"


def card_line_about_unreviewed_changes(record: Any) -> str:
    """GuardKit's sentence about the changes no review read, exactly as it
    wrote it, or ``""``. Nothing in it is read, counted or cut here: GuardKit
    makes the sentence and the list it describes from one rule."""
    if not isinstance(record, Mapping):
        return ""
    found = record.get(UNREVIEWED_KEY)
    sentence = found.get("sentence") if isinstance(found, Mapping) else None
    return sentence.strip() if isinstance(sentence, str) else ""


#: GuardKit's sentence about faults the end review placed in files the
#: project declares read-only for the builder that are still open, or were
#: sent to a final repair no review read (``end_review.not_done``, 13 December
#: 2026), in the same file.
NOT_DONE_KEY = "not_done"


def card_line_about_what_is_not_done(record: Any) -> str:
    """GuardKit's sentence about faults in read-only files that are still
    open or were never checked, exactly as it wrote it, or ``""``. As with
    :func:`card_line_about_unreviewed_changes`, nothing in it is read, counted
    or cut here (13 December 2026: FEAT-52B0's card said nothing about the
    two notes the request asked for and the builder could not write)."""
    if not isinstance(record, Mapping):
        return ""
    found = record.get(NOT_DONE_KEY)
    sentence = found.get("sentence") if isinstance(found, Mapping) else None
    return sentence.strip() if isinstance(sentence, str) else ""


def read_build_review_lines(
    build_id: str, feature_id: str | None = None, *, repo: str | None = None
) -> tuple[str, str, str]:
    """The card's three lines from the build review notes file: the sentence
    about changes no review read, the build reviewer's notes, and the
    sentence about what is not done. Each is ``""`` when there is nothing to
    say. Never raises."""
    record, _why_not, _other = _read_one_record(
        build_id, BUILD_REVIEW_NOTES_NAME, feature_id, repo
    )
    return (
        card_line_about_unreviewed_changes(record),
        card_line_about_the_build_review(record),
        card_line_about_what_is_not_done(record),
    )


def read_build_review_notes(
    build_id: str, feature_id: str | None = None, *, repo: str | None = None
) -> str:
    """The card line for the build reviewer's notes, or ``""``. Never raises."""
    return read_build_review_lines(build_id, feature_id, repo=repo)[1]


def read_what_was_checked(
    build_id: str, feature_id: str | None = None, *, repo: str | None = None
) -> tuple[
    dict[str, Any] | None, dict[str, Any] | None, str | None, str | None
]:
    """The two exported records for this build.

    ``(record, code checks, why not, the code-checks summary was another
    feature's)``.

    ``why not`` is a short reason the whole-feature record could not be read.
    The fourth value is set only when the code-checks summary was refused for
    naming a different feature, because that is the one absence the card has
    to explain rather than pass over: every other way the summary can be
    missing already has its own sentence. Never raises.
    """
    record, why_not, _ = _read_one_record(
        build_id, FEATURE_CHECK_RECORD_NAME, feature_id, repo
    )
    code_checks, _, code_checks_for_another = _read_one_record(
        build_id, CODE_CHECKS_RECORD_NAME, feature_id, repo
    )
    return record, code_checks, why_not, code_checks_for_another


def _pairs(raw: Any, keys: tuple[str, str]) -> list[tuple[str, str]]:
    """A list of two-sided entries, read defensively. Anything else is dropped."""
    out: list[tuple[str, str]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        left = _tidy(item.get(keys[0]))
        right = _tidy(item.get(keys[1]))
        if left or right:
            out.append((left, right))
    return out


def _not_checked_line(names: list[str], total: int, limit: int) -> str:
    """``Not checked: 7 — a; b — and 5 more.`` in the record's own words.

    Names are added one at a time only while the WHOLE line still fits, so
    the line is never cut in the middle of a name and the count at the front
    is always the truth. With room for none of them it is a bare count, which
    is still an honest sentence.
    """
    head = f"Not checked: {total}"

    def assembled(shown: list[str]) -> str:
        if not shown:
            return f"{head}."
        rest = total - len(shown)
        tail = f" — and {rest} more." if rest > 0 else "."
        return f"{head} — " + "; ".join(shown) + tail

    shown: list[str] = []
    for name in names[:_NAMES_ON_THE_CARD]:
        tidy = _shorten(name, 140)
        if not tidy:
            continue
        if len(assembled(shown + [tidy])) > limit:
            break
        shown.append(tidy)
    return assembled(shown)


def _code_checks_line(
    code_checks: Mapping[str, Any] | None,
    for_another_feature: str | None = None,
) -> str:
    """One line about what the checks inside the build did.

    Findings are named, tasks nothing looked at are counted, and commands the
    build ran directly are noted because a file one of those wrote is in no
    list any check could read. It never refuses anything.

    **"No findings" is said only when a check actually looked at something**
    (21 September 2026, the Stage C review). A summary where every check said
    it does not cover this kind of project, or kept nothing at all, used to
    come out as the single line "Code checks: no findings." — which an owner
    reads as "the code was checked and was clean". The states are the
    record's own; they are counted, not interpreted.

    **A check that could read only part of what it was given says so**
    (21 September 2026). The record carries that count as ``inputs_not_read``
    beside the state, for a group of tasks and now for a task as well; the
    numbers are added up and repeated, and nothing here works out what an
    input is.

    **A summary written for a different feature is refused, and the line says
    whose it was** (21 September 2026, the coordinator's review of parts 1
    and 2).
    """
    if not isinstance(code_checks, Mapping):
        if for_another_feature:
            return _shorten(
                CODE_CHECKS_FOR_ANOTHER_FEATURE.format(
                    other=_shorten(for_another_feature, 60)
                ),
                _CODE_CHECKS_LINE_CHARS,
            )
        return CODE_CHECKS_UNAVAILABLE
    said: list[str] = []
    try:
        finding_count = int(code_checks.get("finding_count") or 0)
    except (TypeError, ValueError):
        finding_count = 0
    names: list[str] = []
    blocks_total = 0
    looked = 0
    kind_not_supported = 0
    # How many of the things the checks were given they could not read. A
    # check that read only part of its input and found nothing in the rest
    # has not covered the part it could not read, so the record carries the
    # number beside the state and the card repeats it (21 September 2026).
    partly_read = 0
    for row in list(code_checks.get("tasks") or []) + list(
        code_checks.get("groups") or []
    ):
        if not isinstance(row, Mapping):
            continue
        checks = row.get("checks")
        blocks = (
            list(checks.values()) if isinstance(checks, Mapping) else [row]
        )
        for block in blocks:
            if not isinstance(block, Mapping):
                continue
            blocks_total += 1
            state = _tidy(block.get("state")).lower()
            if state in _CHECK_LOOKED:
                looked += 1
            elif state == _CHECK_KIND_NOT_SUPPORTED:
                kind_not_supported += 1
            try:
                unread = block.get("inputs_not_read")
                partly_read += int(unread) if unread is not None else 0
            except (TypeError, ValueError):
                pass
            for finding in list(block.get("findings") or []):
                if not isinstance(finding, Mapping):
                    continue
                name = _tidy(finding.get("name")) or _tidy(finding.get("file"))
                if name and name not in names:
                    names.append(name)
    if finding_count:
        shown = names[:_NAMES_ON_THE_CARD]
        rest = finding_count - len(shown)
        named = ", ".join(shown)
        if shown and rest > 0:
            named = f"{named} and {rest} more"
        elif not shown:
            named = "not named in the summary"
        said.append(
            f"{finding_count} finding{'s' if finding_count != 1 else ''} "
            f"({named})"
        )
    elif looked:
        # A check that read only part of what it was given found nothing IN
        # THAT PART; leading the line with a bare "no findings" would say more
        # than it knows (coordinator's review, 21 September 2026).
        said.append(
            "no findings in what could be read" if partly_read > 0 else "no findings"
        )
    elif blocks_total:
        said.append("nothing was checked")
    else:
        said.append("no check of the code is recorded here")
    if kind_not_supported:
        said.append(
            f"{kind_not_supported} of {blocks_total} checks do not cover this "
            "kind of project"
        )
    if partly_read > 0:
        said.append(
            f"{partly_read} thing{'s' if partly_read != 1 else ''} the checks "
            "were given could not be read"
        )
    try:
        not_checked = int(code_checks.get("tasks_with_something_not_checked") or 0)
        total = int(code_checks.get("tasks_total") or 0)
    except (TypeError, ValueError):
        not_checked, total = 0, 0
    if not_checked:
        said.append(f"{not_checked} of {total} tasks not fully checked")
    try:
        # The key belongs to the record this reads; its number is repeated
        # here and nothing is worked out from it.
        commands = int(code_checks.get("shell_command_count") or 0)
    except (TypeError, ValueError):
        commands = 0
    if commands:
        said.append(
            f"{commands} commands the build ran directly, and files they "
            "wrote are in no list a check could read"
        )
    return _shorten("Code checks: " + " · ".join(said) + ".", _CODE_CHECKS_LINE_CHARS)


def what_was_checked(
    record: Mapping[str, Any] | None,
    code_checks: Mapping[str, Any] | None = None,
    why_not: str | None = None,
    code_checks_for_another_feature: str | None = None,
) -> WhatWasChecked:
    """Turn the two records into the card's sentences. Never raises.

    The block is: one of the four wordings; then what was left unchecked;
    then up to six of the project's own observations, each said as what was
    asked and what came back; then one line about the checks inside the
    build. It is cut to :data:`FINISHED_FEATURE_BUDGET` with a visible mark,
    and the not-checked list shortens to a bare count BEFORE any observation
    is dropped.
    """
    try:
        return _what_was_checked(
            record, code_checks, why_not, code_checks_for_another_feature
        )
    except Exception as exc:  # noqa: BLE001 — a reader never stops a card
        logger.warning(
            "the finished-feature reading: the records could not be put into "
            "words (%s: %s) — the card says the evidence was unavailable",
            type(exc).__name__,
            exc,
        )
        return WhatWasChecked(
            state="unavailable",
            lines=(f"{EVIDENCE_UNAVAILABLE} it could not be read here.",),
            details={
                "state": "unavailable",
                "reason": f"it could not be read here ({type(exc).__name__})",
            },
        )


def _what_was_checked(
    record: Mapping[str, Any] | None,
    code_checks: Mapping[str, Any] | None,
    why_not: str | None,
    code_checks_for_another_feature: str | None = None,
) -> WhatWasChecked:
    details: dict[str, Any] = {"budget_characters": FINISHED_FEATURE_BUDGET}
    if code_checks_for_another_feature:
        details["code_checks_written_for"] = code_checks_for_another_feature

    # (1) Which of the four wordings opens the block.
    if not isinstance(record, Mapping):
        reason = _shorten(why_not or "no record of the check was found", _REASON_CHARS)
        opening = f"{EVIDENCE_UNAVAILABLE} {reason}"
        state = "unavailable"
        details.update({"state": state, "reason": reason})
        # One record refused and the other good is said honestly both ways:
        # the whole-feature reading is unavailable, and the summary of the
        # checks inside the build is still shown when it was readable (or
        # named as another feature's when it was refused).
        tail = ""
        if isinstance(code_checks, Mapping) or code_checks_for_another_feature:
            tail = _code_checks_line(code_checks, code_checks_for_another_feature)
            details["code_checks_summary_read"] = isinstance(code_checks, Mapping)
            if isinstance(code_checks, Mapping):
                details["code_checks"] = _code_checks_details(code_checks)
        return _fit(state, [opening], [], tail, details)

    status = _tidy(record.get("status")).lower()
    declared = record.get("declared")
    if status == "not_declared" or declared is False:
        state = "not_declared"
        details.update({"state": state, "reason": _tidy(record.get("reason"))})
        return _fit(state, [NO_CHECK_DECLARED], [], "", details)

    # (1b) A record that does not say the check ran is not a record of a
    # check that ran (21 September 2026, the Stage C review and its
    # re-check). GuardKit always writes a status, so a record without one is
    # truncated or corrupted — and a list beside it is not evidence that
    # anything ran, only that something was written down. Both cases take
    # the wording kept for evidence that cannot be read; neither may open
    # with "The project's check of the finished feature ran."
    carries_not_checked = isinstance(record.get("not_checked"), list)
    carries_a_list = (
        carries_not_checked
        or isinstance(record.get("observations"), list)
        or isinstance(record.get("scenarios_covered"), list)
    )
    if not status:
        reason = _shorten(
            why_not
            or (
                "the record does not say whether the check ran"
                if carries_a_list
                else "the record carries no status and none of its lists"
            ),
            _REASON_CHARS,
        )
        state = "unavailable"
        details.update(
            {
                "state": state,
                "reason": reason,
                "carried_a_list_without_a_status": carries_a_list,
            }
        )
        return _fit(state, [f"{EVIDENCE_UNAVAILABLE} {reason}"], [], "", details)

    # (2) What the check left unchecked. COUNT THE LIST, never the record's
    # own total: that field adds the central guard's names to the project's
    # names for the same examples, so it says fourteen beside seven entries
    # (found while driving stage B, 21 September 2026). The list is the one
    # thing here that cannot double-count itself.
    not_checked = _pairs(record.get("not_checked"), ("name", "reason"))
    not_checked_count = len(not_checked)

    if status == "could_not_run":
        reason = _shorten(
            record.get("could_not_run_reason")
            or record.get("reason")
            or "the project did not say why",
            _REASON_CHARS,
        )
        opening = f"{CHECK_COULD_NOT_RUN} {reason}"
        state = "could_not_run"
    elif status and status != "passed":
        opening = CHECK_RAN_AND_FAILED
        state = "ran"
    else:
        opening = CHECK_RAN
        state = "ran"

    covered = record.get("scenarios_covered")
    names_an_example = isinstance(covered, list) and any(
        _tidy(name) for name in covered
    )

    head = [opening]
    if not_checked_count:
        head.append(
            _not_checked_line(
                [name for name, _ in not_checked],
                not_checked_count,
                _NOT_CHECKED_LINE_CHARS,
            )
        )
    elif opening == CHECK_RAN and carries_not_checked and not names_an_example:
        # A pass with an empty list that names no example it ran says only
        # that it ran and passed (25 December 2026).
        head = [CHECK_RAN_AND_PASSED, NO_EXAMPLE_NAMED]
    elif state == "ran":
        # An empty list is the project saying "nothing was left unchecked".
        # A list that is not there says nothing at all, and the two must not
        # be worded the same (21 September 2026, the Stage C review).
        head.append(
            "It left nothing on its not-checked list."
            if carries_not_checked
            else NO_NOT_CHECKED_LIST
        )

    # (3) The project's own observations, as text, capped and never judged.
    observations = _pairs(record.get("observations"), ("asked", "answered"))[
        :MAX_OBSERVATIONS_ON_THE_CARD
    ]
    observed = [
        "Asked: "
        + (_shorten(asked, _OBSERVATION_SIDE_CHARS) or "(not said)")
        + " / Answered: "
        + (_shorten(answered, _OBSERVATION_SIDE_CHARS) or "(not said)")
        for asked, answered in observations
    ]

    details.update(
        {
            "state": state,
            "status": status or None,
            "could_not_run_reason": _tidy(record.get("could_not_run_reason")) or None,
            "not_checked_count": not_checked_count,
            "not_checked": [
                {"name": name, "reason": reason}
                for name, reason in not_checked[:_DETAILS_LIST_CAP]
            ],
            "scenarios_covered": [
                _tidy(name)
                for name in list(record.get("scenarios_covered") or [])
                if _tidy(name)
            ][:_DETAILS_LIST_CAP],
            "observations": [
                {"asked": asked, "answered": answered}
                for asked, answered in observations
            ],
            "observations_count": len(observations),
        }
    )
    details["code_checks_summary_read"] = isinstance(code_checks, Mapping)
    if isinstance(code_checks, Mapping):
        details["code_checks"] = _code_checks_details(code_checks)

    return _fit(
        state,
        head,
        observed,
        _code_checks_line(code_checks, code_checks_for_another_feature),
        details,
        not_checked_count=not_checked_count,
    )


def _code_checks_details(code_checks: Mapping[str, Any]) -> dict[str, Any]:
    """The summary's own numbers for the durable row. Nothing is worked out."""
    return {
        key: code_checks.get(key)
        for key in (
            "finding_count",
            "tasks_total",
            "tasks_with_something_not_checked",
            "tasks_not_checked",
            "shell_command_count",
        )
        if key in code_checks
    }


def _fit(
    state: str,
    head: list[str],
    observed: list[str],
    code_checks_line: str,
    details: dict[str, Any],
    *,
    not_checked_count: int = 0,
) -> WhatWasChecked:
    """Put the block inside the budget, in the order the design fixed.

    The not-checked list shortens to a bare count first; then observations
    are dropped from the end, and the card says how many are not shown; only
    then is what is left cut with a visible mark. The code-checks line is
    never one of the things dropped — it is the shortest and it is the only
    one that speaks for the checks inside the build.
    """
    tail = [code_checks_line] if code_checks_line else []

    def whole(parts: list[str]) -> str:
        # ONE SENTENCE PER LINE (21 September 2026). The separator is a line
        # break rather than a space, and it is one character either way, so
        # every number this function works out — the budget, the cut, the
        # card's own character count — counts the breaks and is unchanged.
        return "\n".join(p for p in parts if p)

    shortened = False
    dropped = 0
    lines = head + observed + tail
    if len(whole(lines)) > FINISHED_FEATURE_BUDGET and not_checked_count:
        head = [head[0], f"Not checked: {not_checked_count}."]
        shortened = True
        lines = head + observed + tail

    kept = list(observed)
    while len(whole(lines)) > FINISHED_FEATURE_BUDGET and kept:
        kept.pop()
        dropped = len(observed) - len(kept)
        note = [
            f"({dropped} more observation{'s' if dropped != 1 else ''} not "
            "shown here.)"
        ]
        lines = head + kept + note + tail

    text = whole(lines)
    cut = False
    if len(text) > FINISHED_FEATURE_BUDGET:
        text = _shorten(text, FINISHED_FEATURE_BUDGET)
        lines = [text]
        cut = True

    details.update(
        {
            "card_characters": len(whole(lines)),
            "not_checked_shortened_to_a_count": shortened,
            "observations_not_shown": dropped,
            "cut_to_fit": cut,
            "card_lines": list(lines),
        }
    )
    return WhatWasChecked(state=state, lines=tuple(lines), details=details)


def request_behind_the_build(pool: Any, row: Any) -> tuple[str | None, str | None, str | None]:
    """The sentence this build was asked for — ``(request, where from, why not)``.

    A routine build's ``correlation_id`` is the planning run's own, so one
    read of ``planning_runs`` finds the sentence; measured read-only against
    the live ledger on 2026-09-15, that join lands 90 times out of 91.

    A REPAIR build's correlation id is the made-up ``fix-build-<parent build
    id>``, which joins nothing at all — 0 times out of 112 — so it resolves
    through its parent build's row in one hop instead. If neither finds a
    sentence, this says why in ordinary words and the scope pass then
    publishes "the sentence could not be found" rather than an empty request.

    Never raises.
    """
    from forge.pipeline.fix_row_producer import source_build_id_from_correlation_id

    correlation_id = str(getattr(row, "correlation_id", "") or "").strip()
    source = REQUEST_FROM_THE_RUN
    if not correlation_id:
        return None, None, "this build's row carries no correlation id"

    parent_build = source_build_id_from_correlation_id(correlation_id)
    if parent_build:
        source = REQUEST_FROM_THE_PARENT
        try:
            parent_row = pool.get_build_row(parent_build)
        except Exception as exc:  # noqa: BLE001 — a reader never stops a card
            return None, None, (
                f"the build this repair belongs to ({parent_build}) could not "
                f"be read ({type(exc).__name__})"
            )
        if parent_row is None:
            return None, None, (
                f"the build this repair belongs to ({parent_build}) is not in "
                "the record, so the sentence behind it could not be found"
            )
        correlation_id = str(getattr(parent_row, "correlation_id", "") or "").strip()
        if not correlation_id:
            return None, None, (
                f"the build this repair belongs to ({parent_build}) carries no "
                "correlation id"
            )

    try:
        text = _read_request_text(pool, correlation_id)
    except Exception as exc:  # noqa: BLE001 — a reader never stops a card
        return None, None, (
            f"the planning record for {correlation_id} could not be read "
            f"({type(exc).__name__})"
        )
    if not text:
        return None, None, (
            f"there is no planning record for {correlation_id}, so the "
            "sentence behind this build could not be found"
        )
    return text, source, None


def _read_request_text(pool: Any, correlation_id: str) -> str | None:
    """One read of ``planning_runs.request_text``, read-only where it can be.

    Opens a fresh read-only handle on the same database file the facade
    writes to — the pattern every other read side uses — and falls back to
    the facade's own connection for the in-memory databases tests run on.
    """
    from forge.adapters.sqlite.connect import read_only_connect

    db_path = getattr(pool, "db_path", None)
    statement = "SELECT request_text FROM planning_runs WHERE correlation_id = ?"
    if db_path is None or str(db_path) in ("", ":memory:"):
        cursor = pool.connection.execute(statement, (correlation_id,))
        found = cursor.fetchone()
    else:
        cx = read_only_connect(db_path)
        try:
            found = cx.execute(statement, (correlation_id,)).fetchone()
        finally:
            cx.close()
    if found is None:
        return None
    text = found[0] if not isinstance(found, dict) else found.get("request_text")
    text = str(text or "").strip()
    return text or None


# ---------------------------------------------------------------------------
# When planning registered no after-deploy check (4 October 2026)
# ---------------------------------------------------------------------------
#
# Planning tries to register an after-deploy check for each feature on its
# own: it reads the address the spec named, fills the project's own check
# template and adds it to the project's own check list. When it cannot, it
# records why on the planning run and carries on, which is right; but nothing
# ever read that record, so a merge card for a PATCH or DELETE feature looked
# exactly like one for a feature that had its check. Both merge cards now
# carry one sentence when that happened. It says only what planning did, never
# that no other check exists: a project may supply its own (a check of its own
# under qa/gates/ listed in qa/gates/registry.yaml, or Hurl files under
# qa/twins/).

#: The planning step that registers (or skips) the after-deploy check.
AFTER_DEPLOY_CHECK_STAGE: str = "qa-feature-gate"

#: Why planning registered no after-deploy check, as recorded on the skip.
SKIP_UNSUPPORTED_METHOD: str = "unsupported_method"
SKIP_UNSUPPORTED_ADDRESS: str = "unsupported_address"
SKIP_PLACEHOLDER_IN_ADDRESS: str = "placeholder_in_address"
SKIP_NO_ENDPOINT_NAMED: str = "no_endpoint_named"
SKIP_NO_PASS_BARS: str = "no_pass_bars"
SKIP_NO_TEMPLATE: str = "no_template"
SKIP_NO_REGISTRY: str = "no_registry"
#: Registering the check failed (a template that would not fill, a registry
#: GuardKit's validator refused, a write that failed): step 2, 26 October 2026.
SKIP_REGISTRATION_FAILED: str = "registration_failed"

#: The one sentence both merge cards carry, with the reason in plain words.
NO_AFTER_DEPLOY_CHECK_SENTENCE: str = (
    "Planning did not register an after-deploy check for this feature "
    "automatically (reason: {reason})."
)

#: What a record written before reason codes existed said when the spec
#: named no GET address, and the plain words for it.
_OLD_NO_ADDRESS_TEXT: str = "no derivable endpoint"
_OLD_NO_ADDRESS_WORDS: str = "no address it could check was found"


def placeholders_in(path: str) -> list[str]:
    """The ``{name}`` placeholders in an address, in order, as written.

    An address with a placeholder cannot be checked as it stands: the check
    sends it exactly as written, and the server sees a literal ``{user_id}``.
    """
    return [f"{{{name}}}" for name in re.findall(r"\{([^{}/]*)", str(path or ""))]


def _plain_reason(details: Mapping[str, Any]) -> str:
    """The recorded reason, in the words the card uses."""
    code = str(details.get("reason_code") or "").strip()
    address = details.get("address")
    method = path = ""
    if isinstance(address, Mapping):
        method = str(address.get("method") or "").strip().upper()
        path = str(address.get("path") or "").strip()
    if code == SKIP_UNSUPPORTED_METHOD:
        if method:
            return f"only GET addresses are supported, and this one is {method}"
        return "only GET addresses are supported"
    if code == SKIP_UNSUPPORTED_ADDRESS:
        if path:
            return (
                f"the address {path} has characters a check cannot send as "
                "written"
            )
        return "the address has characters a check cannot send as written"
    if code == SKIP_PLACEHOLDER_IN_ADDRESS:
        names = placeholders_in(path)
        if len(names) == 1:
            return f"the address has a placeholder, {names[0]}"
        if names:
            return (
                "the address has placeholders, "
                f"{', '.join(names[:-1])} and {names[-1]}"
            )
        return "the address has a placeholder"
    if code == SKIP_NO_ENDPOINT_NAMED:
        return "the spec named no address"
    if code == SKIP_NO_PASS_BARS:
        return "the plan registered no pass bars"
    if code == SKIP_NO_TEMPLATE:
        return "the project has no gate template"
    if code == SKIP_NO_REGISTRY:
        return "the project has no gate registry"
    if code == SKIP_REGISTRATION_FAILED:
        return "registering the check failed"
    # A record from before the reason codes, or a code this reader does not
    # know: the one old wording that is not plain gets plain words, and any
    # other text is passed on exactly as it was recorded.
    text = str(details.get("reason") or "").strip()
    if text.startswith(_OLD_NO_ADDRESS_TEXT):
        return _OLD_NO_ADDRESS_WORDS
    return text or "none was recorded"


@dataclass(frozen=True)
class AfterDeployCheckSkip:
    """Planning's record that it registered no after-deploy check.

    ``reason_code``, ``feature_id`` and ``address`` are ``None`` on records
    written before 4 October 2026, which carry only the free-text reason.
    """

    planning_run: str
    reason: str
    reason_code: str | None = None
    feature_id: str | None = None
    address: Mapping[str, Any] | None = None

    @property
    def sentence(self) -> str:
        return NO_AFTER_DEPLOY_CHECK_SENTENCE.format(reason=self.reason)


def _planning_run_behind(pool: Any, row: Any) -> str | None:
    """The planning run a build came from, or ``None`` (and why, logged).

    The same join :func:`request_behind_the_build` makes: a routine build's
    ``correlation_id`` is the planning run's own, and a repair build's
    ``fix-build-<parent build id>`` goes one hop to the parent's row.
    """
    from forge.pipeline.fix_row_producer import source_build_id_from_correlation_id

    build_id = str(getattr(row, "build_id", "") or "")
    correlation_id = str(getattr(row, "correlation_id", "") or "").strip()
    if not correlation_id:
        logger.info(
            "the after-deploy check: %s carries no correlation id, so no "
            "planning record was read and the merge card says nothing about it",
            build_id,
        )
        return None
    parent_build = source_build_id_from_correlation_id(correlation_id)
    if not parent_build:
        return correlation_id
    parent_row = pool.get_build_row(parent_build)
    parent_correlation = str(
        getattr(parent_row, "correlation_id", "") or ""
    ).strip() if parent_row is not None else ""
    if not parent_correlation:
        logger.info(
            "the after-deploy check: the build repair %s belongs to (%s) is "
            "not in the record or carries no correlation id, so no planning "
            "record was read and the merge card says nothing about it",
            build_id,
            parent_build,
        )
        return None
    return parent_correlation


def _one_row(pool: Any, statement: str, params: tuple[Any, ...]) -> Any:
    """One row of a read of the shared ledger, read only where it can be."""
    from forge.adapters.sqlite.connect import read_only_connect

    db_path = getattr(pool, "db_path", None)
    if db_path is None or str(db_path) in ("", ":memory:"):
        return pool.connection.execute(statement, params).fetchone()
    cx = read_only_connect(db_path)
    try:
        return cx.execute(statement, params).fetchone()
    finally:
        cx.close()


def _read_after_deploy_check_event(pool: Any, correlation_id: str) -> str | None:
    """The latest ``qa-feature-gate`` record's details for one planning run."""
    found = _one_row(
        pool,
        "SELECT details_json FROM planning_run_events "
        "WHERE correlation_id = ? AND stage_label = ? AND status = 'approved' "
        "ORDER BY id DESC LIMIT 1",
        (correlation_id, AFTER_DEPLOY_CHECK_STAGE),
    )
    if found is None:
        return None
    raw = found[0] if not isinstance(found, dict) else found.get("details_json")
    return str(raw) if raw else ""


def _admission_record(pool: Any, build_id: str) -> bool | None:
    """What a prepared build's admission recorded beside its row: ``True``
    when a signed-off record was declared, ``False`` when none was, ``None``
    when there is no admission record (a build not admitted that way)."""
    from forge.lifecycle.persistence import PREPARED_ADMISSION_STAGE

    found = _one_row(
        pool,
        "SELECT details_json FROM stage_log WHERE build_id = ? "
        "AND target_identifier = ? ORDER BY id DESC LIMIT 1",
        (build_id, PREPARED_ADMISSION_STAGE),
    )
    if found is None:
        return None
    details = json.loads(found[0] or "{}") or {}
    if "reference_signed_off" not in details:
        return None
    return bool(details.get("reference_signed_off"))


def signed_off_declared_at_start(pool: Any, row: Any) -> bool | None:
    """Whether ``reference.signed_off`` was declared where this build's work
    started (17 October 2026, coach's review and Codex implementation review
    R4).

    ``True``/``False`` from a durable record made at the start: the prepared
    admission's record beside the build row (or, for a repair, beside its
    parent's), else the planning run's own (a run that passed its door — its
    memory name is recorded — and recorded reference material naming a
    record, or not). ``None`` when nothing was recorded (a build from before
    this change, a row written ahead by hand) or the ledger cannot be read.
    Never raises.
    """
    from forge.pipeline.fix_row_producer import source_build_id_from_correlation_id
    from forge.planning.reference_material import REFERENCE_MATERIAL_STAGE

    try:
        build_id = str(getattr(row, "build_id", "") or "")
        parent = source_build_id_from_correlation_id(
            str(getattr(row, "correlation_id", "") or "")
        )
        for candidate in (build_id, parent):
            if candidate:
                admitted = _admission_record(pool, str(candidate))
                if admitted is not None:
                    return admitted
        correlation_id = _planning_run_behind(pool, row)
        if correlation_id is None:
            return None
        run = _one_row(
            pool,
            "SELECT memory_project FROM planning_runs WHERE correlation_id = ?",
            (correlation_id,),
        )
        if run is None or not run[0]:
            return None
        found = _one_row(
            pool,
            "SELECT details_json FROM planning_run_events WHERE correlation_id = ? "
            "AND stage_label = ? AND status = 'recorded' ORDER BY id DESC LIMIT 1",
            (correlation_id, REFERENCE_MATERIAL_STAGE),
        )
        if found is None:
            return False
        record = (json.loads(found[0] or "{}") or {}).get("reference_material") or {}
        return bool(record.get("signed_off"))
    except Exception:  # noqa: BLE001 — a reader never stops a card
        return None


def read_after_deploy_check_skip(pool: Any, row: Any) -> AfterDeployCheckSkip | None:
    """Planning's record that it registered no after-deploy check, or ``None``.

    ``None`` when a check was registered, when there is no planning record
    to read, and when the record cannot be read at all; in each of the last
    two the reason is logged and the merge card is exactly what it was. The
    one reader both merge cards use. Never raises.
    """
    build_id = str(getattr(row, "build_id", "") or "")
    try:
        correlation_id = _planning_run_behind(pool, row)
        if correlation_id is None:
            return None
        raw = _read_after_deploy_check_event(pool, correlation_id)
        if raw is None:
            logger.info(
                "the after-deploy check: planning run %s (behind %s) has no "
                "record of the step, so the merge card says nothing about it",
                correlation_id,
                build_id,
            )
            return None
        details = json.loads(raw) if raw else {}
        if not isinstance(details, Mapping) or details.get("skipped") is not True:
            return None
        address = details.get("address")
        return AfterDeployCheckSkip(
            planning_run=correlation_id,
            reason=_plain_reason(details),
            reason_code=str(details.get("reason_code") or "") or None,
            feature_id=str(details.get("feature_id") or "") or None,
            address=dict(address) if isinstance(address, Mapping) else None,
        )
    except Exception as exc:  # noqa: BLE001 — a reader never stops a card
        logger.warning(
            "the after-deploy check: planning's record for %s could not be "
            "read (%s: %s) — the merge card says nothing about it",
            build_id,
            type(exc).__name__,
            exc,
        )
        return None


def after_deploy_check_skip_for(
    reader: Callable[[Any, Any], AfterDeployCheckSkip | None],
    pool: Any,
    build_id: str,
    row: Any = None,
) -> AfterDeployCheckSkip | None:
    """Ask ``reader`` about one build; any failure is logged and gives ``None``.

    Both merge cards call this, so a reader that falls over (or a build row
    that cannot be read) costs either card nothing but the one sentence.
    """
    try:
        if row is None:
            row = pool.get_build_row(build_id)
        if row is None:
            logger.info(
                "the after-deploy check: %s has no build row, so no planning "
                "record was read and the merge card says nothing about it",
                build_id,
            )
            return None
        skip = reader(pool, row)
    except Exception as exc:  # noqa: BLE001 — a reader never stops a card
        logger.warning(
            "the after-deploy check: planning's record for %s could not be "
            "read (%s: %s) — the merge card says nothing about it",
            build_id,
            type(exc).__name__,
            exc,
        )
        return None
    if skip is not None:
        logger.info(
            "the after-deploy check: planning run %s registered none for %s "
            "(reason code %s) — the merge card says so",
            skip.planning_run,
            build_id,
            skip.reason_code or "not recorded",
        )
    return skip


def card_line_about_the_supplied_plan(row: Any) -> str:
    """One sentence for a PREPARED build, or ``""`` (the card unchanged).

    4 October 2026 (project initialisation, Part 6). A feature planned
    elsewhere is built from the commit it was supplied at, and its recorded
    ``start_commit`` is that same commit, so the card's counts are the build's
    own changes and never the supplied spec and plan files. The card says
    where those came from. A build with no recorded ``source_commit`` — every
    factory-planned or hand-queued build — gets nothing, byte for byte.
    """
    sha = str(getattr(row, "source_commit", None) or "").strip()
    if not sha:
        return ""
    branch = str(getattr(row, "branch", None) or "").strip()
    where = f" on {branch}" if branch else ""
    return (
        f"The spec and plan were written elsewhere and supplied at "
        f"{sha[:12]}{where}; this card counts only what the build changed."
    )


def card_line_about_the_after_deploy_check(skip: AfterDeployCheckSkip | None) -> str:
    """The sentence both merge cards carry, or ``""`` (the card unchanged)."""
    return skip.sentence if skip is not None else ""


def card_line_about_the_preview(evidence: Any) -> str:
    """The one line a card with a review preview adds (web-readiness W7).

    Jarvis draws the buttons, the counts and the expiry times from the
    evidence itself; this line only says, in words, whether the preview is
    there to try, and when it is not, why and that Approve is not offered.
    """
    if getattr(evidence, "state", None) == "ready":
        return "Preview ready — see the buttons below."
    reason = str(getattr(evidence, "failure_reason", "") or "").strip().rstrip(".")
    return (
        f"Preview could not be prepared: {reason or 'no reason was given'}; "
        "Approve is not available."
    )


#: The card's line when a retained worktree is not the build's own (step 1).
RETENTION_MISMATCH_LINE: str = (
    "The worktree kept for this build did not match it, so it will be left "
    "alone after the merge."
)

#: The card's change summary when the change could not be read.
CHANGE_NOT_READ: str = "the change could not be read"

#: The card's line when the retained worktree's path could not be recorded.
RETENTION_NOT_RECORDED_LINE: str = (
    "The worktree kept for this build could not be recorded, so it will be "
    "left alone after the merge."
)

#: What the card's details say when the build listed no tasks.
TASK_LIST_NOT_AVAILABLE: str = "task list not available"


def approved_branch_of(event: Any) -> str | None:
    """The approved part's branch a finished build names, or ``None``.

    The runner attaches ``merge_branch`` beside the payload; the payload's own
    ``branch`` carries the same name on the wire. ``None`` for the feature's
    own ``autobuild/<FEAT>``, so every other build reads as before.
    """
    feature_id = str(getattr(event, "feature_id", "") or "")
    for named in (getattr(event, "merge_branch", None), getattr(event, "branch", None)):
        branch = str(named or "").strip()
        if branch and branch != default_merge_branch(feature_id):
            return branch
    return None


def card_line_about_tasks_not_included(not_included: Any) -> str:
    """The card's line naming the tasks the approved part leaves out."""
    if not isinstance(not_included, list):
        named = TASK_LIST_NOT_AVAILABLE
    else:
        parts = []
        for task in not_included:
            if not isinstance(task, Mapping):
                continue
            why = ": ".join(
                str(task.get(key))
                for key in ("status", "final_decision")
                if task.get(key)
            )
            parts.append(f"{task.get('id')} ({why})" if why else str(task.get("id")))
        named = ", ".join(parts) or "none listed"
    return f"Not included: {named}. Approving merges only the approved tasks."


def card_line_about_tasks_left_for_a_person(not_included: Any) -> str:
    """The card's line naming the tasks GuardKit set aside for a person, or "".

    A task set aside has status and final decision both ``deferred`` (26
    December 2026). Each is named by its id and, when the ledger gives one
    other than the id, its title.
    """
    if not isinstance(not_included, list):
        return ""
    named = [
        f"{task.get('id')} ({task.get('title')})"
        if task.get("title") and task.get("title") != task.get("id")
        else str(task.get("id"))
        for task in not_included
        if isinstance(task, Mapping)
        and task.get("status") == "deferred"
        and task.get("final_decision") == "deferred"
    ]
    if not named:
        return ""
    these, them = ("this task", "it") if len(named) == 1 else ("these tasks", "them")
    return (
        f"Left for a person: {', '.join(named)}. The build did not do {these}; "
        f"a person does {them} after the merge."
    )


class _RowWithBranch:
    """A build row read with the approved branch in place of its own column."""

    def __init__(self, row: Any, merge_branch: str) -> None:
        self._row = row
        self.merge_branch = merge_branch

    def __getattr__(self, name: str) -> Any:
        return getattr(self._row, name)


def read_the_change(
    config: Any, repo_key: str, base: str, head: str, feature_id: str
) -> dict[str, Any]:
    """The card's change details: what ``head`` changes from its merge base
    with ``base``, read where the repository lives (step 1, 24 October 2026).

    ``change_summary`` is git's diff stat, ``change_text`` the diff text cut
    at 120,000 characters. Never raises: a reading that fails, or one with no
    diff text in it, says :data:`CHANGE_NOT_READ` in ``change_summary`` and
    carries no text; "no files changed" is kept for a diff that is empty.
    """
    from forge.config.sandboxes import sandbox_for
    from forge.pipeline.branch_scope import (
        read_branch_scope,
        read_branch_scope_in_sandbox,
    )
    from forge.pipeline.merge_ready_checkpoint import parse_changed_files

    details: dict[str, Any] = {
        "change_basis": "merge-base",
        "change_summary": "",
        "change_text": "",
        "change_text_truncated": False,
    }
    try:
        sandbox = sandbox_for(config, repo_key)
        if sandbox is not None:
            reading = read_branch_scope_in_sandbox(
                sandbox=sandbox, repo=repo_key, base=base, head=head,
                feature_id=feature_id,
            )
        else:
            repo_root = config.planning.target_repo_paths.get(repo_key)
            reading = read_branch_scope(
                repo_root=Path(repo_root), base=base, head=head,
                feature_id=feature_id,
            )
        if reading.error or not reading.patch_read:
            logger.warning(
                "merge-offer: the change from %s to %s could not be read: %s",
                base,
                head,
                reading.error or "the reading carried no diff text",
            )
            details["change_summary"] = CHANGE_NOT_READ
            return details
        summary = reading.stat.strip()
        if not summary:
            lines = []
            for change in parse_changed_files(reading.name_status):
                old = str(getattr(change, "old_path", "") or "")
                path = str(getattr(change, "path", "") or "")
                moved = f"{old} -> {path}" if old and old != path else path
                lines.append(f"{getattr(change, 'status', '')} {moved}".strip())
            summary = "\n".join(lines)
        details["change_summary"] = summary or "no files changed"
        details["change_text"] = reading.patch
        details["change_text_truncated"] = reading.patch_truncated
    except Exception as exc:  # noqa: BLE001 — a reader never stops a card
        logger.warning(
            "merge-offer: the change from %s to %s could not be read (%s: %s)",
            base,
            head,
            type(exc).__name__,
            exc,
        )
        details["change_summary"] = CHANGE_NOT_READ
    return details


def run_the_scope_pass(
    *,
    config: Any,
    pool: Any,
    build_id: str,
    feature_id: str,
    row: Any,
) -> Any | None:
    """Read the finished branch and hold it against the plan.

    Returns the scope report, or ``None`` when the pass could not even be
    attempted — no repository path, say — which the card reads as "nobody
    counted" and says nothing about scope at all.

    Runs git, so it is called off the event loop. Never raises: every way
    this can fail is a sentence on the receipt, and none of them holds up a
    merge card.
    """
    from forge.config.sandboxes import sandbox_for
    from forge.pipeline.branch_scope import (
        read_branch_scope,
        read_branch_scope_in_sandbox,
    )
    from forge.pipeline.scope_report import (
        scope_of_the_build,
        unread_scope,
        write_scope_report,
    )

    repo_key = str(getattr(row, "repo", "") or "")
    repo_root_raw = config.planning.target_repo_paths.get(repo_key)
    if not repo_root_raw:
        logger.info(
            "the scope pass: %s has no entry in planning.target_repo_paths, "
            "so nothing was counted for %s and the card says nothing about "
            "scope",
            repo_key,
            build_id,
        )
        return None

    merge_branch = str(getattr(row, "merge_branch", None) or "").strip() or None
    head = branch_to_merge(feature_id, merge_branch)
    request, source, _why_not = request_behind_the_build(pool, row)

    # WHAT THE BRANCH IS HELD AGAINST (3 October 2026). The commit this build
    # started from, as the record has it, so the count is the build's own
    # files and nothing else. Against the literal 'main' the sandbox's clone
    # answered with its own local main, which nothing moves forward, and the
    # card for FEAT-651C counted 69 files, 40 of them an earlier cleanup.
    # Only when the record names no start does it fall back to 'main', and it
    # says so here and on the report.
    base: str | None = None
    try:
        point = pool.read_start_point(build_id)
        if getattr(point, "recorded", False):
            base = str(getattr(point, "start_commit", None) or "").strip() or None
    except Exception as exc:  # noqa: BLE001 — a reader never stops a card
        logger.warning(
            "the scope pass: the commit %s started from could not be read off "
            "the record (%s: %s)",
            build_id,
            type(exc).__name__,
            exc,
        )
    if base is None:
        base = MERGE_BASE_REF
        logger.info(
            "the scope pass: the record names no commit %s started from, so "
            "its branch is held against %s instead, which may count files "
            "that are not the build's own",
            build_id,
            MERGE_BASE_REF,
        )

    sandbox = sandbox_for(config, repo_key)
    try:
        if sandbox is not None:
            reading = read_branch_scope_in_sandbox(
                sandbox=sandbox,
                repo=repo_key,
                base=base,
                head=head,
                feature_id=feature_id,
            )
        else:
            reading = read_branch_scope(
                repo_root=Path(repo_root_raw),
                base=base,
                head=head,
                feature_id=feature_id,
            )
    except Exception as exc:  # noqa: BLE001 — a reader never stops a card
        report = unread_scope(
            f"what {head} changed against {base} could not be read "
            f"({type(exc).__name__}: {exc})"
        )
        report.compared_against = base
        write_scope_report(build_id, report, repo=repo_key)
        return report

    report = scope_of_the_build(
        reading=reading,
        request=request,
        request_source=source,
    )
    report.compared_against = base
    if report.read:
        from forge.pipeline.merge_ready_checkpoint import parse_changed_files

        report.changes = parse_changed_files(
            str(getattr(reading, "name_status", "") or "")
        )
    existing = list(report.files_that_already_existed)
    if report.read and existing:
        # Only now is it worth asking where this repository keeps its tests:
        # the answer only marks which of these files are tests. Asking for
        # every card would cost a second wait on the sandbox for a branch that
        # could not be read or only added files, and a sandbox that does not
        # answer logs an alarming sentence about the checks for no reason.
        from forge.pipeline.merge_ready_checkpoint import (
            files_that_already_existed,
            parse_changed_files,
        )

        declared = _test_paths_of(repo_root_raw, repo_key, sandbox)
        if declared is None:
            # The list itself is already complete; only WHICH of these are
            # tests by the repository's own settings is unknown, and the card
            # says so rather than waiting on it.
            report.test_files_checked = False
        else:
            existing = list(
                files_that_already_existed(
                    parse_changed_files(str(getattr(reading, "name_status", "") or "")),
                    declared,
                )
            )
            report.files_that_already_existed = existing
        # The same list the card names, said in the log as well, so an
        # operator reading the build's own record sees it without the card.
        logger.info(
            "the scope pass: %s changes %d file%s that already existed at %s: "
            "%s — its test result was measured with these changes",
            build_id,
            len(existing),
            "s" if len(existing) != 1 else "",
            base,
            ", ".join(item.path for item in existing),
        )
    written = write_scope_report(build_id, report, repo=repo_key)
    report.receipt_path = str(written) if written is not None else None
    return report


#: How long the scope pass waits to learn where a repository keeps its tests.
#: The answer only marks which files that already existed are tests, so a
#: card never waits longer than this for it (12 October 2026).
TEST_PATHS_DEADLINE_SECONDS: float = 10.0


def _test_paths_of(
    repo_root: Any, repo_key: str, sandbox: Any
) -> tuple[str, ...] | None:
    """Where this repository's tests live, for marking test files on the card.

    The same answer the repair card's test count uses: the paths the
    repository's own declared test command names, beside the plain default,
    read where the repository lives. ``None`` means it could not be learned —
    an error, or no answer within :data:`TEST_PATHS_DEADLINE_SECONDS`.

    WHY A DEADLINE. Reading the declaration reads a file (or asks a sandbox),
    and a read that never returns — a stalled mount, a pipe where the file
    should be — would otherwise hold up the merge card for good, because the
    card's own callers wait on the scope pass with no limit. The read runs on
    a daemon thread that is waited for only this long; a thread cannot be
    cancelled, so a stuck one is left behind, harmless, and the card goes out.
    """
    from forge.cli._serve_conductor import test_paths_for

    answer: list[tuple[str, ...]] = []
    failure: list[BaseException] = []

    def _read() -> None:
        try:
            answer.append(tuple(test_paths_for(repo_root, repo_key, sandbox=sandbox)))
        except BaseException as exc:  # noqa: BLE001 — reported below
            failure.append(exc)

    reader = threading.Thread(
        target=_read, name=f"scope-pass-test-paths-{repo_key}", daemon=True
    )
    reader.start()
    reader.join(TEST_PATHS_DEADLINE_SECONDS)
    if answer:
        return answer[0]
    if failure:
        logger.warning(
            "the scope pass: where %s keeps its tests could not be read "
            "(%s: %s) — the card says which files are tests could not be "
            "fully checked",
            repo_key,
            type(failure[0]).__name__,
            failure[0],
        )
    else:
        logger.warning(
            "the scope pass: where %s keeps its tests was not read within %s "
            "seconds — the card goes out now and says which files are tests "
            "could not be fully checked",
            repo_key,
            TEST_PATHS_DEADLINE_SECONDS,
        )
    return None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MergeOfferService:
    """Offers the [Merge & deploy] card after a clean routine build.

    Args:
        config: The validated ``ForgeConfig`` — reads
            ``merge_executor.enabled``, ``merge_executor.response_wait_seconds``
            and ``planning.target_repo_paths``.
        pool: The shared ``SqliteLifecyclePersistence`` facade (builds row
            re-read, offer latch probe + write).
        pipeline_publisher: The shared
            :class:`~forge.adapters.nats.pipeline_publisher.PipelinePublisher`
            (the ``build-paused`` mirror rides the existing publisher).
        raw_publish: ``async (subject, body_bytes)`` — the raw NATS publish
            for the AGENTS approval envelope (its subject is not in the
            pipeline family). Production binds the daemon's shared client's
            ``publish``.
        git_head: Injectable ``async (repo_root) -> sha | None`` seam;
            defaults to :func:`git_rev_parse_main`.
        finished_feature_reader: Injectable ``(build_id, feature_id) ->
            (record, code checks, why not, the code-checks summary was
            another feature's)`` seam, whose last value may be left off;
            defaults to :func:`read_what_was_checked`. It reads two records off
            disk, so it is called off the event loop, and anything it does —
            including raising — costs the card nothing but the sentences.
        scope_pass: Injectable ``(config, pool, build_id, feature_id, row) ->
            report | None`` seam; defaults to :func:`run_the_scope_pass`. It
            runs git, so it is called off the event loop.
        after_deploy_check_reader: Injectable ``(pool, row) ->
            AfterDeployCheckSkip | None`` seam; defaults to
            :func:`read_after_deploy_check_skip`. Anything it does, including
            raising, costs the card nothing but that one sentence.
        clock: Wall-clock seam for the stage row / paused_at stamps.
        review_preview: The review-preview service (web-readiness W7), or
            ``None``. Only a project it says is enabled gets a preview; every
            other offer is byte for byte what it was.
    """

    def __init__(
        self,
        *,
        config: Any,
        pool: Any,
        pipeline_publisher: Any,
        raw_publish: Callable[[str, bytes], Awaitable[Any]],
        git_head: Callable[[Path], Awaitable[str | None]] = git_rev_parse_main,
        finished_feature_reader: Callable[..., Any] = read_what_was_checked,
        scope_pass: Callable[..., Any] = run_the_scope_pass,
        git_surface: Callable[[str, Path], Any | None] | None = None,
        clock: Callable[[], datetime] = _utcnow,
        after_deploy_check_reader: Callable[
            [Any, Any], AfterDeployCheckSkip | None
        ] = read_after_deploy_check_skip,
        review_preview: Any | None = None,
        commit_reader: Callable[[str, Path], Any] | None = None,
        merge_check_rules: Any | None = None,
        expiry_sleep: Callable[[float], Awaitable[Any]] | None = asyncio.sleep,
    ) -> None:
        self._config = config
        self._pool = pool
        self._publisher = pipeline_publisher
        self._raw_publish = raw_publish
        self._git_head = git_head
        self._finished_feature_reader = finished_feature_reader
        self._scope_pass = scope_pass
        self._git_surface = git_surface
        self._clock = clock
        self._after_deploy_check_reader = after_deploy_check_reader
        self._review_preview = review_preview
        # ``(repo key, repo root) -> reader`` with ``read_file_at_commit``: the
        # commit-based reader the card's merge-check reading uses (15 October
        # 2026). ``None`` makes no reading, and the card is what it was.
        self._commit_reader = commit_reader
        # GuardKit's merge rules; ``None`` imports GuardKit's own at offer time.
        self._merge_check_rules = merge_check_rules
        # Builds whose offer is between its durable-record check and its
        # durable record (see :meth:`offer`), and builds whose preview is
        # being rebuilt (see :meth:`rebuild_preview`): one guard for both, so
        # an offer and a rebuild, or two rebuilds, never run for one build at
        # once.
        self._preparing: set[str] = set()
        # The prototype line of each offer being prepared, read once inside
        # the one-offer guard (17 October 2026); see :meth:`prototype_line`.
        self._prototype_lines: dict[str, str] = {}
        # Descriptions sent at once on a lease change, and rebuilds the sweep
        # started; held so they are not collected mid-flight.
        self._card_tasks: set[asyncio.Task[Any]] = set()
        # ONE TIMER PER READY PREVIEW (16 October 2026): at its expiry the
        # preview is ended, which describes its card at once, so a card never
        # shows Approve past its time while waiting for the five-minute sweep
        # (the sweep stays the safety net). ``None`` (tests) sets no timers.
        self._expiry_sleep = expiry_sleep
        self._expiry_timers: dict[str, asyncio.Task[Any]] = {}
        # KEEPING THE POSTED CARD TRUE (16 October 2026): told of every
        # committed change to a preview lease, so the card is described at
        # once. The five-minute sweep describes every card anyway.
        listen = getattr(review_preview, "set_card_listener", None)
        if callable(listen):
            listen(self._card_changed)
        # A FEATURE INSIDE A MISSION HAS NO CARD (missions design, 17 October
        # 2026, section 6): when it finishes cleanly it is merged into its
        # mission's branch by the merge press's own
        # ``MergeApprovalConsumer.land_mission_feature``, set here at boot
        # once the press exists. ``None`` lands nothing, and says so.
        self._mission_lander: Callable[..., Awaitable[Any]] | None = None

    def set_mission_lander(self, lander: Callable[..., Awaitable[Any]] | None) -> None:
        """What lands a clean mission feature on its mission's branch."""
        self._mission_lander = lander

    async def maybe_offer(self, event: Any) -> None:
        """The wireup's fire-and-forget hook — never raises past itself."""
        try:
            await self._maybe_offer(event)
        except Exception as exc:  # noqa: BLE001 — hook must never propagate
            logger.error(
                "merge-offer: offer pass raised (%s) for payload_type=%s — "
                "if the raise was mid-publish the card may be on the wire; "
                "the offer is NOT retried",
                exc,
                type(event).__name__,
            )

    async def _maybe_offer(self, event: Any) -> None:
        merge_cfg = getattr(self._config, "merge_executor", None)
        if merge_cfg is None or not merge_cfg.enabled:
            return
        if not isinstance(event, BuildCompletePayload):
            return

        # A FEATURE BUILT INSIDE A MISSION GETS NO CARD (missions design,
        # section 6). It is merged into its mission's branch, with no deploy,
        # by the press under the same per-repository lock an approved merge
        # takes; one that finished with failed tasks is given a FAILED landing
        # report instead, so its mission closes the attempt. A mission's own
        # merge build is never offered through here: finishing offers it.
        from forge.lifecycle.mission_builds import mission_of_build

        belongs = mission_of_build(self._pool, event.build_id)
        if belongs is not None:
            if not belongs.is_feature:
                return
            if self._mission_lander is None:
                logger.error(
                    "merge-offer: %s is a feature of mission %s, but nothing "
                    "here can land it on the mission's branch (the merge press "
                    "is not composed) — no card, and it does not land",
                    event.build_id,
                    belongs.mission_id,
                )
                return
            logger.info(
                "merge-offer: %s is a feature of mission %s — no card; it goes "
                "to the mission's branch",
                event.build_id,
                belongs.mission_id,
            )
            await self._mission_lander(event.build_id, tasks_failed=event.tasks_failed)
            return

        # THE APPROVED PART OF A FEATURE (step 1, 24 October 2026). A build
        # with a failed task used to get no card. When GuardKit named the
        # approved tasks' commit, the build finished on its own branch,
        # ``autobuild/<FEAT>-approved``, and the card offers exactly that
        # branch. The choice is recorded on the build row with the existing
        # writer and also handed to the offer itself, so a record that cannot
        # be written never sends the card back to ``autobuild/<FEAT>``.
        approved_branch = approved_branch_of(event)
        if approved_branch is not None:
            self._record_the_approved_branch(event.build_id, approved_branch)
        not_included = getattr(event, "tasks_not_included", None)

        # A RETAINED WORKTREE THAT IS NOT THE BUILD'S OWN is advice (step 1):
        # the card says so and the worktree is never used for cleanup.
        retained = getattr(event, "worktree_retention", None)
        retention_advice = ""
        if isinstance(retained, Mapping) and retained.get("ok"):
            path = str(retained.get("path") or "").strip()
            if (
                retained.get("build_id") != event.build_id
                or not path
                or Path(path).name != event.build_id
            ):
                logger.warning(
                    "merge-offer: %s — its retained worktree identity does not "
                    "bind the build id and path; the card is offered and the "
                    "worktree is left alone",
                    event.build_id,
                )
                retention_advice = RETENTION_MISMATCH_LINE
                retained = None
            elif not self._record_the_retained_worktree(event.build_id, path):
                retention_advice = RETENTION_NOT_RECORDED_LINE
                retained = None

        # THE SCOPE PASS (the planner fix, 2026-09-15). Read the finished
        # branch once, here, before the card is built: what it changed that
        # the plan did not name (facts, not verdicts: step 2, 26 October
        # 2026). It is a REPORT and never a refusal — anything it cannot
        # read is a sentence on its own receipt and the card simply says less.
        scope = await self._take_the_scope_pass(event, merge_branch=approved_branch)

        # WHAT WAS ACTUALLY CHECKED (parts 1, 2 and 3a, 2026-09-21). Beside
        # the scope pass, and on exactly the same terms: one reading, off the
        # event loop, that reports and never refuses. Its whole job is to
        # stop "nothing was reported" reading like "nothing was wrong".
        checked = await self._read_what_was_checked(event)

        # THE BUILD REVIEWER'S NOTES (29 October 2026): what each task's
        # final review left, shown as advice under the build, as the build
        # card shows the planner's notes. Off the event loop; a reader that
        # falls over leaves the card as it was.
        # Beside them in the same file, GuardKit's sentence about the changes
        # in the offered commit that no review read (5 December 2026), and its
        # sentence about what is not done (13 December 2026).
        try:
            unreviewed, review_notes, not_done = await asyncio.wait_for(
                asyncio.to_thread(
                    read_build_review_lines,
                    event.build_id,
                    event.feature_id,
                    repo=self._repo_of(event.build_id),
                ),
                timeout=FINISHED_FEATURE_READ_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 — a reader never stops a card
            logger.warning(
                "merge-offer: the build reviewer's notes for %s could not be "
                "read (%s: %s) — the card says nothing about them",
                event.build_id,
                type(exc).__name__,
                exc,
            )
            unreviewed, review_notes, not_done = "", "", ""

        # WHEN PLANNING REGISTERED NO AFTER-DEPLOY CHECK (4 October 2026).
        # One sentence, read from planning's own record of the step, and
        # nothing at all when a check was registered or nothing can be read.
        no_check = self._read_the_after_deploy_check(event)

        # A PREPARED feature (4 October 2026): one line naming the commit and
        # branch its spec and plan were supplied at. Read off the build row;
        # anything unreadable leaves the card exactly as it was.
        try:
            supplied = card_line_about_the_supplied_plan(
                self._pool.get_build_row(event.build_id)
            )
        except Exception as exc:  # noqa: BLE001 — a reader never stops a card
            logger.warning(
                "merge-offer: could not read whether %s was a prepared "
                "feature (%s: %s) — the card says nothing about it",
                event.build_id,
                type(exc).__name__,
                exc,
            )
            supplied = ""

        def _words(branch: str, merge_branch: str | None) -> str:
            from forge.cli._serve_gate_activation import (
                card_line_about_files_that_already_existed,
                card_line_about_scope,
            )

            # The card names the branch only when it is not the feature's own
            # (Part M, rule 55): a feature build's card reads exactly as before.
            named = (
                f"{event.feature_id} (branch {branch})"
                if merge_branch is not None
                else event.feature_id
            )
            # THE OPENING SENTENCE no longer says "clean" (21 September
            # 2026). It counted the build's own tasks and then the card went
            # on to say that not one of the feature's examples had been
            # checked, so "clean" was the least true word on it. What it
            # counts is unchanged; only the word is gone.
            opening = [
                f"{named} built — {event.tasks_completed} of "
                f"{event.tasks_total} tasks passed."
            ]
            in_scope = card_line_about_scope(scope)
            if in_scope:
                opening.append(in_scope)

            # ONE SENTENCE PER LINE for everything the finished-feature
            # reading adds, and a line of its own for the closing sentence.
            # Slack renders the breaks as breaks (they ride an inert
            # ``plain_text`` block and are never cut), and a person can find
            # the not-checked line and each "Asked / Answered" pair without
            # reading a paragraph.
            lines = [" ".join(opening)]
            # WHAT IS NOT DONE (13 December 2026): GuardKit's sentence about
            # faults in files the builder may not change, as written and
            # uncut, first after the opening: the request asked for something
            # this build could not do.
            if not_done:
                lines.append(not_done)
            # WHAT NO REVIEW READ (5 December 2026): GuardKit's sentence, as
            # written and uncut, on its own line straight after the opening.
            if unreviewed:
                lines.append(unreviewed)
            if approved_branch is not None:
                lines.append(card_line_about_tasks_not_included(not_included))
            # A TASK LEFT FOR A PERSON (26 December 2026), on any card.
            left_for_a_person = card_line_about_tasks_left_for_a_person(not_included)
            if left_for_a_person:
                lines.append(left_for_a_person)
            if retention_advice:
                lines.append(retention_advice)
            if supplied:
                lines.append(supplied)
            # BUILT FROM A SIGNED-OFF PROTOTYPE (17 October 2026): one line,
            # read at the build's start commit by :meth:`offer`, for a project
            # that declares ``reference.signed_off``; nothing otherwise.
            prototype = self.prototype_line(event.build_id)
            if prototype:
                lines.append(prototype)
            lines.extend(line for line in checked.lines if line)
            if review_notes:
                lines.append(review_notes)
            # FILES THAT ALREADY EXISTED (repair 2 part B, 12 October 2026),
            # straight after what was checked, because it says what that
            # result was measured with.
            already_there = card_line_about_files_that_already_existed(scope)
            if already_there:
                lines.append(already_there)
            about_the_check = card_line_about_the_after_deploy_check(no_check)
            if about_the_check:
                lines.append(about_the_check)
            lines.append(
                "Approve = merge into main, deploy to the sandbox and run the "
                "checks; the branch is kept either way. Reject = nothing "
                "changes."
            )
            # Each line one line, whatever it carried (review R7).
            from forge.pipeline.merge_check_reading import shown_sentence

            return "\n".join(shown_sentence(line) for line in lines)

        details: dict[str, Any] = {
            "tasks_completed": event.tasks_completed,
            "tasks_total": event.tasks_total,
            "tasks_not_included": (
                not_included
                if isinstance(not_included, list)
                else TASK_LIST_NOT_AVAILABLE
            ),
        }
        if isinstance(retained, Mapping) and retained.get("ok"):
            details["runner_worktree_retention"] = dict(retained)
        if scope is not None:
            details["scope_report"] = scope.to_dict()
        details[FINISHED_FEATURE_DETAILS_KEY] = dict(checked.details)

        await self.offer(
            build_id=event.build_id,
            feature_id=event.feature_id,
            card_words=_words,
            extra_details=details,
            merge_branch=approved_branch,
            changed_files=(
                getattr(scope, "changes", None)
                if scope is not None and getattr(scope, "read", False)
                else None
            ),
        )

    async def _read_what_was_checked(self, event: Any) -> WhatWasChecked:
        """Read the two exported records and put them into words.

        Off the event loop, because it touches disk. It never raises, never
        refuses a card and never delays one by more than the read itself: a
        reader that falls over says so on the card in the words reserved for
        exactly that — "Feature-check evidence unavailable" — and the card is
        offered anyway. A finished build always leaves one of these records
        behind, even when the project declares no check, so an absent record
        means something went wrong and the card has to say so rather than
        fall silent and read as clean.
        """
        reader = self._finished_feature_reader
        if reader is read_what_was_checked:
            # The build's own project's receipts (one sandbox per project).
            reader = functools.partial(
                read_what_was_checked, repo=self._repo_of(event.build_id)
            )
        try:
            read = await asyncio.wait_for(
                asyncio.to_thread(
                    reader,
                    event.build_id,
                    event.feature_id,
                ),
                timeout=FINISHED_FEATURE_READ_SECONDS,
            )
            # Three values or four: the fourth (the code-checks summary was
            # another feature's) was added on 21 September 2026 and a reader
            # put here by something else may still answer with three.
            values = list(read)
            values += [None] * max(0, 4 - len(values))
            record, code_checks, why_not, code_checks_for_another = values[:4]
        except TimeoutError:
            reason = (
                f"the records did not come back within "
                f"{int(FINISHED_FEATURE_READ_SECONDS)} seconds"
            )
            logger.warning(
                "the finished-feature reading: %s for %s — the card is "
                "offered anyway and says the evidence was unavailable",
                reason,
                event.build_id,
            )
            return WhatWasChecked(
                state="unavailable",
                lines=(f"{EVIDENCE_UNAVAILABLE} {reason}.",),
                details={"state": "unavailable", "reason": reason},
            )
        except Exception as exc:  # noqa: BLE001 — a reader never stops a card
            logger.warning(
                "the finished-feature reading: nothing could be read for %s "
                "(%s: %s) — the card says the evidence was unavailable",
                event.build_id,
                type(exc).__name__,
                exc,
            )
            reason = f"the records could not be read ({type(exc).__name__})"
            return WhatWasChecked(
                state="unavailable",
                lines=(f"{EVIDENCE_UNAVAILABLE} {reason}.",),
                details={"state": "unavailable", "reason": reason},
            )
        return what_was_checked(
            record, code_checks, why_not, code_checks_for_another
        )

    def _read_the_after_deploy_check(
        self, event: Any
    ) -> AfterDeployCheckSkip | None:
        """Planning's record that it registered no after-deploy check, or None.

        Never raises: a build row or record that cannot be read is logged and
        the card is exactly the card it was before this sentence existed.
        """
        return after_deploy_check_skip_for(
            self._after_deploy_check_reader, self._pool, event.build_id
        )

    def _repo_of(self, build_id: str) -> str | None:
        """The build's repository from its durable row, or ``None`` (its
        receipts are then read from the single root, as before)."""
        try:
            row = self._pool.get_build_row(build_id)
        except Exception:  # noqa: BLE001 — a reading never stops a card
            return None
        return getattr(row, "repo", None) if row is not None else None

    def _record_the_retained_worktree(self, build_id: str, path: str) -> bool:
        """Record the retained worktree's path; one retry, then advice.

        ``False`` when it could not be recorded: the card is offered and the
        worktree is left alone after the merge (step 1, 25 October 2026).
        """
        for attempt in (1, 2):
            try:
                self._pool.record_worktree_path(build_id, path)
                return True
            except Exception as exc:  # noqa: BLE001 — bookkeeping never ends a feature
                logger.warning(
                    "merge-offer: could not record the retained worktree of %s "
                    "(attempt %d: %s: %s)%s",
                    build_id,
                    attempt,
                    type(exc).__name__,
                    exc,
                    "" if attempt == 1 else " — it will be left alone",
                )
        return False

    def _record_the_approved_branch(self, build_id: str, branch: str) -> None:
        """Record the approved branch on the build row; one retry, then advice.

        The offer carries the branch itself either way, so a failed write is
        logged and changes nothing about which branch is offered or merged.
        """
        for attempt in (1, 2):
            try:
                self._pool.record_merge_branch(build_id, branch)
                return
            except Exception as exc:  # noqa: BLE001 — bookkeeping never ends a feature
                logger.warning(
                    "merge-offer: could not record %s as the merge branch of %s "
                    "(attempt %d: %s: %s)%s",
                    branch,
                    build_id,
                    attempt,
                    type(exc).__name__,
                    exc,
                    "" if attempt == 1 else " — the offer carries it instead",
                )

    async def _take_the_scope_pass(
        self, event: Any, *, merge_branch: str | None = None
    ) -> Any | None:
        """Run the scope pass off the event loop; ``None`` if nobody counted.

        Never raises and never delays the card by more than the reading
        itself: a scope line is worth having and no merge card has ever
        waited on one before, so every way this can go wrong ends in a logged
        sentence and a card that says nothing about scope.
        """
        try:
            row = self._pool.get_build_row(event.build_id)
            if row is None:
                return None
            if merge_branch is not None:
                row = _RowWithBranch(row, merge_branch)
            return await asyncio.to_thread(
                self._scope_pass,
                config=self._config,
                pool=self._pool,
                build_id=event.build_id,
                feature_id=event.feature_id,
                row=row,
            )
        except Exception as exc:  # noqa: BLE001 — a report never stops a card
            logger.warning(
                "the scope pass: nothing was counted for %s (%s: %s) — the "
                "merge card says nothing about scope",
                event.build_id,
                type(exc).__name__,
                exc,
            )
            return None

    async def _prepare_the_preview(
        self,
        *,
        row: Any,
        git: Any,
        build_id: str,
        feature_id: str,
        branch: str,
        candidate_sha: str,
        candidate_tree: str,
        expect_main_sha: str,
        target_branch: str,
        make_room: bool = False,
        target_read: TargetRead | None = None,
    ) -> tuple[Any, str | None] | None:
        """``(evidence or None, the commit it was joined onto)`` — or ``None``
        when the service raised and no card may be offered.

        ``(None, None)`` is a project without a preview: its card is today's.
        A preparation that fails comes back as failed evidence, and its card
        is offered with the reason and no Approve.
        """
        assert self._review_preview is not None
        try:
            if not await asyncio.to_thread(self._review_preview.enabled_for, row.repo):
                return None, None
            from forge.deploy.review_preview import PreviewRequest
            from forge.pipeline.merge_join import target_branch_now

            # THE PREVIEW IS JOINED ONTO WHAT THE PRESS WILL JOIN ONTO: the
            # recorded target branch, fetched afresh from the remote through
            # the same git surface and the same helper the merge press uses —
            # never the clone's local branch, which can lag the remote after
            # any other merge.
            # ``target_read`` is that very read when the offer already made it
            # for the card's pin (one read for both), whatever it found: a
            # read that failed is reported as that failure, never fetched
            # again. Only an offer that made no read lets the preview read.
            if target_read is not None:
                base: str | None = target_read.commit
                base_refusal: str | None = (
                    None if target_read.commit else target_read.refusal
                )
            else:
                start_point = self._pool.read_start_point(build_id)
                where = await target_branch_now(
                    git,
                    recorded_branch=(
                        getattr(start_point, "target_branch", None)
                        if getattr(start_point, "recorded", False)
                        else None
                    ),
                )
                base = where.commit if where.ok else None
                base_refusal = None if where.ok else where.refusal
            evidence = await self._review_preview.prepare(
                PreviewRequest(
                    project=row.repo,
                    feature_id=feature_id,
                    build_id=build_id,
                    branch=branch,
                    candidate_sha=candidate_sha,
                    candidate_tree=candidate_tree,
                    expect_main_sha=expect_main_sha,
                    target_branch=target_branch,
                    preview_base_sha=base,
                    preview_base_refusal=base_refusal,
                    make_room=make_room,
                )
            )
            return evidence, base
        except Exception as exc:  # noqa: BLE001 — refused before any write
            logger.error(
                "merge-offer: the review preview for %s raised (%s: %s) — "
                "no card is offered",
                build_id,
                type(exc).__name__,
                exc,
            )
            await self._release_the_preview(
                feature_id=feature_id,
                build_id=build_id,
                reason=f"the preview could not be prepared ({type(exc).__name__})",
            )
            return None

    async def _release_the_preview(
        self, *, feature_id: str, build_id: str, reason: str
    ) -> None:
        """Release this build's preview, best effort; a failure is logged."""
        if self._review_preview is None:
            return
        try:
            await self._review_preview.release(
                feature_id=feature_id, build_id=build_id, reason=reason
            )
        except Exception as exc:  # noqa: BLE001 — best effort
            logger.warning(
                "merge-offer: the preview for %s could not be released (%s: %s)",
                build_id,
                type(exc).__name__,
                exc,
            )

    async def _read_the_merge_check(
        self,
        *,
        row: Any,
        repo_root: Path,
        git: Any,
        build_id: str,
        candidate_sha: str,
        review_evidence: Any,
        preview_base_sha: str | None,
        changed_files: Sequence[Any] | None,
        target_read: TargetRead | None = None,
    ) -> dict[str, Any] | None:
        """The offer's ``merge_check_reading``, or ``None`` with no reader.

        Read where the merge will read it (review round 1, R3): the preview's
        base commit when there is a preview, else the recorded target branch
        fetched afresh with the merge press's own helper — never the clone's
        local branch. Never raises: a reading that cannot be made is a
        record that says why, and the card says so plainly.
        """
        if self._commit_reader is None:
            return None
        from forge.pipeline.merge_check_reading import (
            guardkit_rules,
            read_the_merge_check,
        )

        try:
            declared_at: str | None = None
            refusal: str | None = None
            if review_evidence is not None:
                declared_at = preview_base_sha
                if not declared_at:
                    # A preview with no base because the offer's shared read
                    # failed says THAT failure (Codex R2), not a vaguer one.
                    refusal = (
                        target_read.refusal
                        if target_read is not None and target_read.refusal
                        else "the preview names no commit it was joined onto"
                    )
            elif target_read is not None:
                # The offer's own read of the target, made for the card's pin,
                # whatever it found: a failed read is said, not fetched again.
                declared_at = target_read.commit
                refusal = (
                    None
                    if target_read.commit
                    else target_read.refusal or "the remote could not be read"
                )
            else:
                from forge.pipeline.merge_join import target_branch_now

                start_point = self._pool.read_start_point(build_id)
                where = await target_branch_now(
                    git,
                    recorded_branch=(
                        getattr(start_point, "target_branch", None)
                        if getattr(start_point, "recorded", False)
                        else None
                    ),
                )
                declared_at = where.commit if where.ok else None
                refusal = None if where.ok else where.refusal
            joined: str | None = None
            joined_expected = (
                review_evidence is not None
                and getattr(review_evidence, "state", None) == "ready"
            )
            if joined_expected:
                ask = getattr(self._review_preview, "joined_ref_for", None)
                joined = ask(review_evidence) if callable(ask) else None
            rules = (
                self._merge_check_rules
                if self._merge_check_rules is not None
                else guardkit_rules()
            )
            return await read_the_merge_check(
                reader=self._commit_reader(row.repo, repo_root),
                rules=rules,
                repo_path=str(repo_root),
                declared_at=declared_at,
                declared_at_refusal=refusal,
                candidate=candidate_sha,
                joined=joined,
                joined_expected=joined_expected,
                changes=changed_files,
            )
        except Exception as exc:  # noqa: BLE001 — a reading never stops a card
            logger.warning(
                "merge-offer: the merge-check reading for %s could not be made "
                "(%s: %s)",
                build_id,
                type(exc).__name__,
                exc,
            )
            return {
                "declared_at": None,
                "read": False,
                "reason": f"the reading could not be made ({type(exc).__name__})",
                "judge_files": [],
                "config_changed": False,
                "listing_unreadable": [],
            }

    def prototype_line(self, build_id: str) -> str:
        """The prototype line :meth:`offer` read for this build's card, for
        the card builders to place; ``""`` outside an offer or without one."""
        return self._prototype_lines.get(build_id, "")

    async def card_line_about_the_prototype(
        self, build_id: str, row: Any = None
    ) -> str:
        """The card's line naming the signed-off prototype version this build
        was made from, or ``""`` (17 October 2026, prototype-to-factory design
        2.6).

        Read at the build's START commit with the commit reader the
        merge-check reading uses, so a sign-off recorded during a build does
        not change its card. A project whose settings there declare no
        ``reference.signed_off`` gets nothing, and so does a build with no
        record. A declared record that cannot be read gives the plain "could
        not be read" line instead. When the start commit cannot be read at all
        (no reader wired, no recorded start or checkout, anything that
        raises), what was recorded at the start decides: declared → the "could
        not be read" line; undeclared → nothing; unknown → nothing and a
        warning.
        :meth:`offer` asks here once, inside its one-offer guard, and both
        merge cards' builders place the answer (:meth:`prototype_line`).
        Never raises.
        """
        from forge.planning.reference_material import (
            PROTOTYPE_NOT_READ_LINE,
            prototype_card_line_at_commit,
        )

        declared: bool | None = None
        try:
            if row is None:
                row = self._pool.get_build_row(build_id)
            if row is None:
                return ""
            # What was recorded at the start decides every read failure below
            # (Codex implementation review R4): declared → said, not declared
            # → nothing, unknown → nothing and a warning.
            declared = signed_off_declared_at_start(self._pool, row)
            if self._commit_reader is None:
                # No reader wired: decided by the start record too (Codex
                # implementation review R4, round 2).
                raise LookupError("no commit reader is wired for the card")
            repo_root = self._config.planning.target_repo_paths.get(row.repo)
            start_point = self._pool.read_start_point(build_id)
            commit = getattr(start_point, "start_commit", None)
            if not repo_root or not getattr(start_point, "recorded", False) or not commit:
                raise LookupError("the build has no recorded start commit or checkout")
            return await prototype_card_line_at_commit(
                self._commit_reader(row.repo, Path(repo_root)),
                repo_path=str(repo_root),
                commit=str(commit),
                declared_at_start=declared,
            )
        except Exception as exc:  # noqa: BLE001 — a reader never stops a card
            logger.warning(
                "merge-offer: could not read which signed-off prototype %s "
                "was built from (%s: %s) — %s",
                build_id,
                type(exc).__name__,
                exc,
                "the card says it could not be read"
                if declared
                else "the card says nothing about it",
            )
            return PROTOTYPE_NOT_READ_LINE if declared else ""

    async def offer(
        self,
        *,
        build_id: str,
        feature_id: str,
        card_words: Callable[[str, str | None], str],
        extra_details: Mapping[str, Any] | None = None,
        changed_files: Sequence[Any] | None = None,
        on_refusal: Callable[[str, bool], None] | None = None,
        merge_branch: str | None = None,
    ) -> bool:
        """:meth:`_offer`, with the project's own sandbox held up while it runs.

        One sandbox per project, stage S2 (design 2.3a): the offer reads main
        and the merge check through the project's sandbox and prepares its
        preview there, between the build's end and the card's row, when the
        ledger shows nothing else open. With no sandbox gate installed this is
        exactly :meth:`_offer`.
        """
        from forge.sandbox_gate.gate import SandboxNotReady, current_gate, using

        repo = None
        if current_gate() is not None:
            row = self._pool.get_build_row(build_id)
            repo = getattr(row, "repo", None) if row is not None else None
        try:
            async with using(repo, purpose=f"the merge offer for {build_id}"):
                return await self._offer(
                    build_id=build_id,
                    feature_id=feature_id,
                    card_words=card_words,
                    extra_details=extra_details,
                    changed_files=changed_files,
                    on_refusal=on_refusal,
                    merge_branch=merge_branch,
                )
        except SandboxNotReady as exc:
            # Refused before anything was written or asked of the sandbox
            # (Codex S2 implementation review 1, R3); it may pass by itself.
            logger.warning("merge-offer: no card for %s yet — %s", build_id, exc)
            if on_refusal is not None:
                try:
                    on_refusal(str(exc), True)
                except Exception:  # noqa: BLE001 — a listener never changes the answer
                    logger.warning("merge-offer: the refusal listener raised")
            return False

    async def _offer(
        self,
        *,
        build_id: str,
        feature_id: str,
        card_words: Callable[[str, str | None], str],
        extra_details: Mapping[str, Any] | None = None,
        changed_files: Sequence[Any] | None = None,
        on_refusal: Callable[[str, bool], None] | None = None,
        merge_branch: str | None = None,
    ) -> bool:
        """Latch the offer and put ONE merge card in front of the owner.

        This is the whole card — the durable row the merge press matches on,
        the approval request the press answers, and the ``build-paused``
        envelope jarvis renders — and it is the only place any of the three
        is built. Two callers reach it: the routine build's own hook
        (:meth:`maybe_offer`, whose words count the tasks that passed) and
        the fix journey's merge-ready checkpoint (whose words say what the
        checkpoint checked). They share this method precisely so the card the
        owner taps is always the card the merge press consumes; the fix
        journey's own card used to be built somewhere else, and the owner's
        merge word fell on the floor because nothing was listening for it
        (2026-09-09).

        Args:
            build_id: The build the card is for. The press reads it back out
                of the request id, so it is the join key of the whole press.
            feature_id: ``FEAT-XXXX`` — the approval subject and the card's
                synthetic join key are both built from it.
            card_words: ``(branch, merge_branch) -> str`` — the sentences on
                the face of the card. It is given the branch the merge word
                will merge and the row's own recorded branch (``None`` when
                the build never recorded one, which means the feature's own
                branch), so each caller can say what is true for it without
                either of them owning the card's plumbing.
            extra_details: Anything else this caller wants kept on the
                durable row and carried on the approval request. The press
                reads none of it; it is there so the record says who offered
                what.
            changed_files: The build's changes as its scope pass read them
                (``name_status``, parsed), held against the files that judge
                the merge; ``None`` when they could not be read.

        Returns:
            ``True`` when the offer was latched and the card publish was
            attempted — the state that must never be retried, whether or not
            the wire write itself raised. ``False`` when the offer refused
            before writing anything: the reason is always a logged sentence,
            and nothing reached the wire.

        ``on_refusal(sentence, may_pass)`` is told why, when given (missions,
        17 October 2026): ``may_pass`` is True for a refusal that can pass by
        itself (a commit that could not be read just now, an offer already
        being prepared, a preview service that raised), False for one that
        will not (the press switched off, no build row, an unknown
        repository). Every caller that passes nothing behaves as before.
        """

        def _refuse(sentence: str, *, may_pass: bool) -> bool:
            if on_refusal is not None:
                try:
                    on_refusal(sentence, may_pass)
                except Exception:  # noqa: BLE001 — a listener never changes the answer
                    logger.warning("merge-offer: the refusal listener raised")
            return False

        merge_cfg = getattr(self._config, "merge_executor", None)
        if merge_cfg is None or not merge_cfg.enabled:
            logger.info(
                "merge-offer: the merge press is switched off — no merge card "
                "is offered for %s",
                build_id,
            )
            return _refuse("the merge press is switched off", may_pass=False)

        # (a) Re-read the builds row — payload.repo is None BY DESIGN; the
        # durable row carries repo + correlation_id.
        row = self._pool.get_build_row(build_id)
        if row is None:
            logger.error(
                "merge-offer: no builds row for build_id=%s — cannot offer "
                "the merge card (the offer needs the row's repo and "
                "correlation_id)",
                build_id,
            )
            return _refuse("the build has no row on record", may_pass=False)
        repo_root_raw = self._config.planning.target_repo_paths.get(row.repo)
        if not repo_root_raw:
            logger.error(
                "merge-offer: repo %r (build_id=%s) has no entry in "
                "planning.target_repo_paths — cannot offer the merge card",
                row.repo,
                build_id,
            )
            return _refuse(
                f"the repository {row.repo} is not one this factory knows",
                may_pass=False,
            )
        repo_root = Path(repo_root_raw)
        if not row.correlation_id:
            logger.error(
                "merge-offer: builds row %s carries an EMPTY correlation_id — "
                "jarvis drops empty-correlation cards, so no offer is made",
                build_id,
            )
            return _refuse("the build has no correlation id", may_pass=False)

        # (b) Pin the RECORDED target branch and the exact offered candidate.
        # A branch handed in by the caller (the approved part, step 1) wins
        # over the row, so a record that could not be written changes nothing.
        merge_branch = (
            str(merge_branch or "").strip()
            or str(getattr(row, "merge_branch", None) or "").strip()
            or None
        )
        branch = branch_to_merge(feature_id, merge_branch)
        git = self._git_for(row, repo_root)
        # WHICH BRANCH OF THE REMOTE THIS WORK IS AIMED AT, off the build's own
        # row — the name written down when the work started, never one chosen
        # here (23 September 2026, carried from stage 4a's list). This used to
        # read the branch literally called ``main`` and make NO CARD when
        # there was none, so a project whose recorded branch is anything else
        # could never be offered a merge word at all.
        recorded_target = str(getattr(row, "target_branch", None) or "").strip()
        # THE PIN IS THE TARGET BRANCH AS FETCHED NOW (17 October 2026, the
        # missions trial): the recorded branch fetched afresh from the
        # project's recorded address through the press's own helper, the same
        # read the preview's base and the merge check use. It used to be the
        # clone's LOCAL branch, which nothing fetches: in a sandbox clone that
        # stayed at the clone's first commit, so every card pinned a commit
        # months old. A venue that cannot fetch, or a build with no recorded
        # start point, is read the way it always was.
        #
        # A FETCH THAT FAILS refuses the card only for a caller that retries
        # (it passed ``on_refusal``: the mission finisher). Every other caller
        # is offered its card exactly as before, pinned to the head reader's
        # answer, and its preview says the fetch failed: a routine build and
        # a fix journey are offered once and never again, so a refusal here
        # would leave the build with no card for good. A remote whose default
        # branch was renamed cannot clear by itself, so for the retrying
        # caller that refusal will not pass.
        fetched, fetch_refusal, fetched_it = await self._the_target_as_fetched(
            git, build_id
        )
        # The read, whatever it found, for the preview and the merge check;
        # ``None`` only when no read was made (a venue that cannot fetch, a
        # build with no recorded start point), and then they read themselves.
        target_read = (
            TargetRead(commit=fetched, refusal=None if fetched else fetch_refusal)
            if fetched_it
            else None
        )
        expect_main_sha: str | None = None
        if fetched_it and fetched is not None:
            expect_main_sha = fetched
        elif fetched_it and on_refusal is not None:
            logger.error(
                "merge-offer: the target branch of %s could not be fetched "
                "(%s) — an offer without a pin would not be honest; no card",
                build_id,
                fetch_refusal,
            )
            return _refuse(
                f"the target branch could not be fetched: {fetch_refusal}",
                may_pass=not _the_default_branch_was_renamed(fetch_refusal),
            )
        else:
            if fetched_it:
                logger.warning(
                    "merge-offer: the target branch of %s could not be fetched "
                    "(%s) — the card is pinned the way it always was",
                    build_id,
                    fetch_refusal,
                )
            expect_main_sha = await _ask_the_head_reader(
                self._git_head, repo_root, recorded_target or None
            )
        if expect_main_sha is None:
            logger.error(
                "merge-offer: could not read %s's sha in %s — an offer "
                "without a pin would not be honest; no card for %s",
                recorded_target or "main (nothing was recorded for this build)",
                repo_root,
                build_id,
            )
            return _refuse("the target branch's commit could not be read", may_pass=True)
        candidate_sha = await git.rev_parse(branch)
        candidate_tree = (
            await git.rev_parse(f"{candidate_sha}^{{tree}}")
            if candidate_sha
            else None
        )
        if not candidate_sha or not candidate_tree:
            logger.error(
                "merge-offer: could not pin the exact candidate %s for %s — "
                "no card is offered",
                branch,
                build_id,
            )
            return _refuse(f"the candidate {branch} could not be pinned", may_pass=True)

        # THE CANDIDATE IS THE BRANCH'S OWN COMMIT, pinned above. The retained
        # worktree is only for cleaning up after the merge, so one that does
        # not match is advice on the card and is never used for cleanup
        # (step 1, 24 October 2026).
        retained_identity: dict[str, Any] | None = None
        advice_lines: list[str] = []
        runner_identity = (extra_details or {}).get("runner_worktree_retention")
        worktree_path = str(getattr(row, "worktree_path", None) or "").strip()
        if isinstance(runner_identity, Mapping):
            inspected: Mapping[str, Any] = {}
            candidate_registration: list[Any] = []
            if worktree_path:
                inspected = await git.inspect_autobuild_worktree(
                    build_id, worktree_path
                )
                candidate_registration = [
                    item
                    for item in list(inspected.get("nested_registrations") or [])
                    if item.get("branch") == f"refs/heads/{branch}"
                    and item.get("head") == candidate_sha
                ]
            if inspected.get("ok") and len(candidate_registration) == 1:
                retained_identity = dict(inspected)
                retained_identity["cleanup_registrations"] = candidate_registration
            else:
                logger.warning(
                    "merge-offer: %s — the retained worktree (%s) does not carry "
                    "exactly one registered checkout of %s at %s (%s); the card "
                    "is offered and the worktree is left alone",
                    build_id,
                    worktree_path or "no recorded path",
                    branch,
                    candidate_sha,
                    inspected.get("detail"),
                )
                advice_lines.append(RETENTION_MISMATCH_LINE)
        # WHAT THE CARD WOULD MERGE (step 1, 24 October 2026): the change from
        # the merge base of the pinned target and the candidate, read where the
        # repository lives, for whoever answers the card.
        change = await asyncio.to_thread(
            read_the_change,
            self._config,
            row.repo,
            expect_main_sha,
            candidate_sha,
            feature_id,
        )
        if advice_lines:
            words_before_advice = card_words

            def card_words(branch: str, merge_branch: str | None) -> str:
                return "\n".join(
                    [words_before_advice(branch, merge_branch), *advice_lines]
                )


        # (c) DURABLE LATCH FIRST — probe, then write, BEFORE any wire.
        stages = self._pool.read_stages(build_id)
        if any(
            s.target_identifier == MERGE_OFFER_TARGET_IDENTIFIER for s in stages
        ):
            logger.info(
                "merge-offer: %s already has a merge card on record — not "
                "offering twice",
                build_id,
            )
            return _refuse("a merge card is already on record", may_pass=False)

        request_id = merge_request_id(build_id)
        subject = approval_subject_for(feature_id)
        details: dict[str, Any] = {
            "kind": "merge_deploy_offer",
            "build_id": build_id,
            "feature_id": feature_id,
            "repo": row.repo,
            "branch": branch,
            "merge_branch": merge_branch,
            "expect_main_sha": expect_main_sha,
            "candidate_identity_version": 1,
            "candidate_sha": candidate_sha,
            "candidate_tree": candidate_tree,
            **(
                {"worktree_retention": retained_identity}
                if retained_identity is not None
                else {}
            ),
            **dict(extra_details or {}),
            **change,
            "resume_options": ["approve", "reject"],
        }
        # A REVIEW PREVIEW (web-readiness W7, 12 October 2026), prepared after
        # the pins and before the latch, and only for a project whose deploy
        # profile switches one on. A preparation that fails still comes back
        # as evidence and the card is offered with its reason and no Approve;
        # only a service that raises leaves no card. Every other offer passes
        # straight by and is byte for byte what it was. Whether a project has
        # a preview is read from its deploy profile, which can mean a git or
        # sidecar read, so it is asked off the event loop.
        # ONE OFFER PER BUILD from here until its durable record is written
        # (review round 3 of the merge-check design, 15 October 2026). The
        # preview's preparation can take minutes and the merge-check reading
        # adds reads of its own, all before the latch: a second offer for the
        # same build in that window is refused as a duplicate, so a preview is
        # never prepared twice and a card never offered twice. Offers without
        # a preview are held the same way. Released in ``finally``.
        if build_id in self._preparing:
            logger.info(
                "merge-offer: an offer for %s is already being prepared — not "
                "offering twice",
                build_id,
            )
            return _refuse("an offer is already being prepared", may_pass=True)
        self._preparing.add(build_id)
        try:
            # The card's prototype line (17 October 2026), read inside the
            # guard so a second offer for the build reads nothing.
            self._prototype_lines[build_id] = await self.card_line_about_the_prototype(
                build_id, row
            )
            review_evidence: Any = None
            preview_base_sha: str | None = None
            if self._review_preview is not None:
                prepared = await self._prepare_the_preview(
                    row=row,
                    git=git,
                    build_id=build_id,
                    feature_id=feature_id,
                    branch=branch,
                    candidate_sha=candidate_sha,
                    candidate_tree=candidate_tree,
                    expect_main_sha=expect_main_sha,
                    target_branch=recorded_target or MERGE_BASE_REF,
                    # ONE READ OF THE TARGET for the pin and the preview's
                    # base, so the two can never disagree; a preview with no
                    # fetched tip reads it itself and reports why it failed.
                    target_read=target_read,
                )
                if prepared is None:
                    return _refuse("the preview could not be prepared", may_pass=True)
                review_evidence, preview_base_sha = prepared
                if review_evidence is not None:
                    details["review_evidence"] = review_evidence.model_dump(mode="json")
                    details["preview_tree"] = review_evidence.preview_tree
                    # Also on the record itself (nats-core's optional field);
                    # here beside preview_tree for the press and the receipts.
                    details["preview_base_sha"] = preview_base_sha
                    # THE CARD'S OWN SENTENCES (16 October 2026), so the card
                    # can be described again — kept true, rebuilt, replaced —
                    # long after this offer. Only a previewed offer stores
                    # them; every other offer's row is byte for byte today's.
                    from forge.pipeline.merge_card import CARD_WORDS_KEY

                    details[CARD_WORDS_KEY] = card_words(branch, merge_branch)
                    if changed_files is not None:
                        details["changed_files"] = [
                            {
                                "status": str(getattr(c, "status", "") or ""),
                                "path": str(getattr(c, "path", "") or ""),
                                "old_path": str(getattr(c, "old_path", "") or ""),
                            }
                            for c in changed_files
                        ]
            merge_check_reading = await self._read_the_merge_check(
                row=row,
                repo_root=repo_root,
                git=git,
                build_id=build_id,
                candidate_sha=candidate_sha,
                review_evidence=review_evidence,
                preview_base_sha=preview_base_sha,
                changed_files=changed_files,
                target_read=target_read,
            )
            if merge_check_reading is not None:
                details["merge_check_reading"] = merge_check_reading
            now = self._clock()
            record = {
                "request_id": request_id,
                "correlation_id": row.correlation_id,
                "approval_subject": subject,
                **details,
            }
            if review_evidence is not None and self._ledger() is not None:
                # A previewed card's offer row raises the card's revision
                # counter in the same transaction (16 October 2026).
                from forge.pipeline.merge_card import append_offer_row

                append_offer_row(
                    self._pool.connection, build_id=build_id, record=record, now=now
                )
            else:
                self._pool.record_stage(
                    StageLogEntry(
                        build_id=build_id,
                        stage_label=MERGE_OFFER_STAGE_LABEL,
                        target_kind="local_tool",
                        target_identifier=MERGE_OFFER_TARGET_IDENTIFIER,
                        status="GATED",
                        gate_mode="MANDATORY_HUMAN_APPROVAL",
                        started_at=now,
                        completed_at=now,
                        duration_secs=0.0,
                        details={MERGE_OFFER_DETAILS_KEY: record},
                    )
                )
        finally:
            self._preparing.discard(build_id)
            # Held only while the card's words are written; an early return
            # leaves nothing behind (coach's review, 17 October 2026).
            prototype_line = self._prototype_lines.pop(build_id, "")

        # (d) ONE publish attempt ever — dual envelope, approval FIRST.
        self._prototype_lines[build_id] = prototype_line
        try:
            rationale = card_words(branch, merge_branch)
        finally:
            self._prototype_lines.pop(build_id, None)
        from forge.pipeline.merge_check_reading import card_body, shown_sentence

        if review_evidence is not None:
            rationale = (
                f"{rationale}\n{shown_sentence(card_line_about_the_preview(review_evidence))}"
            )
        if merge_check_reading is not None:
            from forge.cli._serve_gate_activation import card_line_about_the_merge_check

            about_the_merge_check = card_line_about_the_merge_check(merge_check_reading)
            if about_the_merge_check:
                rationale = f"{rationale}\n{about_the_merge_check}"
        # THE LAST GUARD (review R7, 15 October 2026): nothing of Unicode
        # categories Cc, Cf, Zl or Zp is left on the card but its own line
        # breaks, whichever line a file name or a project's words reached.
        rationale = card_body(rationale)
        try:
            approval = ApprovalRequestPayload(
                request_id=request_id,
                agent_id=MERGE_AGENT_ID,
                action_description=rationale,
                risk_level="high",
                timeout_seconds=merge_cfg.response_wait_seconds,
                details=details,
            )
            envelope = MessageEnvelope(
                source_id=SOURCE_ID,
                event_type=EventType.APPROVAL_REQUEST,
                correlation_id=row.correlation_id,
                payload=approval.model_dump(mode="json"),
            )
            await self._raw_publish(
                subject, envelope.model_dump_json().encode("utf-8")
            )
            # A previewed card goes out as its own description (16 October
            # 2026): the same words, evidence and synthetic build id, plus the
            # ``merge_card`` block Jarvis keeps the posted card true by.
            described_card = (
                self._description_of(build_id) if review_evidence is not None else None
            )
            paused = described_card or BuildPausedPayload(
                feature_id=feature_id,
                # Deliberately NOT the real build_id: merge-{feature_id} is
                # the join key jarvis uses, and the synthetic id keeps
                # jarvis's terminal registry from refusing the tap.
                build_id=f"merge-{feature_id}",
                stage_label=MERGE_OFFER_STAGE_LABEL,
                gate_mode="MANDATORY_HUMAN_APPROVAL",
                coach_score=None,
                rationale=rationale,
                approval_subject=subject,
                paused_at=now.isoformat(),
                correlation_id=row.correlation_id,
                **(
                    {"review_evidence": review_evidence}
                    if review_evidence is not None
                    else {}
                ),
            )
            await self._publisher.publish_build_paused(paused)
        except Exception as exc:  # noqa: BLE001 — one attempt, honest terminal log
            logger.error(
                "merge-offer: publish attempt for %s raised (%s) — the card "
                "may be on the wire; the offer is latched and will NOT be "
                "retried (forge merge-deploy is the attended fallback)",
                build_id,
                exc,
            )
            # A preview is not left standing for a card that may never have
            # reached anyone. Approving a card that did get out is then
            # refused, because its preview's lease has ended.
            if review_evidence is not None:
                await self._release_the_preview(
                    feature_id=feature_id,
                    build_id=build_id,
                    reason="the merge card could not be published",
                )
        return True

    async def _the_target_as_fetched(
        self, git: Any, build_id: str
    ) -> tuple[str | None, str | None, bool]:
        """``(tip, refusal, fetched)``: the recorded target branch, fetched now.

        ``fetched`` is False when this venue cannot fetch or the build records
        no start point, and the caller reads the pin the old way. Never raises.
        """
        if not callable(getattr(git, "fetch_remote_start_point", None)):
            return None, None, False
        try:
            start_point = self._pool.read_start_point(build_id)
        except Exception:  # noqa: BLE001 — unreadable reads the old way
            return None, None, False
        if not getattr(start_point, "recorded", False):
            return None, None, False
        from forge.pipeline.merge_join import target_branch_now

        try:
            where = await target_branch_now(
                git, recorded_branch=getattr(start_point, "target_branch", None)
            )
        except Exception as exc:  # noqa: BLE001 — a refusal, never a crash
            return None, f"{type(exc).__name__}: {exc}", True
        if not where.ok:
            return None, str(where.refusal or "the remote could not be read"), True
        return str(where.commit), None, True

    def _git_for(self, row: Any, repo_root: Path) -> Any:
        """Where this repository's git happens, as the press's own
        ``git_surface_for`` answers it."""
        from forge.deploy.candidate_tree import InContainerCandidateGit

        # With no venue composed, this container's git, given the project's
        # recorded fetch address (Forge git hardening, 14 October 2026), as
        # the press's own git_surface_for does.
        addresses = getattr(self._config.planning, "fetch_addresses", None) or {}
        return (
            self._git_surface(row.repo, repo_root)
            if self._git_surface is not None
            else None
        ) or InContainerCandidateGit(
            repo_root, fetch_address=addresses.get(row.repo), repo=row.repo
        )

    # ------------------------------------------------------------------
    # Keeping the posted card true (previews design, 16 October 2026)
    # ------------------------------------------------------------------

    def _ledger(self) -> Any | None:
        """The ledger's writer connection, or None for a pool without one."""
        import sqlite3

        cx = getattr(self._pool, "connection", None)
        return cx if isinstance(cx, sqlite3.Connection) else None

    def _facts_of(self, build_id: str) -> Any | None:
        from forge.pipeline.merge_card import read_card_facts

        cx = self._ledger()
        if cx is None:
            return None
        return read_card_facts(
            cx,
            build_id,
            leases=self._review_preview,
            preparing=build_id in self._preparing,
            now=self._clock(),
        )

    def _description_of(self, build_id: str) -> Any | None:
        """The ``build-paused`` message describing this card now, or None."""
        from forge.pipeline.merge_card import build_paused_for

        try:
            facts = self._facts_of(build_id)
            return build_paused_for(facts) if facts is not None else None
        except Exception as exc:  # noqa: BLE001 — a description never stops a card
            logger.warning(
                "merge-card: %s could not be described (%s: %s)",
                build_id,
                type(exc).__name__,
                exc,
            )
            return None

    async def describe_card(self, build_id: str) -> bool:
        """Send this card's description once; True when one went out.

        Only a card from this release with a preview is described. Never
        raises: a description that fails is sent again by the next sweep.
        """
        paused = self._description_of(build_id)
        if paused is None:
            return False
        self._time_the_expiry(paused)
        try:
            await self._publisher.publish_build_paused(paused)
        except Exception as exc:  # noqa: BLE001 — the sweep sends it again
            logger.warning(
                "merge-card: the description of %s could not be sent (%s: %s); "
                "the next sweep sends it again",
                build_id,
                type(exc).__name__,
                exc,
            )
            return False
        return True

    def _start_card_task(self, coro: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        task = loop.create_task(coro)
        self._card_tasks.add(task)
        task.add_done_callback(self._card_tasks.discard)

    def _time_the_expiry(self, paused: Any) -> None:
        """For a card described as ready, end its preview when its time is up."""
        card = getattr(paused, "merge_card", None)
        evidence = getattr(paused, "review_evidence", None)
        end_run = getattr(self._review_preview, "end_run", None)
        if (
            self._expiry_sleep is None
            or card is None
            or evidence is None
            or card.status != "ready"
            or not callable(end_run)
        ):
            return
        run_id = str(evidence.run_id)
        if run_id in self._expiry_timers:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._end_at_expiry(run_id, evidence.app_expires_at))
        self._expiry_timers[run_id] = task
        task.add_done_callback(lambda _t, r=run_id: self._expiry_timers.pop(r, None))

    async def _end_at_expiry(self, run_id: str, expires_at: datetime) -> None:
        from forge.pipeline.merge_card import EXPIRED_REASON

        assert self._expiry_sleep is not None
        try:
            delay = (expires_at - self._clock()).total_seconds()
            await self._expiry_sleep(max(0.0, delay))
            # Only a preview still ready is ended; its card is then described
            # at once through the lease listener.
            await self._review_preview.end_run(run_id, reason=EXPIRED_REASON)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — the sweep is the safety net
            logger.warning(
                "merge-card: ending run %s at its expiry raised (%s: %s); the "
                "sweep ends it",
                run_id,
                type(exc).__name__,
                exc,
            )

    def _card_changed(self, build_id: str) -> None:
        """A lease of this build changed: describe its card at once."""
        self._start_card_task(self.describe_card(build_id))

    async def rebuild_preview(self, *, build_id: str) -> str:
        """Rebuild the preview for the same candidate (a Rebuild press).

        Returns a word for the log: ``rebuilt``, ``waiting``, ``decided``,
        ``capped``, ``still-running``, ``already-running`` and so on. Never
        raises. Whatever happens, the card is described afterwards, so a card
        Jarvis shows as "Rebuilding…" always goes back to the truth.
        """
        if self._review_preview is None:
            return "no-preview-service"
        # One offer or rebuild per build at a time (the "being prepared" set).
        if build_id in self._preparing:
            await self.describe_card(build_id)
            return "already-running"
        self._preparing.add(build_id)
        outcome = "raised"
        try:
            outcome = await self._rebuild(build_id)
        except Exception as exc:  # noqa: BLE001 — a press never kills the listener
            logger.error(
                "merge-card: rebuilding %s's preview raised (%s: %s)",
                build_id,
                type(exc).__name__,
                exc,
            )
        finally:
            self._preparing.discard(build_id)
        logger.info("merge-card: Rebuild preview for %s: %s", build_id, outcome)
        await self.describe_card(build_id)
        return outcome

    async def _rebuild(self, build_id: str) -> str:
        from forge.deploy.review_preview import is_slots_busy
        from forge.pipeline.merge_card import (
            REBUILD_CAP,
            REBUILD_WANTED_KEY,
            REBUILDS_KEY,
            append_amended_offer,
        )

        service = self._review_preview
        cx = self._ledger()
        facts = self._facts_of(build_id)
        if cx is None or facts is None:
            return "no-card"
        # (1) When it refuses.
        if facts.decision is not None:
            return "decided"
        offer = facts.offer
        if int(offer.get(REBUILDS_KEY) or 0) >= REBUILD_CAP:
            return "capped"
        named = facts.named_lease
        if named is not None and getattr(named, "state", None) == "ready":
            # Still running and named by the committed offer: nothing to do;
            # the next description shows the card as ready.
            return "still-running"
        row = self._pool.get_build_row(build_id)
        if row is None:
            return "no-build-row"
        repo_root_raw = self._config.planning.target_repo_paths.get(row.repo)
        if not repo_root_raw:
            return "no-repo-path"
        repo_root = Path(repo_root_raw)
        # The card now reads "Rebuilding the preview for the same build".
        await self.describe_card(build_id)
        has_room = getattr(service, "has_room", None)
        if callable(has_room) and not await has_room(
            row.repo, build_id=build_id, make_room=True
        ):
            self._want_a_slot(build_id, again=False)
            return "waiting"
        # (2) The candidate FROM THE OFFER ROW, never from the branch now.
        git = self._git_for(row, repo_root)
        candidate_sha = str(offer.get("candidate_sha") or "")
        recorded_target = str(getattr(row, "target_branch", None) or "").strip()
        # (3) Preparation, exactly as the first time.
        prepared = await self._prepare_the_preview(
            row=row,
            git=git,
            build_id=build_id,
            feature_id=str(offer.get("feature_id") or facts.feature_id),
            branch=str(offer.get("branch") or ""),
            candidate_sha=candidate_sha,
            candidate_tree=str(offer.get("candidate_tree") or ""),
            expect_main_sha=str(offer.get("expect_main_sha") or ""),
            target_branch=recorded_target or MERGE_BASE_REF,
            make_room=True,
        )
        if prepared is None:
            return "preparation-raised"
        evidence, base = prepared
        if evidence is None:
            return "preview-switched-off"
        if getattr(evidence, "state", None) == "failed" and is_slots_busy(
            getattr(evidence, "failure_reason", None)
        ):
            # Someone took the slot first: wait, and the sweep tries again.
            self._want_a_slot(build_id, again=True)
            return "waiting"
        # (4) The merge check, read against the new base: the last step that
        # waits on anything.
        reading = await self._read_the_merge_check(
            row=row,
            repo_root=repo_root,
            git=git,
            build_id=build_id,
            candidate_sha=candidate_sha,
            review_evidence=evidence,
            preview_base_sha=base,
            changed_files=_changes_of(offer),
        )

        # (5) Finishing, with nothing that waits in between.
        def amend(latest: dict[str, Any]) -> dict[str, Any]:
            latest["review_evidence"] = evidence.model_dump(mode="json")
            latest["preview_tree"] = evidence.preview_tree
            latest["preview_base_sha"] = base
            if reading is not None:
                latest["merge_check_reading"] = reading
            else:
                latest.pop("merge_check_reading", None)
            latest[REBUILDS_KEY] = int(latest.get(REBUILDS_KEY) or 0) + 1
            latest.pop(REBUILD_WANTED_KEY, None)
            return latest

        if append_amended_offer(cx, build_id=build_id, now=self._clock(), amend=amend):
            return "rebuilt"
        # A decision came first (Reject during the merge-check read): nothing
        # was written, and the new preview goes.
        release_run = getattr(service, "release_run", None)
        if callable(release_run):
            await release_run(
                run_id=str(getattr(evidence, "run_id", "") or ""),
                reason="the card was decided while its preview was being rebuilt",
            )
        return "decided"

    def _want_a_slot(self, build_id: str, *, again: bool) -> None:
        """Write on the offer that a rebuild waits for a slot (an amended row
        with ``rebuild_wanted_at``); the sweep tries again. Waiting does not
        count as a rebuild."""
        from forge.pipeline.merge_card import REBUILD_WANTED_KEY, append_amended_offer

        cx = self._ledger()
        facts = self._facts_of(build_id)
        if cx is None or facts is None:
            return
        if facts.offer.get(REBUILD_WANTED_KEY) and not again:
            return
        stamp = self._clock().isoformat()

        def amend(latest: dict[str, Any]) -> dict[str, Any]:
            latest[REBUILD_WANTED_KEY] = stamp
            return latest

        append_amended_offer(cx, build_id=build_id, now=self._clock(), amend=amend)

    async def sweep_cards(self, *, now: datetime | None = None) -> None:
        """The card side of the five-minute preview sweep. Never raises.

        1. A ready preview no committed offer names, with no preparation
           running here, is an unfinished rebuild (or first offer): it is
           ended, and its card shows "stopped" with Rebuild.
        2. A card waiting for a slot is rebuilt when one could be had.
        3. Every card unanswered, or decided in the last day, is described.
        """
        from forge.pipeline.merge_card import cards_to_describe

        cx = self._ledger()
        if cx is None or self._review_preview is None:
            return
        moment = now or self._clock()
        try:
            await self.end_unfinished_previews()
        except Exception:  # noqa: BLE001 — a sweep never raises
            logger.exception("merge-card: ending unfinished previews raised")
        try:
            await self._retry_waiting_rebuilds(moment)
        except Exception:  # noqa: BLE001
            logger.exception("merge-card: retrying waiting rebuilds raised")
        try:
            for build_id in cards_to_describe(cx, moment):
                await self.describe_card(build_id)
        except Exception:  # noqa: BLE001
            logger.exception("merge-card: describing the cards raised")

    async def on_boot(self) -> None:
        """At start-up, after the preview reconcile: the same as a sweep."""
        await self.sweep_cards()

    async def end_unfinished_previews(self) -> int:
        """End every ready preview that no committed offer names and that no
        preparation in this process is still working on. Returns how many."""
        from forge.lifecycle.card_revisions import latest_offer_details
        from forge.pipeline.merge_card import UNFINISHED_REBUILD_REASON

        service = self._review_preview
        cx = self._ledger()
        live = getattr(service, "live_leases", None)
        end_run = getattr(service, "end_run", None)
        if cx is None or not callable(live) or not callable(end_run):
            return 0
        ended = 0
        for lease in live():
            if lease.state != "ready" or lease.build_id in self._preparing:
                continue
            offer = latest_offer_details(cx, lease.build_id)
            evidence = (offer or {}).get("review_evidence")
            if isinstance(evidence, Mapping) and evidence.get("run_id") == lease.run_id:
                continue
            reason = (
                UNFINISHED_REBUILD_REASON
                if offer is not None
                else "its merge card was never offered"
            )
            if await end_run(lease.run_id, reason=reason):
                ended += 1
        return ended

    async def _retry_waiting_rebuilds(self, now: datetime) -> None:
        from forge.lifecycle.card_revisions import decision_on_record, latest_offer_details
        from forge.pipeline.merge_card import REBUILD_WANTED_KEY, cards_to_describe

        cx = self._ledger()
        has_room = getattr(self._review_preview, "has_room", None)
        if cx is None:
            return
        for build_id in cards_to_describe(cx, now):
            if build_id in self._preparing:
                continue
            offer = latest_offer_details(cx, build_id) or {}
            if not offer.get(REBUILD_WANTED_KEY):
                continue
            if decision_on_record(cx, build_id) is not None:
                continue
            if callable(has_room) and not await has_room(
                str(offer.get("repo") or ""), build_id=build_id, make_room=True
            ):
                continue
            self._start_card_task(self.rebuild_preview(build_id=build_id))


def _changes_of(offer: Mapping[str, Any]) -> list[Any] | None:
    """The build's changes as the offer kept them, or None."""
    from forge.pipeline.merge_ready_checkpoint import BranchFileChange

    raw = offer.get("changed_files")
    if not isinstance(raw, list):
        return None
    changes: list[Any] = []
    for item in raw:
        if isinstance(item, Mapping) and item.get("path"):
            changes.append(
                BranchFileChange(
                    status=str(item.get("status") or "M"),
                    path=str(item["path"]),
                    old_path=str(item.get("old_path") or ""),
                )
            )
    return changes
