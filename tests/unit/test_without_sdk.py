"""With an API key tandem runs without the Claude Agent SDK: only `backend = "cli"` needs it."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

NO_SDK = "import sys; sys.modules['claude_agent_sdk'] = None\n"


def _python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", NO_SDK + code], capture_output=True, text=True,
                          timeout=60)


def test_the_app_and_the_api_brain_load_without_it() -> None:
    done = _python("import tandem.app, tandem.api_brain, tandem.__main__\n"
                   "from tandem.api_brain import ApiBrain\nprint(ApiBrain.__name__)")
    assert done.stdout.strip() == "ApiBrain", done.stderr


def test_claude_code_without_it_says_what_to_install() -> None:
    done = _python("import asyncio\nfrom tandem.brain import Brain\n"
                   "b = Brain.__new__(Brain); b._connect_lock = asyncio.Lock(); b._client = None\n"
                   "try:\n    asyncio.run(b.connect())\nexcept RuntimeError as exc:\n"
                   "    print(exc)")
    assert "tandem[cli]" in done.stdout, done.stderr


def test_a_plain_install_does_not_pull_it_or_qts_web_browser() -> None:
    project = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text("utf-8"))
    needs = [d.split("==")[0].lower() for d in project["project"]["dependencies"]]
    assert "claude-agent-sdk" not in needs
    assert "pyside6" not in needs and "pyside6-essentials" in needs
    extras = project["project"]["optional-dependencies"]
    assert any(d.startswith("claude-agent-sdk==") for d in extras["cli"])
