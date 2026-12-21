"""Task ids taken from the feature's own id (21 December 2026).

The plan writer chose task names itself and, twice, used the code of an earlier
feature named in the request, so a new plan carried another feature's task ids
and the build's lookups (by id) could read the earlier feature's task. The plan
leg now sets every task id of a new plan to ``TASK-<feature code>-NNN`` in the
files that planning run wrote, before they are committed, and leaves the plan
exactly as written (with a line for the build card) when the result would not
hold together. All names here are invented.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from forge.planning.own_task_ids import PLAN_TASK_IDS_NOTE_KEY, own_task_ids

from .test_driver_target_terminal import (  # noqa: F401 — fixtures
    CID,
    RecordingGitRunner,
    _card_lines_of,
    _make_driver,
    _queue,
    _semantic_review_json,
    store,
)

FEATURE = "FEAT-AB12"
PLAN = f".guardkit/features/{FEATURE}.yaml"
FOLDER = "tasks/backlog/widget-totals"


def _plan_files(feature: str, ids: list[str], *, folder: str = FOLDER) -> dict[str, str]:
    """A plan of ``ids`` in the shape the planning seat writes: the plan file
    (paths, a dependency, waves), one task file per id, a guide and a README
    that cite them, and the seat's own pass-bar file for the first task."""
    tasks = []
    for n, task_id in enumerate(ids):
        entry = f"- id: {task_id}\n  name: part {n + 1}\n  file_path: \"{folder}/{task_id}-part-{n + 1}.md\"\n"
        if n:
            entry += f"  dependencies:\n  - {ids[n - 1]}\n"
        tasks.append(entry)
    waves = "".join(f"  - - {task_id}\n" for task_id in ids)
    files = {
        f".guardkit/features/{feature}.yaml": (
            f"# the plan\nid: {feature}\nname: Widget totals\ntasks:\n"
            + "".join(tasks)
            + "orchestration:\n  parallel_groups:\n"
            + waves
        ),
        f"{folder}/IMPLEMENTATION-GUIDE.md": "# Guide\n\n"
        + "".join(f"- {task_id}: part\n" for task_id in ids),
        f"{folder}/README.md": f"Start with {ids[0]}.\n",
        f"qa/pass-bar-{ids[0]}.yaml": f"task_id: {ids[0]}\ncriteria:\n- scenario_ref: AC-{ids[0]}-001\n",
    }
    for n, task_id in enumerate(ids):
        deps = f"dependencies: [{ids[n - 1]}]\n" if n else "dependencies: []\n"
        files[f"{folder}/{task_id}-part-{n + 1}.md"] = (
            f"---\nid: {task_id}\nfeature_id: {feature}\n{deps}---\n# {task_id}: part {n + 1}\n"
        )
    return files


def _ids_and_refs(files: dict[str, str], feature: str) -> dict[str, Any]:
    plan = yaml.safe_load(files[f".guardkit/features/{feature}.yaml"])
    return {
        "ids": [t["id"] for t in plan["tasks"]],
        "paths": [t["file_path"] for t in plan["tasks"]],
        "deps": [t.get("dependencies") for t in plan["tasks"]],
        "waves": plan["orchestration"]["parallel_groups"],
    }


# ---------------------------------------------------------------------------
# The step itself
# ---------------------------------------------------------------------------


def test_a_plan_already_in_form_comes_back_byte_for_byte() -> None:
    files = _plan_files(FEATURE, ["TASK-AB12-001", "TASK-AB12-002", "TASK-AB12-004"])
    result = own_task_ids(files, FEATURE)
    assert result.files == files
    assert all(result.files[k] is files[k] for k in files)
    assert result.renamed == {} and result.left_because is None
    assert result.card_line() is None
    assert result.log_text() == "already in the feature's own form"


