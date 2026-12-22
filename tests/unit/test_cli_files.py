"""Pictures that Claude Code saves for tandem's sessions must not stay on disk."""

import asyncio
import re
from pathlib import Path

import pytest

from tandem import cli_files


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return tmp_path / "claude" / "projects"


def saved(home: Path, workdir: Path, name: str = "image-ab12.jpg", session: str = "s1") -> Path:
    folder = home / re.sub(r"[^a-zA-Z0-9]", "-", str(workdir)) / session / "tool-results"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"a picture of the screen")
    return folder / name


def test_deletes_tandems_pictures_and_the_empty_folders(home, tmp_path):
    a = saved(home, tmp_path / "work_dir")
    b = saved(home, tmp_path / "work_dir", "image-cd.png", "s2")
    assert cli_files.sweep(tmp_path / "work_dir") == 2
    assert not a.exists() and not b.exists() and not a.parent.parent.exists()


def test_leaves_everything_else_alone(home, tmp_path):
    mine = tmp_path / "workdir"
    others = [saved(home, tmp_path / "workdir2"), saved(home, tmp_path / "my-project"),
              saved(home, mine, "notes.txt")]
    assert cli_files.sweep(mine) == 0
    assert all(p.exists() for p in others)


def test_during_a_request_only_the_pictures_go(home, tmp_path):
    picture = saved(home, tmp_path / "w")
    assert cli_files.sweep(tmp_path / "w", tidy=False) == 1
    assert not picture.exists() and picture.parent.is_dir()


def test_nothing_there_is_fine(home, tmp_path):
    assert cli_files.sweep(tmp_path / "never-used") == 0


def test_a_long_path_is_found_by_its_shortened_name(home, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_files, "_NAME_MAX", 30)  # real ones don't fit in a Windows path here
    workdir = tmp_path / "workdir"
    name = re.sub(r"[^a-zA-Z0-9]", "-", str(workdir))[:30] + "-1x2y3z"
    picture = home / name / "s1" / "tool-results" / "image-1.jpg"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b"x")
    assert cli_files.sweep(workdir) == 1 and not picture.exists()


async def test_goes_while_the_request_is_still_running(home, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_files, "SWEEP_S", 0.01)
    async with cli_files.swept(tmp_path / "w"):
        picture = saved(home, tmp_path / "w")
        for _ in range(200):
            if not picture.exists():
                break
            await asyncio.sleep(0.01)
        assert not picture.exists()


async def test_and_when_the_request_fails(home, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_files, "SWEEP_S", 60)
    with pytest.raises(RuntimeError):
        async with cli_files.swept(tmp_path / "w"):
            await asyncio.sleep(0.05)  # the first sweep is over
            picture = saved(home, tmp_path / "w")
            raise RuntimeError("the connection broke")
    assert not picture.exists()
