# Measurement scripts

One-off timings from the speed work, kept so a number can be checked again. They are not
part of the app and nothing imports them. None of them moves the mouse or types. Run them
from the repo root with `.venv\Scripts\python scripts\bench\<name>.py`.

| Script | What it times |
| --- | --- |
| `bench_capture.py` | Each stage of taking a screenshot |
| `bench_backends.py` | Screen grabs through mss, dxcam and windows-capture (install the last one first) |
| `bench_uia_exec.py` | UI Automation lookups, and the executor with a dry-run driver |
| `bench_stt.py` | Speech models on the CPU, on synthesized sentences |
| `bench_claude_turn.py` | One Claude turn with a screenshot |
| `bench_claude_textonly.py` | One Claude turn without a screenshot, for comparison |
| `stream_probe.py` | Whether a tool call's input arrives while Claude is still writing it |

The last three use your own Claude Code sign-in. `bench_claude_turn.py` sends a picture of
your main screen, so check what is open before you run it. If you stop it halfway, Claude Code
may keep that picture in `~/.claude/projects`.
