"""The build card's line when the plan names files the builder may not change (13 December 2026).

FEAT-52B0's plan put two saved files under ``fixtures/`` (declared read-only for the builder) in a
task's "Files to Modify"; the build spent two repairs on them and merged without them. The build card
now says so in one plain line, first, before any build time is spent. New files under a protected
folder give no line. Through the plan leg's real ``_finish_feature_plan`` and the build card's real
reader, with a stand-in git runner that answers the start commit's declaration and tree.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from forge.deploy.candidate_tree import FileAtCommit, TreeEntry, TreeListing
from forge.planning.read_only_plan import (
    PLAN_READ_ONLY_NOTE_KEY,
    card_line,
    plan_read_only_changes,
    protected_roots,
    read_only_files,
    read_only_line,
)

from .test_driver_target_terminal import (  # noqa: F401 — fixtures
    CID,
    RecordingGitRunner,
    _card_lines_of,
    _make_driver,
    _queue,
    _semantic_review_json,
    store,
)

CONFIG = (
    "memory:\n  project: scratch_project\n"
    "autobuild:\n  player:\n    protected_paths:\n      - fixtures/\n      - docs/design/contracts\n"
)
TREE = (
    "README.md",
    ".guardkit/config.yaml",
    "fixtures/signals/search-results.json",
    "fixtures/research/northwind-logistics/search-results.json",
    "docs/design/contracts/openapi.yaml",
    "src/app.ts",
)
TASK_52B0 = """# TASK-OSVC-004: documented-shape fixtures

## Files to Create

- `fixtures/providers/parallel-search.json`

## Files to Modify

- `fixtures/signals/search-results.json`
- `fixtures/research/northwind-logistics/search-results.json` (the note only)
- `src/app.ts`

## Acceptance Criteria

- the note is changed
"""
TASK_NEW_ONLY = """# TASK-OSVC-001

## Files to Create

- `fixtures/providers/adzuna.json`

## Files to Modify

- `src/app.ts`
"""
GUIDE_NOT_PLANNED = """# Implementation guide

