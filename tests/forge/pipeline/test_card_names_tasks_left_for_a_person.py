"""The merge card names a task the build set aside for a person (26 December 2026).

GuardKit sets a hand-over task (one that needs a key, a device or a sign-in the
build is not given) aside before any work, and records it in the feature's
ledger with status ``deferred`` and final decision ``deferred``. Forge gathers
the tasks a build did not complete on every build; the card now names the ones
set aside, on a whole build and on a part offer alike.

Real paths throughout, as in ``test_step1_approved_part``: a real child process
stands in for GuardKit, the build's ledger is a real file, and the real runner,
completion translator and offer service are driven in turn. The list is never
made by hand.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from forge.lifecycle_bridge.translation import StreamEventTranslator, _extract_state
from forge.subagents import build_monitor as bm
from tests.forge.pipeline import test_step1_approved_part as step1
from tests.forge.pipeline.test_merge_executor import (  # noqa: F401 — fixtures
    BUILD_ID,
    FEATURE_ID,
    _ensure_build,
    config,
    pool,
    repo_root,
)

_no_monitor = step1._no_monitor

TITLE_B = "Run the live check with a real key"
TITLE_C = "Pair the device and sign in"


def _ledger(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    done = sum(task["status"] == "completed" for task in tasks)
    failed = sum(task["status"] == "failed" for task in tasks)
    return {"tasks": tasks, "execution": {"tasks_completed": done, "tasks_failed": failed}}


def _set_aside(task_id: str, title: str | None) -> dict[str, Any]:
    task: dict[str, Any] = {
        "id": task_id,
        "status": "deferred",
        "result": {"final_decision": "deferred", "total_turns": 0},
    }
    if title is not None:
        task["name"] = title
    return task


async def _card(
    tmp_path: Path,
    repo_root: Path,
    config: Any,
    pool: Any,
    monkeypatch: pytest.MonkeyPatch,
    tasks: list[dict[str, Any]],
    *,
    part_offer: bool = False,
) -> tuple[dict[str, Any], str]:
    """Run the build over a ledger holding ``tasks``; return its snapshot and card."""

    def _worktree(where: Path) -> Path:
        worktree = where / "wt"
        features = worktree / ".guardkit" / "features"
        features.mkdir(parents=True)
        (worktree / ".guardkit" / "autobuild-private").mkdir(parents=True)
        (features / f"{FEATURE_ID}.yaml").write_text(
            yaml.safe_dump(_ledger(tasks)), encoding="utf-8"
        )
        return worktree

    monkeypatch.setattr(step1, "_worktree_with_ledger", _worktree)
    if part_offer:
        task_a, _ = step1._task_b(repo_root)
        guardkit = step1._fake_guardkit(
            tmp_path, [step1._stop_line(approved_head=task_a)], exit_code=2
        )
    else:
        guardkit = step1._fake_guardkit(tmp_path, [], exit_code=0)
    snap = await step1._run(tmp_path, repo_root, guardkit)
    event = StreamEventTranslator()._build_complete(
        _extract_state({"async_tasks": {FEATURE_ID: snap}}, FEATURE_ID),
        f"corr-{BUILD_ID}",
    )
    _ensure_build(pool, build_id=BUILD_ID, feature_id=FEATURE_ID)
    service = step1._offer_service(config, pool)
    await service.maybe_offer(event)
    return snap, service.wire.cards[0]["payload"]["action_description"]  # type: ignore[attr-defined]


TASK_A = {"id": "TASK-A", "status": "completed", "name": "Add the notes page"}

#: The card's words for a whole build of one completed task, as read from the
#: code before this change.
CARD_TODAY = "\n".join(
    [
        f"{FEATURE_ID} built — 1 of 1 tasks passed.",
        "Feature-check evidence unavailable: nothing was exported for this build",
        "Approve = merge into main, deploy to the sandbox and run the checks; "
        "the branch is kept either way. Reject = nothing changes.",
    ]
)


class TestAWholeBuild:
    @pytest.mark.asyncio
    async def test_a_task_set_aside_is_named_with_its_title(
        self, tmp_path: Path, repo_root: Path, config: Any, pool: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        snap, card = await _card(
            tmp_path, repo_root, config, pool, monkeypatch,
            [TASK_A, _set_aside("TASK-B", TITLE_B)],
        )
        assert snap["tasks_not_included"] == [
            {"id": "TASK-B", "status": "deferred", "final_decision": "deferred", "title": TITLE_B}
        ]
        assert (
            f"Left for a person: TASK-B ({TITLE_B}). The build did not do this "
            "task; a person does it after the merge."
        ) in card.splitlines()
        assert "Not included:" not in card

    @pytest.mark.asyncio
    async def test_with_none_set_aside_the_card_is_as_today(
        self, tmp_path: Path, repo_root: Path, config: Any, pool: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, card = await _card(tmp_path, repo_root, config, pool, monkeypatch, [TASK_A])
        assert card == CARD_TODAY

    @pytest.mark.asyncio
    async def test_two_set_aside_use_the_plural_and_an_untitled_one_its_id(
        self, tmp_path: Path, repo_root: Path, config: Any, pool: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, card = await _card(
            tmp_path, repo_root, config, pool, monkeypatch,
            [TASK_A, _set_aside("TASK-B", TITLE_B), _set_aside("TASK-C", None)],
        )
        assert (
            f"Left for a person: TASK-B ({TITLE_B}), TASK-C. The build did not "
            "do these tasks; a person does them after the merge."
        ) in card.splitlines()


class TestAPartOffer:
    @pytest.mark.asyncio
    async def test_the_not_included_line_is_unchanged_and_the_new_line_follows(
        self, tmp_path: Path, repo_root: Path, config: Any, pool: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failed = {"id": "TASK-B", "status": "failed", "result": {"final_decision": "timeout"}}
        _, card = await _card(
            tmp_path, repo_root, config, pool, monkeypatch,
            [TASK_A, failed, _set_aside("TASK-C", TITLE_C)],
            part_offer=True,
        )
        lines = card.splitlines()
        not_included = (
            "Not included: TASK-B (failed: timeout), TASK-C (deferred: deferred). "
            "Approving merges only the approved tasks."
        )
        assert not_included in lines
        assert lines[lines.index(not_included) + 1] == (
            f"Left for a person: TASK-C ({TITLE_C}). The build did not do this "
            "task; a person does it after the merge."
        )


class TestTheBuildMonitor:
    def test_a_task_set_aside_is_finished_and_not_live(self, tmp_path: Path) -> None:
        features = tmp_path / ".guardkit" / "features"
        features.mkdir(parents=True)
        (features / f"{FEATURE_ID}.yaml").write_text(
            yaml.safe_dump(
                _ledger([TASK_A, _set_aside("TASK-B", TITLE_B), {"id": "TASK-C", "status": "pending"}])
            ),
            encoding="utf-8",
        )
        ledger = bm.read_feature_ledger(tmp_path, FEATURE_ID)
        assert ledger is not None
        assert ledger.is_terminal("TASK-B")
        assert ledger.live_task_ids() == ("TASK-C",)
