"""Record raw SSE bytes from a running langgraph dev server for each graph, two ways:
runs.stream (POST .../runs/stream) and a background run joined with runs.join_stream
(GET .../runs/{run_id}/stream, what Forge's bridge uses)."""
import asyncio, json, sys, httpx
from langgraph_sdk import get_client

URL = "http://127.0.0.1:2024"
def payload(fid):
    return {"build_id": f"build-{fid}-1", "feature_id": fid, "correlation_id": {"FEAT-DA-OK": "corr-da-ok", "FEAT-DA-FAIL": "corr-da-fail"}[fid]}

async def raw_stream(client, path, body, out):
    async with client.stream("POST", path, json=body, timeout=120) as r:
        data = b"".join([c async for c in r.aiter_bytes()])
    open(out, "wb").write(data)

async def main(outdir):
    sdk = get_client(url=URL)
    for _ in range(120):
        try: await sdk.assistants.search(); break
        except Exception: await asyncio.sleep(1)
    async with httpx.AsyncClient(base_url=URL) as hc:
        for graph, fid in (("replay_success", "FEAT-DA-OK"), ("replay_failure", "FEAT-DA-FAIL"), ("autobuild_runner", "FEAT-DA-FAIL")):
            msg = "RUN_AUTOBUILD subagent=autobuild_runner payload=" + json.dumps(payload(fid), separators=(",", ":"))
            inp = {"messages": [{"role": "user", "content": msg}]}
            th = (await hc.post("/threads", json={})).json()
            await raw_stream(hc, f"/threads/{th['thread_id']}/runs/stream",
                             {"assistant_id": graph, "input": inp, "stream_mode": ["values"]},
                             f"{outdir}/{graph}-runs-stream.sse")
            # The bridge's way: a background run, joined from its start.
            th2 = await sdk.threads.create()
            run = await sdk.runs.create(th2["thread_id"], graph, input=inp, stream_mode=["values"], stream_resumable=True)
            req_line = None
            async with hc.stream("GET", f"/threads/{th2['thread_id']}/runs/{run['run_id']}/stream",
                                 headers={"Last-Event-ID": "-1"}, timeout=120) as r:
                data = b"".join([c async for c in r.aiter_bytes()])
            open(f"{outdir}/{graph}-join-stream.sse", "wb").write(data)
            parts = [p async for p in sdk.runs.join_stream(th2["thread_id"], run["run_id"], last_event_id="-1")]
            with open(f"{outdir}/{graph}-join-stream.parts.jsonl", "w") as f:
                for p in parts:
                    f.write(json.dumps({"event": p.event, "id": p.id, "data": p.data}, default=str) + "\n")
            st = await sdk.runs.get(th2["thread_id"], run["run_id"])
            print(graph, "run status", st["status"], "raw bytes", len(data), "sdk parts", len(parts), flush=True)

asyncio.run(main(sys.argv[1]))
