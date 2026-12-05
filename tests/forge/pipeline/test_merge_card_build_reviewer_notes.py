"""The merge card shows the build reviewer's notes as advice (29 October 2026).

The build reviewer design of 29 October 2026: GuardKit writes what each task's
final review left (at most ten findings, each with its pattern, place and one
sentence) to ``build_review_notes.json`` beside the code-checks summary, and
the merge card shows them under the build, the way the build card shows the
planner's notes. Nothing waits or refuses on them.

Through the real ``MergeOfferService.maybe_offer`` with the record exported
under the receipts folder as the runner exports it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from forge.pipeline.merge_offer import (
    BUILD_REVIEW_NOTES_NAME,
    card_line_about_the_build_review,
    card_line_about_unreviewed_changes,
)

from .test_merge_offer_what_was_checked import (  # noqa: F401 — fixtures
    BUILD_ID,
    FEATURE_ID,
    _card,
    _event,
    _Recorder,
    _service,
    a_code_checks,
    a_record,
    config,
    pool,
)

_NOTES = {
    "feature": FEATURE_ID,
    "notes": [
        {
            "task_id": "TASK-WC1-002",
            "pattern": "NOT_TESTED",
            "location": "apps/api/src/count.ts:14",
            "description": "No test the project's check runs covers the empty list.",
        },
        {
            "task_id": "TASK-WC1-003",
            "pattern": "CRITERION_CONFLICT",
            "location": "docs/design/contracts/API.md:43",
            "description": "The criterion says null; the contract allows a timestamp",
        },
    ],
    "total": 2,
}


def _export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notes: Any) -> None:
    folder = (
        tmp_path / "receipts" / BUILD_ID / ".guardkit" / "autobuild-private"
    )
    folder.mkdir(parents=True)
    if notes is not None:
        (folder / BUILD_REVIEW_NOTES_NAME).write_text(json.dumps(notes), "utf-8")
    monkeypatch.setenv("FORGE_RECEIPTS_DIR", str(tmp_path / "receipts"))


@pytest.mark.asyncio
async def test_the_card_shows_the_reviewer_notes_as_advice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config, pool
) -> None:
    _export(tmp_path, monkeypatch, _NOTES)
    recorder = _Recorder()
    await _service(
        config, pool, recorder, lambda *_a, **_k: (a_record(), a_code_checks(), None)
    ).maybe_offer(_event())
    words, _details = _card(recorder)
    (line,) = [w for w in words.splitlines() if "build reviewer's notes" in w]
    assert line.startswith("The build reviewer's notes for you: ")
    assert "TASK-WC1-002 NOT_TESTED apps/api/src/count.ts:14: No test" in line
    assert "TASK-WC1-003 CRITERION_CONFLICT docs/design/contracts/API.md:43" in line
    # Advice under the build: before the closing Approve/Reject sentence.
    lines = words.splitlines()
    assert lines.index(line) < len(lines) - 1
    assert lines[-1].startswith("Approve = merge into main")


@pytest.mark.asyncio
@pytest.mark.parametrize("notes", [None, {"feature": FEATURE_ID, "notes": [], "total": 0}])
async def test_no_notes_no_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config, pool, notes: Any
) -> None:
    _export(tmp_path, monkeypatch, notes)
    recorder = _Recorder()
    await _service(
        config, pool, recorder, lambda *_a, **_k: (a_record(), a_code_checks(), None)
    ).maybe_offer(_event())
    words, _details = _card(recorder)
    assert "build reviewer's notes" not in words


def test_another_features_notes_are_not_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forge.pipeline.merge_offer import read_build_review_notes

    _export(tmp_path, monkeypatch, {**_NOTES, "feature": "FEAT-OTHER"})
    assert read_build_review_notes(BUILD_ID, FEATURE_ID) == ""
    assert read_build_review_notes(BUILD_ID, "FEAT-OTHER").startswith(
        "The build reviewer's notes for you: "
    )


def test_more_than_shown_is_counted_and_nonsense_is_dropped() -> None:
    line = card_line_about_the_build_review(
        {"notes": [_NOTES["notes"][0], "nonsense", 3], "total": 7}
    )
    assert "NOT_TESTED" in line
    assert "(6 more in the build's records.)" in line
    assert card_line_about_the_build_review({"notes": "x"}) == ""
    assert card_line_about_the_build_review(None) == ""


def test_notes_the_last_look_set_aside_are_counted() -> None:
    """GuardKit's last look (3 November 2026): notes it did not report again
    leave the card and are counted; a file without ``rechecked`` reads as
    before."""
    one = _NOTES["notes"][0]
    line = card_line_about_the_build_review(
        {"notes": [one], "total": 1,
         "rechecked": {"still_true": 1, "no_longer_apply": 3}}
    )
    assert "TASK-WC1-002 NOT_TESTED apps/api/src/count.ts:14" in line
    assert line.endswith("(3 earlier notes no longer apply to the finished code.)")
    assert "more in the build's records" not in line

    assert card_line_about_the_build_review(
        {"notes": [], "total": 0, "rechecked": {"still_true": 0, "no_longer_apply": 1}}
    ) == (
        "The build reviewer's notes for you: "
        "(1 earlier note no longer applies to the finished code.)"
    )
    assert card_line_about_the_build_review(
        {"notes": [], "total": 0, "rechecked": {"still_true": 0, "no_longer_apply": 0}}
    ) == ""
    without = card_line_about_the_build_review({"notes": [one], "total": 1})
    assert without == card_line_about_the_build_review(
        {"notes": [one], "total": 1, "rechecked": "nonsense"}
    )
    assert "no longer appl" not in without


# What no review read (5 December 2026): GuardKit writes the list of changes in
# the offered commit that no review read, and one sentence about them made from
# that list, under ``unreviewed``. The card shows the sentence exactly as
# written, uncut, on a line of its own straight after the opening line.

_SENTENCE = (
    "Not reviewed: 11 files changed after the end review last read this feature. Two "
    "repairs made the changes: the repair after the end review's second and last round, "
    "and a repair after the project's check of the finished feature failed. The "
    "project's full check and its check of the finished feature then passed, but no "
    "review has read the changes. The files: apps/web/e2e/profile-journey.spec.ts, "
    "apps/web/src/App.tsx, apps/web/src/api/profile.ts, apps/web/src/screens/Overview.tsx, "
    "apps/web/src/screens/Profile.tsx, apps/web/src/screens/ProfileUpload.tsx, "
    "apps/web/test/profile-facts.test.tsx, apps/web/test/profile-review.test.tsx, "
    "packages/career_agent/src/work/read-cv.ts, "
    "packages/career_agent/test/read-cv-update-request.test.ts, "
    "packages/career_agent/test/read-cv.test.ts. Commits ce416a41 to 33605c6d."
)


@pytest.mark.asyncio
async def test_the_unreviewed_sentence_is_shown_whole_on_its_own_line_after_the_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config, pool
) -> None:
    _export(
        tmp_path,
        monkeypatch,
        {**_NOTES, "unreviewed": {"reviewed": True, "commits": ["x"], "sentence": _SENTENCE}},
    )
    recorder = _Recorder()
    await _service(
        config, pool, recorder, lambda *_a, **_k: (a_record(), a_code_checks(), None)
    ).maybe_offer(_event())
    words, _details = _card(recorder)
    lines = words.splitlines()
    assert len(_SENTENCE) > 200  # longer than any reviewer note is cut to
    assert lines[1] == _SENTENCE
    assert lines.count(_SENTENCE) == 1
    # The reviewer's own notes are still shown as before, on their own line.
    assert any(line.startswith("The build reviewer's notes for you: ") for line in lines)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "notes",
    [_NOTES, {**_NOTES, "unreviewed": {"sentence": "   "}}, {**_NOTES, "unreviewed": "nonsense"}],
    ids=["no unreviewed key", "blank sentence", "not a record"],
)
async def test_a_notes_file_without_the_sentence_leaves_the_card_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config, pool, notes: Any
) -> None:
    _export(tmp_path, monkeypatch, notes)
    recorder = _Recorder()
    await _service(
        config, pool, recorder, lambda *_a, **_k: (a_record(), a_code_checks(), None)
    ).maybe_offer(_event())
    words, _details = _card(recorder)
    lines = words.splitlines()
    assert card_line_about_unreviewed_changes(notes) == ""
    assert "Not reviewed" not in words
    # The reviewer's notes line is exactly as it was before 5 December.
    (line,) = [w for w in lines if "build reviewer's notes" in w]
    assert line == card_line_about_the_build_review(_NOTES)


@pytest.mark.asyncio
async def test_the_sentence_guardkit_writes_is_the_line_the_card_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config, pool
) -> None:
    """The two halves joined: GuardKit's own rule works the list out from a real
    repository and its records and writes the notes file where the runner exports
    it; Forge's card reads that same file."""
    import importlib
    import importlib.util
    import subprocess
    import sys
    import types

    # GuardKit's orchestrator package imports the whole build on import, with
    # dependencies Forge does not install; these two modules need none of them.
    package = types.ModuleType("guardkit.orchestrator")
    package.__path__ = [
        str(Path(importlib.util.find_spec("guardkit").origin).parent / "orchestrator")
    ]
    monkeypatch.setitem(sys.modules, "guardkit.orchestrator", package)
    for name in ("end_review", "build_review", "paths"):
        # Recorded, so whatever this test imports is taken away again after it.
        monkeypatch.setitem(sys.modules, f"guardkit.orchestrator.{name}", None)
        del sys.modules[f"guardkit.orchestrator.{name}"]
    end_review = importlib.import_module("guardkit.orchestrator.end_review")
    build_review = importlib.import_module("guardkit.orchestrator.build_review")

    repo = tmp_path / "the-build"  # the service's own fixtures use tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "app.py").write_text("print('built')\n")
    git("add", "-A")
    git("commit", "-q", "-m", "the reviewed feature")
    reviewed = git("rev-parse", "HEAD")
    (repo / "app.py").write_text("print('repaired')\n")
    git("commit", "-q", "-am", "the end review's last repair")
    repaired = git("rev-parse", "HEAD")
    record = {
        "feature": FEATURE_ID, "status": "finished",
        "rounds": [
            {"round": 1, "reviewed": True, "reviewed_commit": "0" * 40,
             "repair": {"after_commit": reviewed}},
            {"round": 2, "reviewed": True, "reviewed_commit": reviewed,
             "repair": {"after_commit": repaired}},
        ],
    }
    passed = [{"run": 1, "status": "passed", "candidate_sha": repaired, "ran_at": "1"}]
    attempts = [{"attempt": 1, "candidate_sha": repaired, "passed": True, "ran_at": "2"}]
    found = end_review.unreviewed(record, passed, attempts, repaired, repo)

    receipts = tmp_path / "receipts"
    build_review.write_feature_notes(
        FEATURE_ID, [], receipts / BUILD_ID, unreviewed=found
    )
    monkeypatch.setenv("FORGE_RECEIPTS_DIR", str(receipts))
    recorder = _Recorder()
    await _service(
        config, pool, recorder, lambda *_a, **_k: (a_record(), a_code_checks(), None)
    ).maybe_offer(_event())
    words, _details = _card(recorder)
    assert found["sentence"].startswith("Not reviewed: 1 file changed after the end review")
    assert words.splitlines()[1] == found["sentence"]
