"""The browser login on a Mac, as far as it can be seen from any computer."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tandem import login, names


def load(monkeypatch: Any, machine: str = "arm64", *, mac: bool = True) -> ModuleType:
    """A second copy of `tandem.login`, read as a Mac or as Windows would read it, whichever
    of the two runs the test."""
    monkeypatch.setattr(names, "MAC", mac)
    monkeypatch.setattr("platform.machine", lambda: machine)
    name = "tandem._login_elsewhere"
    spec = importlib.util.spec_from_file_location(name, login.__file__)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("machine", "arch"), [("arm64", "arm64"), ("x86_64", "amd64")])
def test_each_processor_gets_its_own_pinned_tool(monkeypatch, machine, arch):
    windows = load(monkeypatch, mac=False)
    lg = load(monkeypatch, machine)
    assert lg.ANT_URL.endswith(f"/v{lg.ANT_VERSION}/ant_{lg.ANT_VERSION}_macos_{arch}.zip")
    pins = {lg.ANT_ZIP_SHA256, lg.ANT_EXE_SHA256}
    assert len(pins) == 2 and all(len(p) == 64 for p in pins)
    assert not pins & {windows.ANT_ZIP_SHA256, windows.ANT_EXE_SHA256}


def test_the_tool_is_unpacked_runnable_and_private(monkeypatch):
    lg = load(monkeypatch)
    modes: list[tuple[str, int]] = []
    monkeypatch.setattr(Path, "chmod", lambda self, mode: modes.append((self.name, mode)))
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as packed:
        packed.writestr("LICENSE", b"words")
        packed.writestr("ant", b"the tool")
    monkeypatch.setattr(lg, "ANT_ZIP_SHA256", hashlib.sha256(data.getvalue()).hexdigest())
    monkeypatch.setattr(lg, "ANT_EXE_SHA256", hashlib.sha256(b"the tool").hexdigest())
    exe = lg.get_ant(lambda _url: data.getvalue())
    assert exe.name == f"ant-{lg.ANT_VERSION}" and exe.read_bytes() == b"the tool"
    assert lg.find_ant() == exe
    assert [mode for _, mode in modes] == [0o700, 0o700]
    assert modes[0][0] == "tools" and modes[1][0].startswith("ant-")


def test_the_login_is_for_this_user_only(monkeypatch):
    lg = load(monkeypatch)
    modes: list[tuple[str, int]] = []
    monkeypatch.setattr(Path, "chmod", lambda self, mode: modes.append((self.name, mode)))
    folder = lg._side_folder("new-")
    for path, text in ((lg._config_file(folder), '{"authentication": {}}'),
                       (lg._tokens_file(folder), "{}")):
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
    lg._keep(folder)
    assert modes == [("login", 0o700), ("tandem.json", 0o600)]


def test_the_page_is_opened_with_open(monkeypatch):
    lg = load(monkeypatch)
    ran: list[list[str]] = []
    monkeypatch.setattr(lg.subprocess, "run", lambda command, **_kw: ran.append(command))
    lg._open_page("https://platform.claude.com/oauth/x")
    assert ran == [["/usr/bin/open", "https://platform.claude.com/oauth/x"]]


@pytest.mark.parametrize("error", [
    subprocess.CalledProcessError(1, "open"), subprocess.TimeoutExpired("open", 1),
    FileNotFoundError(),
])
def test_a_page_that_does_not_open_is_an_oserror(monkeypatch, error):
    lg = load(monkeypatch)

    def run(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(lg.subprocess, "run", run)
    with pytest.raises(OSError):
        lg._open_page("https://platform.claude.com/oauth/x")


def test_the_download_asks_macos_about_certificates(monkeypatch):
    truststore = pytest.importorskip("truststore")
    lg = load(monkeypatch)
    seen: dict[str, Any] = {}

    def urlopen(url, **kwargs):
        seen.update(kwargs)
        return io.BytesIO(b"file")

    monkeypatch.setattr(lg.urllib.request, "urlopen", urlopen)
    assert lg._fetch("https://example.invalid/") == b"file"
    assert isinstance(seen["context"], truststore.SSLContext)


def test_windows_is_left_alone(monkeypatch):
    lg = load(monkeypatch, mac=False)
    assert lg._trust() is None
    assert lg.ANT_URL.endswith("windows_amd64.zip")