@pytest.mark.parametrize(
    "ids",
    [
        pytest.param(["TASK-CD34-001", "TASK-CD34-002", "TASK-CD34-003"], id="another-features-code"),
        pytest.param(["TASK-WIDGET-001", "TASK-WIDGET-002"], id="word-prefix"),
        pytest.param(["TASK-CD34-FIX-001", "TASK-CD34-FIX-002"], id="extra-part"),
    ],
)
def test_every_id_takes_the_features_own_code_and_every_reference_follows(ids: list[str]) -> None:
    files = _plan_files(FEATURE, ids)
    result = own_task_ids(files, FEATURE)
    wanted = [f"TASK-AB12-{n:03d}" for n in range(1, len(ids) + 1)]

    assert result.left_because is None
    assert result.renamed == dict(zip(ids, wanted))
    assert result.files == _plan_files(FEATURE, wanted)
    refs = _ids_and_refs(result.files, FEATURE)
    assert refs["ids"] == wanted
    assert all(path in result.files for path in refs["paths"])
    assert refs["deps"] == [None] + [[w] for w in wanted[:-1]]
    assert refs["waves"] == [[w] for w in wanted]
    for old in ids:
        assert not any(old in path or old in text for path, text in result.files.items())
    assert result.log_text().startswith(f"{len(ids)} renamed to the feature's own code (")


def test_a_path_that_is_not_a_task_file_is_renamed_too() -> None:
    files = _plan_files(FEATURE, ["TASK-CD34-001"])
    result = own_task_ids(files, FEATURE)
    assert "qa/pass-bar-TASK-CD34-001.yaml" not in result.files
    assert result.files["qa/pass-bar-TASK-AB12-001.yaml"] == (
        "task_id: TASK-AB12-001\ncriteria:\n- scenario_ref: AC-TASK-AB12-001-001\n"
    )


def test_undeclared_ids_and_longer_tokens_are_left_exactly_as_they_were() -> None:
    files = _plan_files(FEATURE, ["TASK-CD34-001", "TASK-CD34-002"])
    untouched = (
        "Earlier work: TASK-CD34-009 and TASK-EF56-001 (another feature).\n"
        "Not ours: TASK-CD34-0010, XTASK-CD34-001, TASK-CD34-001A, TASK-CD34-0012x.\n"
    )
    guide = f"{FOLDER}/IMPLEMENTATION-GUIDE.md"
    files[guide] += untouched + (
        "Ours: TASK-CD34-001, `TASK-CD34-002-part-2.md`, _TASK-CD34-002 in italics_, "
        "__TASK-CD34-001__.\n"
    )
    result = own_task_ids(files, FEATURE)
    text = result.files[guide]
    assert untouched in text
    assert text.endswith(
        "Ours: TASK-AB12-001, `TASK-AB12-002-part-2.md`, _TASK-AB12-002 in italics_, "
        "__TASK-AB12-001__.\n"
    )


def test_ids_are_replaced_in_one_pass_so_no_id_is_replaced_twice() -> None:
    # The second task already has the feature's code but the wrong number:
    # renumbering swaps names, and a sequential replace would merge them.
    files = _plan_files(FEATURE, ["TASK-AB12-002", "TASK-CD34-001"])
    result = own_task_ids(files, FEATURE)
    assert result.renamed == {"TASK-AB12-002": "TASK-AB12-001", "TASK-CD34-001": "TASK-AB12-002"}
    assert result.files == _plan_files(FEATURE, ["TASK-AB12-001", "TASK-AB12-002"])


def _two_tasks_one_id() -> dict[str, str]:
    files = _plan_files(FEATURE, ["TASK-CD34-001", "TASK-CD34-002"])
    files[PLAN] = files[PLAN].replace("- id: TASK-CD34-002", "- id: TASK-CD34-001")
    return files


