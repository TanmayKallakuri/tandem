"""Text-only baseline (2 calls, haiku low): separates fixed CLI/API overhead from image cost."""
import asyncio, time, sys
sys.argv = ["x"]
import importlib.util
spec = importlib.util.spec_from_file_location("bct", "scripts/bench/bench_claude_turn.py")
src = open("scripts/bench/bench_claude_turn.py", encoding="utf-8-sig").read().split("asyncio.run(main())")[0]
ns = {}
exec(compile(src, "bct", "exec"), ns)
async def main():
    c = ns["ClaudeSDKClient"](options=ns["opts"]("claude-haiku-5-5", "low"))
    await c.connect()
    for i in (1, 2):
        t0 = time.perf_counter()
        await c.query("Reply with one word: what color is the sky?")
        ft = None
        async for m in c.receive_response():
            if isinstance(m, ns["StreamEvent"]) and ft is None:
                e = m.event
                if e.get("type") == "content_block_delta": ft = time.perf_counter() - t0
            if isinstance(m, ns["ResultMessage"]):
                api = m.duration_api_ms
        print(f"text-only haiku call{i}: first_text {ft:.2f}s total {time.perf_counter()-t0:.2f}s api_ms {api}")
    await c.disconnect()
asyncio.run(main())

