"""Task ids taken from the feature's own id (21 December 2026).

Forge mints one feature id per planning run (``FEAT-<code>``) and tells the
plan writer to copy it. Nothing told the plan writer what to call the tasks,
so it chose the code itself: often a word, and twice the code of an EARLIER
feature named in the request, which gave the new plan another feature's task
ids. Every reader downstream finds a task by its id, so two features sharing
ids means a build or its reviewer can read the other feature's task.

This module sets every task id of a newly written plan to
``TASK-<code>-NNN``, numbered in the order the plan file lists its tasks.
It works only on the files that planning run wrote (the map Forge is about to
commit), never on anything already in the repository:

* every whole-token mention of an id the plan file declares is replaced, in
  file contents and in paths, in one pass, so no id is replaced twice;
* a mention of an id the plan does NOT declare (an earlier feature's task, a
  placeholder) is left exactly as it is;
* a plan already in that form comes back byte for byte;
* when the result would not hold together, the plan is left exactly as it
  was written and the reason is returned, for the log and the build card.
  Nothing here refuses a plan or raises.

Known limit: when a plan declares an earlier feature's exact ids, a mention
that really meant the earlier task cannot be told apart from the new one and
is rewritten too.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

#: Where the plan leg's approved record carries the line about a plan left as
#: written (read by ``SqliteLifecyclePersistence.read_planning_task_ids_note``).
PLAN_TASK_IDS_NOTE_KEY = "plan_task_ids_note"

_FEATURE_ID = re.compile(r"^FEAT-(?P<code>[A-Za-z0-9]+)$")
_TASK_ID = re.compile(r"^TASK-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$")
_MAX_TASKS = 999

_CARD_LINE = (
    "The plan's task names were left as the planner wrote them, because {reason}, "
    "so they may share names with another feature's tasks."
)


@dataclass(frozen=True)
class OwnTaskIds:
    """What the step did to one plan."""

    files: dict[str, str]
    #: Old id -> new id, for the ids that changed; empty when none did.
    renamed: dict[str, str] = field(default_factory=dict)
    #: Why the plan was left as written; ``None`` when it was not.
    left_because: str | None = None

    def rewrite(self, text: str) -> str:
        """``text`` with every whole-token mention of a renamed id replaced."""
        return _replace(text, self.renamed)

    def card_line(self) -> str | None:
        """One plain line for the build card when the plan was left as written."""
        if self.left_because is None:
            return None
        return _CARD_LINE.format(reason=self.left_because)

    def log_text(self) -> str:
        """What the step did, in a few plain words, for the plan leg's log line."""
        if self.left_because is not None:
            return f"left as written because {self.left_because}"
        if not self.renamed:
            return "already in the feature's own form"
        pairs = ", ".join(f"{old} -> {new}" for old, new in self.renamed.items())
        return f"{len(self.renamed)} renamed to the feature's own code ({pairs})"


def _token_pattern(ids: Sequence[str]) -> re.Pattern[str]:
    """Whole tokens equal to one of ``ids``: not inside a longer word or number.

    A hyphen after the id is allowed (``TASK-AB-001-title.md`` is task
    ``TASK-AB-001``'s file), and so is an underscore either side (``_TASK-AB-001_``
    is the id in italics); a letter or digit either side is not
    (``TASK-AB-0010`` and ``XTASK-AB-001`` are other tokens). Longest first,
    so the alternation never stops inside a longer declared id."""
    alternatives = "|".join(re.escape(i) for i in sorted(set(ids), key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alternatives})(?![A-Za-z0-9])")


def _replace(text: str, renamed: Mapping[str, str]) -> str:
    if not renamed or not text:
        return text
    return _token_pattern(list(renamed)).sub(lambda m: renamed[m.group(0)], text)


def _left(files: Mapping[str, str], reason: str) -> OwnTaskIds:
    return OwnTaskIds(files=dict(files), left_because=reason)


