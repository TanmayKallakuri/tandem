"""Does an MCP tool's input stream to us while Claude is still writing it?

Prints the arrival time of every input_json_delta for an `act`-shaped tool call, and
the same for a plain-text JSON-lines answer, so we can see which one arrives
progressively (and could be executed step by step).
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    StreamEvent,
    create_sdk_mcp_server,
    tool,
)

MODEL = sys.argv[1] if len(sys.argv) > 1 else "claude-haiku-5-5"
VARIANT = sys.argv[2] if len(sys.argv) > 2 else "plain"  # plain | trimmed


@tool("act", "Run steps", {"type": "object", "properties": {
    "frame": {"type": "integer"},
    "actions": {"type": "array", "items": {"type": "object"}}},
    "required": ["frame", "actions"]})
async def act(args):
    return {"content": [{"type": "text", "text": "ok"}]}


async def run(prompt: str, label: str) -> None:
    env = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}  # stay on the plan
    extra = {}
    if VARIANT == "trimmed":
        from tandem.brain import CLI_ENV
        env.update(CLI_ENV)
        if "haiku" in MODEL:
            extra["thinking"] = {"type": "disabled"}
    opts = ClaudeAgentOptions(**extra,
        tools=[], setting_sources=[], strict_mcp_config=True, env=env,
        mcp_servers={"t": create_sdk_mcp_server(name="t", version="0", tools=[act])},
        allowed_tools=["mcp__t__act"], permission_mode="dontAsk",
        system_prompt="You are a test harness. Do exactly what is asked, no prose.",
        model=MODEL, effort="low", include_partial_messages=True, max_turns=2,
    )
    async with ClaudeSDKClient(options=opts) as client:
        t0 = time.perf_counter()
        await client.query(prompt)
        arrivals: list[tuple[float, str, int]] = []
        async for msg in client.receive_response():
            if isinstance(msg, StreamEvent):
                ev = msg.event
                if ev.get("type") == "content_block_delta":
                    d = ev.get("delta") or {}
                    kind = d.get("type", "")
                    size = len(d.get("partial_json", "") or d.get("text", ""))
                    arrivals.append((time.perf_counter() - t0, kind, size))
            elif isinstance(msg, ResultMessage):
                break
        print(f"\n== {label} ({MODEL}, {VARIANT}) ==")
        times = sorted({round(t, 2) for t, k, _ in arrivals if k in ("input_json_delta", "text_delta")})
        print("  delta arrival times (s):", times[:12])


async def main() -> None:
    steps = ", ".join(f'{{"action": "left_click", "coordinate": [{100 + 40 * i}, {200 + 10 * i}]}}'
                      for i in range(10))
    await run(f"Call the act tool once with frame 1 and exactly these 10 actions: [{steps}]",
              "tool input")
    await run("Write exactly these 10 lines and nothing else, one JSON object per line: "
              + steps.replace("}, {", "}\n{"), "plain text lines")


asyncio.run(main())
