"""The try-outs as tests: ``TANDEM_REAL_MAC=1 python -m pytest tests/mac``. They open apps, move
the pointer and type, so not by accident."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_all

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("TANDEM_REAL_MAC") != "1",
    reason="drives the real Mac: set TANDEM_REAL_MAC=1 there")


@pytest.mark.parametrize("script", run_all.scripts(run_all.HERE, []), ids=lambda p: p.stem)
def test_live(script: Path) -> None:
    run_all.clean_up()
    outcome = run_all.run(script, run_all.ROOT, run_all.LIMIT_S)
    print("\n".join(outcome.lines))
    if outcome.result == "skip":
        pytest.skip("; ".join(outcome.lines)[:300])
    assert outcome.result == "ok"
