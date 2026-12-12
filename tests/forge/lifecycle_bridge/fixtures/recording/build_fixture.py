"""Build sse_stream_deepagents_runner.jsonl from a recording made by record.py.

Usage: python build_fixture.py <recording dir> <old fixture> <new fixture>

The rows are what the runner put on the wire for the two join_stream recordings
(replay_success, then replay_failure), in order, with their real ids. Each row is
annotated with what the translator must make of it: `_expected_envelope` is copied
from the old fixture's row for the same lifecycle snapshot (same order); rows with
no snapshot (metadata, the first values part, end) expect nothing.
"""
import json, sys

def parse(path):
    parts, cur = [], {}
    for line in open(path, encoding="utf-8").read().split("\n"):
        if not line:
            if cur: parts.append(cur); cur = {}
            continue
        k, _, v = line.partition(": ")
        cur[k] = v
    if cur: parts.append(cur)
    return parts

rec_dir, old_path, new_path = sys.argv[1:4]
old = [json.loads(l) for l in open(old_path) if l.strip()]
expected = {p: [r["_expected_envelope"] for r in old
                if r["_path"] == p and "async_tasks" in (r.get("data") or {})]
            for p in ("deepagents-success", "deepagents-failure")}
rows = []
for graph, path in (("replay_success", "deepagents-success"), ("replay_failure", "deepagents-failure")):
    want = list(expected[path])
    for part in parse(f"{rec_dir}/{graph}-join-stream.sse"):
        data = json.loads(part["data"])
        row = {"event": part["event"], "data": data, "id": part.get("id")}
        if part["event"] == "values" and isinstance(data, dict) and data.get("async_tasks"):
            row["_expected_envelope"], row["_path"] = want.pop(0), path
        elif part["event"] == "values":
            row["_expected_envelope"], row["_path"] = None, "deepagents-pre-state"
        else:
            row["_expected_envelope"], row["_path"] = None, "common"
        rows.append(row)
    assert not want, f"{graph}: {len(want)} snapshots not recorded"
with open(new_path, "w", encoding="utf-8") as f:
    for r in rows:
        f.write(json.dumps(r, ensure_ascii=False) + "\n")
print(len(rows), "rows:", [(r["event"], r["_path"], r["_expected_envelope"]) for r in rows])