@pytest.mark.parametrize(
    ("files", "feature", "reason"),
    [
        pytest.param(_two_tasks_one_id(), FEATURE, "its plan file gives two tasks the same id", id="duplicate-ids"),
        pytest.param(_plan_files("FEAT-ZZ99", ["TASK-CD34-001"]), FEATURE,
                     f"its plan file {PLAN} is not among the files written", id="no-plan-file"),
        pytest.param({PLAN: "tasks: [unclosed\n"}, FEATURE, "its plan file does not parse", id="unreadable"),
        pytest.param({PLAN: "id: FEAT-AB12\ntasks: []\n"}, FEATURE, "its plan file lists no tasks", id="no-tasks"),
        pytest.param({**_plan_files(FEATURE, ["TASK-CD34-001"]), f"{FOLDER}/TASK-AB12-001-part-1.md": "x"},
                     FEATURE, f"two of its files would both be called {FOLDER}/TASK-AB12-001-part-1.md",
                     id="name-collision"),
        pytest.param(_plan_files(FEATURE, ["TASK-CD34-001"]), "not-a-feature-id",
                     "the feature id 'not-a-feature-id' has no code to name tasks by", id="bad-feature-id"),
    ],
)
def test_a_plan_that_cannot_be_renamed_is_left_exactly_as_written_with_its_reason(
    files: dict[str, str], feature: str, reason: str
) -> None:
    before = dict(files)
    result = own_task_ids(files, feature)
    assert result.files == before
    assert result.renamed == {}
    assert result.left_because == reason
    assert result.log_text() == f"left as written because {reason}"
    assert result.card_line() == (
        f"The plan's task names were left as the planner wrote them, because {reason}, "
        "so they may share names with another feature's tasks."
    )
    assert result.rewrite("TASK-CD34-001") == "TASK-CD34-001"


# ---------------------------------------------------------------------------
# Through the plan leg: what is committed, the advice line, the card
# ---------------------------------------------------------------------------


def _reply(files: dict[str, str], advice: list[str]) -> Any:
    return SimpleNamespace(
        outcome=SimpleNamespace(value="completed"),
        role_output={
            "files": dict(files),
            "semantic_review.json": _semantic_review_json(files),
            "validation.json": json.dumps(
                {
                    "accepted": True,
                    "errors": [],
                    "plan_advice": [{"rule": "missing_prerequisite", "text": t} for t in advice],
                }
            ),
        },
        reason=None,
    )


def _plan_write(runner: RecordingGitRunner, feature: str) -> dict[str, str]:
    writes = [c["files"] for c in runner.tree_calls if f".guardkit/features/{feature}.yaml" in c["files"]]
    assert writes, "the plan was written"
    return writes[-1]


def _plan_event(store: Any) -> dict[str, Any]:
    events = [
        json.loads(e["details_json"])
        for e in store.list_events(CID)
        if e["stage_label"] == "feature-plan" and e["status"] == "approved"
    ]
    assert events, "the plan was recorded: the step refuses nothing"
    return events[-1]


