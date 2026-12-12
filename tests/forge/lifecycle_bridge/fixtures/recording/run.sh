#!/bin/sh
# Re-record sse_stream_deepagents_runner.jsonl against a real runner (12 December 2026).
#
# Runs INSIDE a throwaway container made from the Forge image under test (the one whose
# langgraph-api the fixture should match). It starts the runner the way the sandbox
# supervisor does (`langgraph dev`, in-memory, one job slot), records the raw SSE of three
# graphs (Forge's own autobuild_runner, and two stand-ins that write the old fixture's
# lifecycle snapshots through Forge's own runner state schema), and leaves the recordings
# in /out. No model and no network are needed.
#
# From the repository root:
#   R=tests/forge/lifecycle_bridge/fixtures; mkdir -p /tmp/sse-rec
#   cp $R/recording/* $R/sse_stream_deepagents_runner.jsonl /tmp/sse-rec/
#   docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp \
#     -e LANGGRAPH_CLI_NO_ANALYTICS=1 -v /tmp/sse-rec:/work:ro -v /tmp/sse-rec/out:/out \
#     --entrypoint sh <forge image> /work/run.sh
#   python3 $R/recording/build_fixture.py /tmp/sse-rec/out $R/sse_stream_deepagents_runner.jsonl \
#     $R/sse_stream_deepagents_runner.jsonl
# Then update the two version pins in test_translation_contract.py
# (TestPinnedSdkWireContract) to the image's langgraph-sdk and langgraph-api.
set -u
mkdir -p /tmp/w && cp /work/replay_graph.py /work/langgraph.json /tmp/w/ && cd /tmp/w
python -c "import importlib.metadata as m
for p in ('langgraph-api','langgraph-sdk','langgraph','langgraph-runtime-inmem','forge'):
    try: print(p, m.version(p))
    except Exception: print(p, 'absent')" > /out/versions.txt
FIXTURE_FILE=/work/sse_stream_deepagents_runner.jsonl langgraph dev --config langgraph.json --host 127.0.0.1 --port 2024 --n-jobs-per-worker 1 --no-browser --no-reload --allow-blocking > /out/server.log 2>&1 &
FIXTURE_FILE=/work/sse_stream_deepagents_runner.jsonl python /work/record.py /out > /out/record.log 2>&1
echo "record exit $?" >> /out/record.log
