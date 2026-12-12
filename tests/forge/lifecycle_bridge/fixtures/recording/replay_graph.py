"""Stand-in runner: Forge's own runner state schema (messages + async_tasks with
Forge's reducer), with nodes that write the fixture's recorded lifecycle snapshots
in order. Used to record what the server puts on the wire for the success path,
which a real build cannot produce here."""
import json, os
from typing import Any
from langgraph.graph import StateGraph, START, END
from forge.subagents.autobuild_runner import AutobuildRunnerState

ROWS = [json.loads(l) for l in open(os.environ["FIXTURE_FILE"])]

def _snapshots(path: str) -> list[dict[str, Any]]:
    return [r["data"]["async_tasks"] for r in ROWS
            if r["_path"] == path and "async_tasks" in (r.get("data") or {})]

def build(path: str):
    g = StateGraph(AutobuildRunnerState)
    prev = START
    for i, snap in enumerate(_snapshots(path)):
        name = f"step_{i}"
        g.add_node(name, lambda state, snap=snap: {"async_tasks": snap})
        g.add_edge(prev, name); prev = name
    g.add_edge(prev, END)
    return g.compile()

success = build("deepagents-success")
failure = build("deepagents-failure")
