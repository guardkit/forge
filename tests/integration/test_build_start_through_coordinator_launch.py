"""A build started the way the coordinator starts one, on a real build runner.

On 17 December 2026 a release could start no build at all: the coordinator's
launch adapter handed Deep Agents' real ``start_async_task`` tool a stand-in
runtime, and the upgraded library read a field the stand-in did not have.
Every real-runner test in this suite launched with ``runs.create`` directly,
so none of them went through the adapter, and nothing failed.

This test starts one build through the production launch path, as
:func:`forge.cli._serve_production.bind_production_serve` composes it for a
repository that has a sandbox:

* ``_build_async_subagent_middleware`` (Forge's own Deep Agents middleware)
  and ``_resolve_async_task_starter`` for the global runner;
* ``build_repo_routed_async_task_starter``, which routes a repository with a
  sandbox to the build runner inside it;
* ``astart_async_task("autobuild_runner", <launch payload>)``, the only launch
  method the coordinator's dispatcher (``dispatch_autobuild_async``) calls.

The sandbox's build runner here is a real ``langgraph dev`` serving Forge's
real ``autobuild_runner`` graph; GuardKit is the stand-in script from the
build-stopping support, which starts real processes and calls no model. The
build must really start (the stand-in's start record and processes), reach its
normal end, and then be read back from the runner with Forge's own readers:
the identity provider (``runs.list``), the lifecycle bridge's run-state
fetcher (``runs.get`` and ``threads.get_state``) and the recorded-run
interrupter (``runs.list``), which must leave a finished run alone.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from forge.config.models import ForgeConfig
from tests.forge.build_stop_support import (
    kill_marked,
    kill_recorded,
    make_estate,
    proc_alive,
    real_runner,
    wait_for,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc"),
]

REPO = "example/example"
FEATURE = "FEAT-LAUNCH"
BRANCH = "launch"
#: The global runner the coordinator is also given. A sandboxed repository's
#: build must never be sent here; the address is a documentation-only one, so a
#: wrongly routed launch fails instead of finding a runner.
GLOBAL_RUNNER = "http://192.0.2.10:8124"


@pytest.fixture
def estate(tmp_path):
    made = make_estate(tmp_path)
    yield made
    kill_recorded(made)
    kill_marked([s["build_id"] for k, s in made.plan.items() if k != "_records"])


def _config(estate: Any, runner_url: str) -> ForgeConfig:
    """The coordinator's settings: builds only inside a registered sandbox."""
    return ForgeConfig.model_validate(
        {
            "permissions": {"filesystem": {"allowlist": [str(estate.root)]}},
            "planning": {
                "target_repo_paths": {REPO: str(estate.repo)},
                "sandboxes": {
                    REPO: {
                        "name": "example-sandbox",
                        "sidecar_url": "http://192.0.2.11:8925",
                        "runner_url": runner_url,
                    }
                },
            },
            "publication": {"builds_may_run_inside_the_coordinator": False},
        }
    )


def _coordinator_starter(cfg: ForgeConfig) -> Any:
    """The starter ``bind_production_serve`` builds (its steps 5, 6 and 6.1)."""
    from forge.cli import serve as serve_module
    from forge.cli._serve_production import (
        _RepoRoutedAsyncTaskStarter,
        _resolve_async_task_starter,
        build_repo_routed_async_task_starter,
    )

    default = _resolve_async_task_starter(
        serve_module._build_async_subagent_middleware(
            autobuild_runner_url=GLOBAL_RUNNER
        )
    )
    starter = build_repo_routed_async_task_starter(
        build_middleware=serve_module._build_async_subagent_middleware,
        forge_config=cfg,
        default_starter=default,
    )
    assert isinstance(starter, _RepoRoutedAsyncTaskStarter)
    return starter


def _launch_payload(build_id: str, correlation_id: str) -> dict[str, Any]:
    """What ``dispatch_autobuild_async`` hands the starter for this build."""
    return {
        "build_id": build_id,
        "feature_id": FEATURE,
        "correlation_id": correlation_id,
        "context_entries": [],
        # An in-process object, as the dispatcher sends; the adapter drops it.
        "lifecycle_emitter": object(),
        "branch": BRANCH,
        "repo": REPO,
    }


def _ledger(task_id: str, build_id: str, correlation_id: str) -> Any:
    """The ``async_tasks`` row the dispatcher writes once the launch returns."""
    from forge.cli._serve_deps_state_channel import ensure_async_tasks_schema

    connection = sqlite3.connect(":memory:")
    ensure_async_tasks_schema(connection)
    connection.execute(
        "INSERT INTO async_tasks VALUES (?, ?, ?, ?, 'starting', 0, 0, "
        "'2026-12-17T00:00:00Z', '2026-12-17T00:00:00Z')",
        (task_id, build_id, FEATURE, correlation_id),
    )
    return SimpleNamespace(connection=connection)