def _plan_shape(text: str) -> tuple[list[str], list[Any], list[Any], list[Any]] | str:
    """``(ids, file paths, dependencies, waves)`` read from the plan file, or
    the reason it cannot be read."""
    import yaml

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return "its plan file does not parse"
    if not isinstance(data, Mapping):
        return "its plan file is not a mapping"
    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        return "its plan file lists no tasks"
    ids: list[str] = []
    paths: list[Any] = []
    deps: list[Any] = []
    for task in tasks:
        if not isinstance(task, Mapping) or not isinstance(task.get("id"), str):
            return "a task in its plan file has no id"
        ids.append(task["id"])
        paths.append(task.get("file_path"))
        deps.append(task.get("dependencies"))
    orchestration = data.get("orchestration")
    waves = orchestration.get("parallel_groups") if isinstance(orchestration, Mapping) else None
    return ids, paths, deps, [waves]


def _mapped(value: Any, renamed: Mapping[str, str]) -> Any:
    """``value`` (a string, or lists of strings) with each renamed id replaced
    whole — what the plan file must read after the rewrite."""
    if isinstance(value, str):
        return renamed.get(value, value)
    if isinstance(value, list):
        return [_mapped(v, renamed) for v in value]
    return value


def own_task_ids(files: Mapping[str, str], feature_id: str) -> OwnTaskIds:
    """Set every task id of the plan in ``files`` to ``TASK-<code>-NNN``.

    ``files`` is the map of repository paths to contents that one planning run
    wrote. Never raises: anything it cannot do leaves ``files`` as they were,
    with the reason."""
    try:
        return _own_task_ids(files, feature_id)
    except Exception as exc:  # noqa: BLE001 — the plan goes on as written
        return _left(files, f"the step failed ({type(exc).__name__})")


def _own_task_ids(files: Mapping[str, str], feature_id: str) -> OwnTaskIds:
    match = _FEATURE_ID.match(feature_id or "")
    if match is None:
        return _left(files, f"the feature id {feature_id!r} has no code to name tasks by")
    code = match.group("code")
    plan_path = f".guardkit/features/{feature_id}.yaml"
    if plan_path not in files:
        return _left(files, f"its plan file {plan_path} is not among the files written")

    shape = _plan_shape(files[plan_path])
    if isinstance(shape, str):
        return _left(files, shape)
    ids, paths, deps, waves = shape
    if len(set(ids)) != len(ids):
        return _left(files, "its plan file gives two tasks the same id")
    if any(_TASK_ID.match(i) is None for i in ids):
        return _left(files, "a task id in its plan file is not of the form TASK-…")
    if len(ids) > _MAX_TASKS:
        return _left(files, f"it has more than {_MAX_TASKS} tasks")

    own = re.compile(rf"^TASK-{re.escape(code)}-\d{{3}}$")
    if all(own.match(i) for i in ids):
        return OwnTaskIds(files=dict(files))

    wanted = [f"TASK-{code}-{n:03d}" for n in range(1, len(ids) + 1)]
    renamed = {old: new for old, new in zip(ids, wanted) if old != new}

    out: dict[str, str] = {}
    for path, content in files.items():
        new_path = _replace(path, renamed)
        if new_path in out:
            return _left(files, f"two of its files would both be called {new_path}")
        out[new_path] = _replace(content, renamed)

    # The result must hold together, or the plan goes on as written.
    new_plan_path = _replace(plan_path, renamed)
    after = _plan_shape(out[new_plan_path])
    if isinstance(after, str):
        return _left(files, f"after renaming, {after}")
    new_ids, new_paths, new_deps, new_waves = after
    if new_ids != wanted:
        return _left(files, "after renaming, its plan file does not list the new ids in order")
    if new_deps != _mapped(deps, renamed) or new_waves != _mapped(waves, renamed):
        return _left(files, "after renaming, its dependencies or waves do not follow the new ids")
    for before, now in zip(paths, new_paths):
        if isinstance(before, str) and before in files and now not in out:
            return _left(files, f"after renaming, the task file {now} is missing")
    gone = [old for old in renamed if old not in wanted]
    if gone and any(_token_pattern(gone).search(path) for path in out):
        return _left(files, "after renaming, a file name still carries an old id")

    return OwnTaskIds(files=out, renamed=renamed)


__all__ = ["PLAN_TASK_IDS_NOTE_KEY", "OwnTaskIds", "own_task_ids"]
