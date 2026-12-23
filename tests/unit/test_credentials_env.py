"""Which API key tandem picks up: a stray ANTHROPIC_API_KEY must not switch billing."""
from __future__ import annotations

import pytest

from tandem.host import credentials


@pytest.fixture
def no_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "read_stored_key", lambda: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env-test")


def test_env_key_is_ignored_unless_the_api_backend_was_chosen(no_stored: None) -> None:
    assert credentials.load_api_key() is None
    assert credentials.load_api_key(allow_env=True) == "sk-env-test"


def test_stored_key_wins_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "read_stored_key", lambda: "sk-stored")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env-test")
    assert credentials.load_api_key() == "sk-stored"
    assert credentials.load_api_key(allow_env=True) == "sk-stored"


def test_unreadable_store_falls_back_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> str:
        raise ValueError("corrupt blob")
    monkeypatch.setattr(credentials, "read_stored_key", broken)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert credentials.load_api_key() is None
    assert credentials.load_api_key(allow_env=True) is None