def test_a_build_started_through_the_coordinators_launch_runs_to_its_end_and_reads_back(
    estate, monkeypatch, caplog
) -> None:
    from forge.cli._recorded_run import interrupt_recorded_run
    from forge.cli._serve_production import _build_async_tasks_identity_provider
    from forge.lifecycle_bridge.run_state_source import langgraph_run_state_fetcher

    build_id = f"build-{FEATURE}-{uuid.uuid4().hex[:10]}"
    correlation_id = f"corr-launch-{uuid.uuid4().hex[:8]}"
    estate.add_build(FEATURE, build_id, branch=BRANCH, run_seconds=3)
    # The recorded-run reader falls back to this when a repository has no
    # sandbox; this repository has one, so it must not be needed.
    monkeypatch.delenv("FORGE_AUTOBUILD_RUNNER_URL", raising=False)
    caplog.set_level(logging.INFO)

    async def _go(url: str) -> dict[str, Any]:
        cfg = _config(estate, url)
        starter = _coordinator_starter(cfg)
        task_id = await asyncio.wait_for(
            starter.astart_async_task(
                "autobuild_runner", _launch_payload(build_id, correlation_id)
            ),
            timeout=60,
        )
        recorded = await asyncio.to_thread(estate.pids, FEATURE)
        # While it runs, the build works in a worktree named for it.
        worktrees = list((estate.root / "worktrees").glob(f"*{build_id}*"))

        identity = await _build_async_tasks_identity_provider(
            sqlite_pool=_ledger(task_id, build_id, correlation_id),
            autobuild_runner_url=GLOBAL_RUNNER,
            runner_url_for_feature=lambda _feature: url,
        )(FEATURE, correlation_id)
        assert identity is not None, "the identity provider found no run"
        thread_id, run_id = identity

        fetch = langgraph_run_state_fetcher(runner_url=url)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 120
        snapshot = None
        while snapshot is None:
            assert loop.time() < deadline, "the build never reached its end"
            await asyncio.sleep(0.5)
            snapshot = await fetch(
                feature_id=FEATURE, thread_id=thread_id, run_id=run_id
            )

        left_alone = await interrupt_recorded_run(
            None, cfg, build_id, thread_id=thread_id, repo=REPO
        )
        after = await fetch(feature_id=FEATURE, thread_id=thread_id, run_id=run_id)
        return {
            "task_id": task_id,
            "thread_id": thread_id,
            "run_id": run_id,
            "recorded": recorded,
            "worktrees": worktrees,
            "snapshot": snapshot,
            "left_alone": left_alone,
            "after": after,
        }

    with real_runner(estate, "launch") as runner:
        seen = asyncio.run(_go(runner.url))
        runner_log = runner.log.read_text(errors="replace")

    # The launch went to the sandbox's runner and minted the thread there.
    assert seen["task_id"] == seen["thread_id"]
    assert seen["run_id"]

    # The build really started: the stand-in GuardKit ran for this feature,
    # started its two processes, worked in a worktree named for this build,
    # and every process was gone once the build ended.
    started = estate.started(FEATURE)
    assert started is not None, f"GuardKit never started: {runner_log[-3000:]}"
    assert len(seen["recorded"]) == 3
    assert seen["worktrees"], "the build had no worktree of its own"
    wait_for(
        lambda: not any(proc_alive(p, s) for p, s in seen["recorded"]),
        30,
        "the build's processes were still alive after its end",
    )

    # It reached its normal end, read back with the lifecycle bridge's fetcher.
    snapshot = seen["snapshot"]
    assert snapshot.status == "success", runner_log[-3000:]
    assert snapshot.error is None
    task = snapshot.values["async_tasks"][FEATURE]
    assert task["lifecycle"] == "completed", task
    assert task["build_id"] == build_id
    assert task["feature_id"] == FEATURE
    assert task["correlation_id"] == correlation_id

    # The recorded-run interrupter finds the finished run on the sandbox's
    # runner and leaves it alone.
    assert seen["left_alone"] is True
    assert seen["after"] is not None and seen["after"].status == "success"
    assert not [
        r.getMessage()
        for r in caplog.records
        if r.name == "forge.cli._recorded_run" and r.levelno >= logging.INFO
    ]
    assert not [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith(("deepagents", "forge.lifecycle_bridge", "forge.cli"))
        and r.levelno >= logging.WARNING
    ]