Not planned: the request's AC-6 asks for a changed note in `fixtures/signals/search-results.json`, which
the project declares read-only for the builder.
"""
READ_ONLY = read_only_files(TREE, protected_roots(CONFIG))
LINE_52B0 = (
    "The plan asks the builder to change files the project declares read-only: "
    "fixtures/signals/search-results.json, fixtures/research/northwind-logistics/search-results.json "
    "(TASK-OSVC-004). The builder cannot change them, so that part of the request will not be done."
)


def test_the_read_only_files_are_the_existing_files_under_the_declared_paths() -> None:
    assert protected_roots(CONFIG) == ("fixtures", "docs/design/contracts")
    assert READ_ONLY == {
        "fixtures/signals/search-results.json",
        "fixtures/research/northwind-logistics/search-results.json",
        "docs/design/contracts/openapi.yaml",
    }
    assert protected_roots("memory:\n  project: x\n") == ()
    assert protected_roots(": not yaml [") == ()


def test_the_feat_52b0_plan_gives_the_line_naming_both_files_and_the_task() -> None:
    planned, not_planned = plan_read_only_changes(
        {"tasks/backlog/x/TASK-OSVC-004-fixtures.md": TASK_52B0,
         "tasks/backlog/x/TASK-OSVC-001-search.md": TASK_NEW_ONLY}, READ_ONLY)
    assert planned == {"TASK-OSVC-004": ["fixtures/signals/search-results.json",
                                         "fixtures/research/northwind-logistics/search-results.json"]}
    assert not_planned == []
    assert card_line(planned, not_planned) == LINE_52B0


def test_new_files_under_a_protected_folder_give_no_line() -> None:
    assert plan_read_only_changes({"tasks/backlog/x/TASK-OSVC-001-search.md": TASK_NEW_ONLY}, READ_ONLY) == ({}, [])
    assert card_line({}, []) is None


def test_a_not_planned_line_gives_the_left_out_sentence() -> None:
    planned, not_planned = plan_read_only_changes(
        {"tasks/backlog/x/IMPLEMENTATION-GUIDE.md": GUIDE_NOT_PLANNED,
         "tasks/backlog/x/TASK-OSVC-001-search.md": TASK_NEW_ONLY}, READ_ONLY)
    assert planned == {} and not_planned == ["fixtures/signals/search-results.json"]
    assert card_line(planned, not_planned) == (
        "The plan leaves out a change the request asks for to files the project declares read-only, "
        "which the builder cannot change: fixtures/signals/search-results.json. That part of the request "
        "will not be done."
    )


def test_a_file_both_planned_and_declined_is_said_once() -> None:
    planned, not_planned = plan_read_only_changes(
        {"tasks/TASK-OSVC-004.md": TASK_52B0, "tasks/IMPLEMENTATION-GUIDE.md": GUIDE_NOT_PLANNED}, READ_ONLY)
    assert card_line(planned, not_planned) == LINE_52B0


class _Runner:
    def __init__(self, config: str | None = CONFIG, tree: Any = TREE, refuse_tree: bool = False) -> None:
        self.config, self.tree, self.refuse_tree = config, tree, refuse_tree
        self.reads: list[tuple[str, str, str]] = []

    async def read_file_at_commit(self, repo_path: str, commit: str, file_path: str) -> Any:
        self.reads.append((repo_path, commit, file_path))
        if self.config is None:
            return FileAtCommit(found=False)
        return FileAtCommit(content=self.config, found=True)

    async def list_tree_at_commit(self, repo_path: str, commit: str) -> Any:
        if self.refuse_tree:
            return TreeListing(refusal="the commit is not in this copy")
        return TreeListing(entries=tuple(TreeEntry(path=p, mode="100644", kind="blob", object="0" * 40)
                                         for p in self.tree))


@pytest.mark.asyncio
async def test_the_line_is_read_at_the_start_commit_and_never_raises() -> None:
    runner = _Runner()
    plan = {"tasks/TASK-OSVC-004.md": TASK_52B0}
    assert await read_only_line(runner, "/repo", "abc123", plan) == LINE_52B0
    assert runner.reads == [("/repo", "abc123", ".guardkit/config.yaml")]
    assert await read_only_line(_Runner(config=None), "/repo", "abc123", plan) is None
    assert await read_only_line(_Runner(refuse_tree=True), "/repo", "abc123", plan) is None
    assert await read_only_line(runner, None, "abc123", plan) is None
    assert await read_only_line(runner, "/repo", None, plan) is None
    assert await read_only_line(SimpleNamespace(), "/repo", "abc123", plan) is None


class _ProtectedRunner(RecordingGitRunner):
    """The plan leg's stand-in runner, for a project that declares ``fixtures`` read-only."""

    def __init__(self) -> None:
        super().__init__(declaration=CONFIG)

    async def list_tree_at_commit(self, repo_path: str, commit: str) -> Any:
        return TreeListing(entries=tuple(TreeEntry(path=p, mode="100644", kind="blob", object="0" * 40)
                                         for p in TREE))


@pytest.mark.asyncio
@pytest.mark.parametrize("names_a_read_only_file", [True, False])
async def test_the_build_card_shows_the_line_first(store, names_a_read_only_file: bool) -> None:  # noqa: F811
    _queue(store)
    files = {"features/x/FEAT-X.yaml": "id: FEAT-X\n",
             "tasks/backlog/x/TASK-OSVC-004-fixtures.md": TASK_52B0 if names_a_read_only_file else TASK_NEW_ONLY}
    advice = [{"rule": "missing_prerequisite", "text": "Missing prerequisite: none yet"}]

    async def _the_specialist(**kwargs: Any) -> Any:
        return SimpleNamespace(
            outcome=SimpleNamespace(value="completed"),
            role_output={"files": dict(files), "semantic_review.json": _semantic_review_json(files),
                         "validation.json": json.dumps({"accepted": True, "errors": [], "plan_advice": advice})},
            reason=None,
        )

    runner = _ProtectedRunner()
    h = _make_driver(store, plan_dispatch=_the_specialist, git_runner=runner)
    await h.driver.drive(CID)

    plan = [json.loads(e["details_json"]) for e in store.list_events(CID)
            if e["stage_label"] == "feature-plan" and e["status"] == "approved"]
    assert plan, "the plan was recorded: the line refuses nothing"
    line = _card_lines_of(store)
    if names_a_read_only_file:
        assert plan[-1][PLAN_READ_ONLY_NOTE_KEY] == LINE_52B0
        assert line.startswith(LINE_52B0 + " ")
        assert "The planner's notes for you: Missing prerequisite" in line
        assert any(read[2] == ".guardkit/config.yaml" and read[1] == runner.start_commit
                   for read in runner.declaration_reads)
    else:
        assert PLAN_READ_ONLY_NOTE_KEY not in plan[-1]
        assert "read-only" not in line
