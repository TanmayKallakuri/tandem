"""Claude turn latency via claude-agent-sdk (subscription auth). 8 short calls total.
Prints only numbers: never the screenshot or the window titles. Run with tandem .venv."""
from __future__ import annotations

import asyncio
import base64
import io
import os
import time

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, ResultMessage
from claude_agent_sdk.types import StreamEvent
from PIL import Image

from tandem import capture as cap
from tandem.brain import CLI_ARGS

scr = cap.MssScreen()
mon = scr.select_monitor_primary()
full = scr._grab_rgb(mon)


def jpeg(edge: int) -> bytes:
    k = edge / max(full.size)
    s = full.resize((round(full.width * k), round(full.height * k)), Image.Resampling.BILINEAR, reducing_gap=2.0)
    b = io.BytesIO(); s.save(b, "JPEG", quality=70)
    return b.getvalue()


IMG = {1280: jpeg(1280), 1024: jpeg(1024)}
ENV = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}  # stay on the plan
ENV["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
os.makedirs(os.path.join(os.environ["TEMP"], "tandem_bench_cwd"), exist_ok=True)
CWD = os.path.join(os.environ["TEMP"], "tandem_bench_cwd")


def opts(model, effort, thinking=None):
    kw = dict(tools=[], setting_sources=[], strict_mcp_config=True, include_partial_messages=True,
              system_prompt="You are a terse assistant. Answer in the fewest words.",
              model=model, effort=effort, env=ENV, cwd=CWD, permission_mode="dontAsk")
    if thinking is not None:
        kw["thinking"] = thinking
    kw["extra_args"] = {**CLI_ARGS, **kw.get("extra_args", {})}  # no session transcripts
    return ClaudeAgentOptions(**kw)


def msg(edge):
    data = base64.b64encode(IMG[edge]).decode()
    async def gen():
        yield {"type": "user", "message": {"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}},
            {"type": "text", "text": "Reply with one word: what app is in front?"}]},
            "parent_tool_use_id": None, "session_id": "default"}
    return gen()


async def one_turn(client, edge):
    t0 = time.perf_counter()
    await client.query(msg(edge))
    t_send = time.perf_counter() - t0
    first_ev = first_text = None
    api_ms = None
    usage = None
    async for m in client.receive_response():
        now = time.perf_counter() - t0
        if isinstance(m, StreamEvent):
            if first_ev is None:
                first_ev = now
            ev = m.event
            if first_text is None and ev.get("type") == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
                first_text = now
        elif isinstance(m, ResultMessage):
            api_ms = getattr(m, "duration_api_ms", None)
            usage = getattr(m, "usage", None)
    total = time.perf_counter() - t0
    return dict(send=t_send, first_event=first_ev, first_text=first_text, total=total, api_ms=api_ms,
                in_tok=(usage or {}).get("input_tokens"), cache_read=(usage or {}).get("cache_read_input_tokens"),
                cache_create=(usage or {}).get("cache_creation_input_tokens"))


def f(x):
    return "  n/a " if x is None else f"{x:6.2f}"


async def run_config(label, model, effort, edge, thinking=None):
    t0 = time.perf_counter()
    c = ClaudeSDKClient(options=opts(model, effort, thinking))
    await c.connect()
    conn = time.perf_counter() - t0
    print(f"[{label}] connect {conn:.2f}s", flush=True)
    warm = None
    for i in (1, 2):
        try:
            r = await one_turn(c, edge)
            warm = r["total"]
            print(f"[{label}] call{i} ({'cold' if i == 1 else 'warm'}) first_event {f(r['first_event'])}s "
                  f"first_text {f(r['first_text'])}s total {f(r['total'])}s api_ms {r['api_ms']} "
                  f"in_tok {r['in_tok']} cache_read {r['cache_read']} cache_create {r['cache_create']}", flush=True)
        except Exception as e:
            print(f"[{label}] call{i} ERROR {type(e).__name__}: {str(e)[:150]}", flush=True)
            break
    try:
        await c.disconnect()
    except Exception:
        pass
    return warm


async def main():
    print({k: len(v) // 1024 for k, v in IMG.items()}, "KB images")
    cfgs = {"a": ("claude-haiku-5-5", "low", None), "b": ("claude-sonnet-5-5", "low", None),
            "c": ("claude-sonnet-5-5", "low", {"type": "disabled"})}
    res = {}
    for k, lab in (("a", "a haiku-5-5 low 1280"), ("b", "b sonnet-5-5 low 1280"), ("c", "c sonnet-5-5 low nothink 1280")):
        m, e, th = cfgs[k]
        res[k] = await run_config(lab, m, e, 1280, th)
    good = {k: v for k, v in res.items() if v}
    best = min(good, key=good.get)
    m, e, th = cfgs[best]
    print("fastest warm:", best)
    await run_config(f"d (cfg {best}) 1024x640", m, e, 1024, th)


asyncio.run(main())
