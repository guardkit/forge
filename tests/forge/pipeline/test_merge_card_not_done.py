"""The merge card says what is not done (13 December 2026).

FEAT-52B0's end review twice named a note in two files the project declares read-only for the
builder; the card offered the merge with nothing about it. GuardKit now writes a sentence under
``not_done`` in ``build_review_notes.json`` ("Not done: ..." for faults still open, "Not checked: ..."
for faults sent to a final repair no review read), and the card shows it as written, uncut, first
after the opening. Through the real ``MergeOfferService.maybe_offer``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from forge.pipeline.merge_offer import (
    BUILD_REVIEW_NOTES_NAME,
    card_line_about_what_is_not_done,
    read_build_review_lines,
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

_NOT_DONE = (
    "Not done: the end review placed 2 faults in files the project declares read-only for the builder, "
    "and they are still open: a repair was sent them, the files were not changed, and the next review "
    "named them again: fixtures/signals/search-results.json:2 (the note does not say the data is in the "
    "product's own shape); fixtures/research/northwind-logistics/search-results.json:3 (the note does not "
    "say the data is in the product's own shape)."
)
_UNREVIEWED = "Not reviewed: 1 file changed after the end review."


def _export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notes: Any) -> None:
    folder = tmp_path / "receipts" / BUILD_ID / ".guardkit" / "autobuild-private"
    folder.mkdir(parents=True)
    (folder / BUILD_REVIEW_NOTES_NAME).write_text(json.dumps(notes), "utf-8")
    monkeypatch.setenv("FORGE_RECEIPTS_DIR", str(tmp_path / "receipts"))


async def _words(config, pool) -> list[str]:  # noqa: F811
    recorder = _Recorder()
    await _service(
        config, pool, recorder, lambda *_a, **_k: (a_record(), a_code_checks(), None)
    ).maybe_offer(_event())
    words, _details = _card(recorder)
    return words.splitlines()


@pytest.mark.asyncio
async def test_the_card_shows_the_sentence_as_written_first_after_the_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config, pool  # noqa: F811
) -> None:
    _export(tmp_path, monkeypatch, {
        "feature": FEATURE_ID, "notes": [], "total": 0,
        "not_done": {"open": [{}, {}], "sent_unreviewed": [], "sentence": _NOT_DONE},
        "unreviewed": {"sentence": _UNREVIEWED},
    })
    lines = await _words(config, pool)
    assert len(_NOT_DONE) > 200
    assert lines[1] == _NOT_DONE
    assert lines[2] == _UNREVIEWED
    assert lines.count(_NOT_DONE) == 1
    assert read_build_review_lines(BUILD_ID, FEATURE_ID)[2] == _NOT_DONE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "not_done", [None, {"sentence": "   "}, "nonsense", {"open": []}],
    ids=["no key", "blank sentence", "not a record", "no sentence"],
)
async def test_without_the_sentence_the_card_is_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config, pool, not_done: Any  # noqa: F811
) -> None:
    notes: dict[str, Any] = {"feature": FEATURE_ID, "notes": [], "total": 0,
                             "unreviewed": {"sentence": _UNREVIEWED}}
    if not_done is not None:
        notes["not_done"] = not_done
    _export(tmp_path, monkeypatch, notes)
    lines = await _words(config, pool)
    assert card_line_about_what_is_not_done(notes) == ""
    assert lines[1] == _UNREVIEWED
    # (The card has a "Not checked" line of its own about the examples; this sentence's words are not on it.)
    assert not any("declares read-only for the builder" in line for line in lines)


@pytest.mark.asyncio
async def test_the_sentence_guardkit_writes_is_the_line_the_card_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config, pool  # noqa: F811
) -> None:
    """The two halves joined: GuardKit's own rule works the sentence out from a real repository
    and an end review record, writes the notes file where the runner exports it, and Forge's card
    reads that same file."""
    import importlib
    import importlib.util
    import subprocess
    import sys
    import types

    # As in test_merge_card_build_reviewer_notes: GuardKit's orchestrator package imports the whole
    # build on import, with dependencies Forge does not install; these modules need none of them.
    package = types.ModuleType("guardkit.orchestrator")
    package.__path__ = [
        str(Path(importlib.util.find_spec("guardkit").origin).parent / "orchestrator")
    ]
    monkeypatch.setitem(sys.modules, "guardkit.orchestrator", package)
    for name in ("end_review", "build_review", "paths", "protected_paths"):
        monkeypatch.setitem(sys.modules, f"guardkit.orchestrator.{name}", None)
        del sys.modules[f"guardkit.orchestrator.{name}"]
    end_review = importlib.import_module("guardkit.orchestrator.end_review")
    build_review = importlib.import_module("guardkit.orchestrator.build_review")

    repo = tmp_path / "the-build"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "fixtures").mkdir()
    (repo / "fixtures" / "a.json").write_text("{}\n")
    (repo / "app.py").write_text("print('built')\n")
    git("add", "-A")
    git("commit", "-q", "-m", "the start")
    base = git("rev-parse", "HEAD")
    (repo / "app.py").write_text("print('repaired')\n")
    git("commit", "-q", "-am", "the end review's repair")
    repaired = git("rev-parse", "HEAD")
    fault = {"file": "fixtures/a.json", "line": 1, "what": "the note is missing", "trigger": "read it"}
    record = {
        "feature": FEATURE_ID, "status": "finished",
        "rounds": [
            {"round": 1, "reviewed": True, "reviewed_commit": base, "faults": [fault],
             "read_only_faults": ["fixtures/a.json:1"], "repair": {"after_commit": repaired}},
            {"round": 2, "reviewed": True, "reviewed_commit": repaired, "faults": [fault],
             "held_back": [{**fault, "reason": end_review.ALREADY_SENT}]},
        ],
    }
    found = end_review.not_done(record, repo, base)

    receipts = tmp_path / "receipts"
    build_review.write_feature_notes(FEATURE_ID, [], receipts / BUILD_ID, not_done=found)
    monkeypatch.setenv("FORGE_RECEIPTS_DIR", str(receipts))
    lines = await _words(config, pool)
    assert found["sentence"].startswith("Not done: the end review placed 1 fault in files the project")
    assert lines[1] == found["sentence"]
