"""Marks for tests that can't say anything on some computers."""

import importlib.util

import pytest

from tandem.names import MAC

windows_only = pytest.mark.skipif(MAC, reason="how it is on Windows; test_mac_*.py has the Mac's")
with_claude_code = pytest.mark.skipif(importlib.util.find_spec("claude_agent_sdk") is None,
                                      reason="needs the Agent SDK, which the Mac app leaves out")