@pytest.mark.asyncio
async def test_the_plan_leg_commits_own_ids_and_the_advice_names_them(
    store: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _queue(store)
    seen: dict[str, str] = {}

    async def _the_specialist(**kwargs: Any) -> Any:
        seen["feature_id"] = kwargs["feature_id"]
        return _reply(
            _plan_files(kwargs["feature_id"], ["TASK-CD34-001", "TASK-CD34-002"]),
            ["Missing prerequisite: TASK-CD34-002 needs a settings file that does not exist yet."],
        )

    runner = RecordingGitRunner()
    h = _make_driver(store, plan_dispatch=_the_specialist, git_runner=runner)
    with caplog.at_level(logging.INFO, logger="forge.planning.driver"):
        await h.driver.drive(CID)

    feature = seen["feature_id"]
    code = feature.split("-", 1)[1]
    written = _plan_write(runner, feature)
    own = [f"TASK-{code}-001", f"TASK-{code}-002"]
    assert _ids_and_refs(written, feature)["ids"] == own
    assert not any("TASK-CD34" in path or "TASK-CD34" in text for path, text in written.items())

    event = _plan_event(store)
    assert f"TASK-{code}-002 needs a settings file" in event["plan_advice_note"]
    assert "TASK-CD34" not in event["plan_advice_note"]
    assert PLAN_TASK_IDS_NOTE_KEY not in event
    assert sorted(event["plan_files"]) == sorted(written)
    assert (
        f"task ids: 2 renamed to the feature's own code (TASK-CD34-001 -> {own[0]}, "
        f"TASK-CD34-002 -> {own[1]}); planning run {CID}"
    ) in caplog.messages


@pytest.mark.asyncio
async def test_a_plan_left_as_written_is_committed_as_written_and_says_why_on_the_card(
    store: Any, caplog: pytest.LogCaptureFixture
) -> None:
    _queue(store)
    sent: dict[str, Any] = {}

    async def _the_specialist(**kwargs: Any) -> Any:
        files = _plan_files(kwargs["feature_id"], ["TASK-CD34-001", "TASK-CD34-002"])
        plan = f".guardkit/features/{kwargs['feature_id']}.yaml"
        files[plan] = files[plan].replace("- id: TASK-CD34-002", "- id: TASK-CD34-001")
        sent.update(feature=kwargs["feature_id"], files=files)
        return _reply(files, ["Missing prerequisite: TASK-CD34-001 needs a store."])

    runner = RecordingGitRunner()
    h = _make_driver(store, plan_dispatch=_the_specialist, git_runner=runner)
    with caplog.at_level(logging.INFO, logger="forge.planning.driver"):
        await h.driver.drive(CID)

    written = _plan_write(runner, sent["feature"])
    for path, text in sent["files"].items():
        if path.endswith(".yaml") and path.startswith(".guardkit/features/"):
            continue  # Forge's own feature_files line may be added; the ids are untouched
        assert written[path] == text
    assert _ids_and_refs(written, sent["feature"])["ids"] == ["TASK-CD34-001", "TASK-CD34-001"]

    event = _plan_event(store)
    line = (
        "The plan's task names were left as the planner wrote them, because its plan file "
        "gives two tasks the same id, so they may share names with another feature's tasks."
    )
    assert event[PLAN_TASK_IDS_NOTE_KEY] == line
    assert line in _card_lines_of(store)
    assert "TASK-CD34-001 needs a store." in event["plan_advice_note"]
    assert (
        "task ids: left as written because its plan file gives two tasks the same id; "
        f"planning run {CID}"
    ) in caplog.messages


@pytest.mark.asyncio
async def test_both_plan_attempts_pass_through_the_step(store: Any) -> None:
    """Both places the plan leg asks for a plan call the one attempt: the
    first ask, and the ordinary plan asked for after an answer the leg
    could not use. A stand-in attempt records each call's feature id; the
    real attempt's own write is covered above."""
    _queue(store)
    asked: list[dict[str, Any]] = []

    async def _the_specialist(**kwargs: Any) -> Any:
        asked.append(kwargs)
        return _reply(_plan_files(kwargs["feature_id"], ["TASK-CD34-001"]), [])

    runner = RecordingGitRunner()
    h = _make_driver(store, plan_dispatch=_the_specialist, git_runner=runner)
    real_attempt = h.driver._plan_attempt
    rounds: list[str] = []

    async def _counted(*args: Any, **kwargs: Any) -> Any:
        rounds.append(kwargs["round_label"])
        attempt = await real_attempt(*args, **kwargs)
        if len(rounds) == 1:
            # The first answer is one the leg cannot use, so it asks again.
            return SimpleNamespace(
                nothing_to_build=SimpleNamespace(claim=None, problem="unreadable"),
                files=attempt.files,
            )
        return attempt

    h.driver._plan_attempt = _counted  # type: ignore[method-assign]

    async def _plan_note(*_a: Any, **_k: Any) -> str:
        return "the already-done answer could not be read"

    h.driver._finish_nothing_to_build = _plan_note  # type: ignore[method-assign]
    await h.driver.drive(CID)

    assert len(rounds) == 2 and len(asked) == 2
    feature = asked[-1]["feature_id"]
    code = feature.split("-", 1)[1]
    plan_writes = [c["files"] for c in runner.tree_calls if f".guardkit/features/{feature}.yaml" in c["files"]]
    assert len(plan_writes) == 2
    for written in plan_writes:
        assert _ids_and_refs(written, feature)["ids"] == [f"TASK-{code}-001"]
