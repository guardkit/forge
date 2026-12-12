"""SSE-stream fixtures for the TASK-FRR-PEB-003 translation contract test.

The fixtures live in this package so pytest discovers them at collection
time and so :class:`pathlib.Path` access in the contract test can be
relative to ``__file__``. The canonical fixture
``sse_stream_canonical.jsonl`` records both the success and failure
paths for the AutobuildState lifecycle — see the contract test module
for the full schema.

The ``sse_stream_deepagents_runner.jsonl`` fixture
(TASK-FORGE-FRR-PEBR-WIREUP-FOLLOWUP-B-FIX, AC-2) records the same
lifecycle progression but with the production-shape values projection:
``data`` carries top-level ``messages`` / ``todos`` / ``files`` channels
alongside the ``async_tasks`` channel that
:class:`forge.subagents.autobuild_runner.AutobuildRunnerState`
exposes. This is the shape a real ``forge serve`` daemon will surface
once the FOLLOWUP-B-FIX runner reaches production; the contract test
guarantees the translator continues to recognise the snapshot under
the additional channels.

The recorded bytes were revalidated on 2026-09-16 by serving them from a
deterministic in-test HTTP server and consuming them through the real
``langgraph-sdk==0.4.4`` ``runs.join_stream`` client. The parsed
``StreamPart`` values remained byte-for-data equivalent and produced the
same envelopes through Forge's translator. ``langgraph-api==0.8.7`` stayed
on its existing pinned minor line; no fixture row needed to change.

Re-recorded on 2026-12-12 against ``langgraph-api==0.20.2`` and
``langgraph-sdk==0.4.17`` (the Deep Agents 0.7.49 upgrade), from a real
``langgraph dev`` runner with no model: see ``recording/run.sh``. Until
then the rows were written by hand from the runner's state shape and only
revalidated through the SDK parser. The rows are now the bytes the runner
sends: two runs (success, then failure) joined with ``runs.join_stream``,
each ``metadata`` / ``values`` ... / ``end``. Compared with the same
recording on 0.14.1: 0.20.2 adds a closing ``end`` part (``run_id`` and
``status``) to every run, sent without an ``id:`` line (the SDK reports
the stream's last id for it, as SSE says), and gives every other part its
own event id (0.14.1 could repeat an id for two parts in the same
millisecond); the ``values`` data is identical. On both versions the runner's values carry only
``messages`` and ``async_tasks`` (no ``todos`` / ``files``), and the first
part already carries ``async_tasks`` empty.

When the ``langgraph-api`` minor version is bumped (per AC-5 of
TASK-FRR-PEB-003), the fixture MUST be re-recorded against the new
sidecar — silent SSE-shape drift is the Option C risk this contract
test exists to mitigate.
"""

from __future__ import annotations

from pathlib import Path

CANONICAL_FIXTURE: Path = Path(__file__).parent / "sse_stream_canonical.jsonl"
DEEPAGENTS_RUNNER_FIXTURE: Path = (
    Path(__file__).parent / "sse_stream_deepagents_runner.jsonl"
)

__all__ = ["CANONICAL_FIXTURE", "DEEPAGENTS_RUNNER_FIXTURE"]
