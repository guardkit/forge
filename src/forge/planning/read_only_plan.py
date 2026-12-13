"""The build card's line about files the plan would need changed that the builder may not change
(13 December 2026).

FEAT-52B0's request asked for a note in two saved files under ``fixtures/``, which the project
declares read-only for the builder (``autobuild.player.protected_paths`` in ``.guardkit/config.yaml``;
GuardKit protects every file that EXISTS under those paths at the build's start commit, and allows new
ones). The plan put both files under a task's "Files to Modify"; the builder's tools refused them, two
repairs were spent on them, and the build merged without them. The only sign on the build card was a
sentence inside the long paragraph of the planner's notes.

This module makes one plain line, put first on the build card, whenever a task document's "Files to
Modify", or a ``Not planned:`` line the planner writes, names a file that exists under a declared
protected path at the plan's start commit. A line of fact for the person tapping the build gate: it
waits on nothing and refuses nothing. New files under a protected folder give no line. Nothing here
ever raises into the plan leg.
"""

from __future__ import annotations

import logging
import posixpath
import re
from collections.abc import Iterable, Mapping
from typing import Any

logger = logging.getLogger(__name__)

#: Where the plan leg's approved record carries the line (read by
#: ``SqliteLifecyclePersistence.read_planning_read_only_note``).
PLAN_READ_ONLY_NOTE_KEY = "plan_read_only_note"

_PLANNED_LINE = (
    "The plan asks the builder to change files the project declares read-only: {files}. "
    "The builder cannot change them, so that part of the request will not be done."
)
_NOT_PLANNED_LINE = (
    "The plan leaves out a change the request asks for to files the project declares read-only, "
    "which the builder cannot change: {files}. That part of the request will not be done."
)
#: A ``Not planned:`` line, as the planner is told to write it (a list mark or bold around it allowed).
_NOT_PLANNED = re.compile(r"^[\s>*_-]*(?:\*\*|__)?Not planned:", re.IGNORECASE)
_TASK_ID = re.compile(r"TASK-[A-Za-z0-9]+-[A-Za-z0-9]+")
_CONFIG = ".guardkit/config.yaml"
_SHOWN = 6


def _clean(path: Any) -> str:
    text = str(path or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    return posixpath.normpath(text) if text else ""


def protected_roots(config_text: str | None) -> tuple[str, ...]:
    """The protected paths a ``.guardkit/config.yaml`` declares, cleaned; ``()`` for none or a
    file that cannot be read."""
    import yaml

    try:
        config = yaml.safe_load(config_text or "") or {}
    except yaml.YAMLError:
        return ()
    autobuild = config.get("autobuild") if isinstance(config, dict) else None
    player = autobuild.get("player") if isinstance(autobuild, dict) else None
    declared = player.get("protected_paths") if isinstance(player, dict) else None
    if isinstance(declared, str):
        declared = [declared]
    if not isinstance(declared, list):
        return ()
    return tuple(dict.fromkeys(c for c in (_clean(p) for p in declared if isinstance(p, str)) if c and c != "."))


def read_only_files(tree: Iterable[str], roots: Iterable[str]) -> frozenset[str]:
    """The files of a commit's tree under the protected roots: the files the builder may not change."""
    roots = tuple(roots)
    if not roots:
        return frozenset()
    return frozenset(
        p for p in (_clean(name) for name in tree)
        if any(p == r or p.startswith(r + "/") for r in roots)
    )


def _first_path(item: str) -> str:
    """The path one list item names: its first back-ticked text, else its first word."""
    quoted = re.search(r"`([^`]+)`", item)
    word = quoted.group(1) if quoted else (item.split() or [""])[0]
    return _clean(word.strip().rstrip(",;:"))


def _modified(document: str) -> list[str]:
    from forge.pipeline.scope_report import _MODIFY_HEADING, _section_body

    body = _section_body(str(document or ""), _MODIFY_HEADING)
    found: list[str] = []
    for raw in (body or "").splitlines():
        line = raw.strip()
        if line.startswith(("-", "*")):
            path = _first_path(line[1:].strip())
            if path and path not in found:
                found.append(path)
    return found


def _named_in(line: str, files: Iterable[str]) -> list[str]:
    return [f for f in sorted(files)
            if re.search(r"(?<![\w./-])" + re.escape(f) + r"(?![\w/-])", line)]


def plan_read_only_changes(
    plan_files: Mapping[str, str], read_only: Iterable[str]
) -> tuple[dict[str, list[str]], list[str]]:
    """``(planned, not_planned)``: the read-only files each task's "Files to Modify" names (by task),
    and those a ``Not planned:`` line in any plan document names."""
    read_only = frozenset(read_only)
    planned: dict[str, list[str]] = {}
    not_planned: list[str] = []
    if not read_only:
        return planned, not_planned
    for name, text in sorted(dict(plan_files or {}).items()):
        if not str(name).endswith(".md") or not isinstance(text, str):
            continue
        base = posixpath.basename(str(name))
        if base.startswith("TASK-"):
            hits = [p for p in _modified(text) if p in read_only]
            if hits:
                task = _TASK_ID.search(base)
                bucket = planned.setdefault(task.group(0) if task else base[:-3], [])
                for path in hits:
                    if path not in bucket:
                        bucket.append(path)
        for line in text.splitlines():
            if _NOT_PLANNED.match(line):
                for path in _named_in(line, read_only):
                    if path not in not_planned:
                        not_planned.append(path)
    return planned, not_planned


def _listed(paths: list[str]) -> str:
    shown = paths[:_SHOWN]
    more = len(paths) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def card_line(planned: Mapping[str, list[str]], not_planned: list[str]) -> str | None:
    """The build card's line, or ``None`` when the plan names no read-only file."""
    said: list[str] = []
    if planned:
        said.append(_PLANNED_LINE.format(
            files="; ".join(f"{_listed(paths)} ({task})" for task, paths in planned.items())
        ))
    in_tasks = {p for paths in planned.values() for p in paths}
    left_out = [p for p in not_planned if p not in in_tasks]
    if left_out:
        said.append(_NOT_PLANNED_LINE.format(files=_listed(left_out)))
    return " ".join(said) if said else None


async def read_only_line(
    runner: Any, repo_path: str | None, start_commit: str | None, plan_files: Mapping[str, str]
) -> str | None:
    """The line for this plan, reading the declaration and the tree at ``start_commit`` through the
    plan leg's own git runner. ``None`` when there is nothing to say or anything cannot be read (logged).
    Never raises."""
    if not repo_path or not start_commit or runner is None:
        return None
    try:
        config = await runner.read_file_at_commit(repo_path, start_commit, _CONFIG)
        if getattr(config, "refusal", None) or not getattr(config, "found", False):
            return None
        roots = protected_roots(getattr(config, "content", None))
        if not roots:
            return None
        listing = await runner.list_tree_at_commit(repo_path, start_commit)
        if not getattr(listing, "ok", False):
            logger.warning("planning: the read-only line could not list %s at %s (%s)",
                           repo_path, str(start_commit)[:12], getattr(listing, "refusal", None))
            return None
        files = read_only_files((entry.path for entry in listing.entries), roots)
        return card_line(*plan_read_only_changes(plan_files, files))
    except Exception as exc:  # noqa: BLE001 — a card line never stops the plan leg
        logger.warning("planning: the read-only line could not be worked out (%s: %s)",
                       type(exc).__name__, exc)
        return None


__all__ = [
    "PLAN_READ_ONLY_NOTE_KEY",
    "card_line",
    "plan_read_only_changes",
    "protected_roots",
    "read_only_files",
    "read_only_line",
]
