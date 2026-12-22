"""Write down exactly which files the installer may download: py -3.13 lock_requirements.py

Asks PyPI what tandem needs today and records every package, also the indirect ones, with its
version and checksum. The installer takes nothing else, so a package that is changed or replaced
later doesn't reach anybody through tandem. Run it when a dependency in pyproject.toml changes.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUILD_TOOLS = ["build", "setuptools>=69"]  # what makes tandem's own wheel


def resolve(wanted: list[str]) -> dict[str, str]:
    """Package name -> its line in the requirements file."""
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "report.json"
        subprocess.run(
            [sys.executable, "-I", "-m", "pip", "install", "--dry-run", "--ignore-installed",
             "--only-binary", ":all:", "--quiet", "--disable-pip-version-check",
             "--report", str(report), *wanted], check=True)  # fmt: skip
        found = json.loads(report.read_text("utf-8"))["install"]
    lines = {}
    for item in found:
        name = item["metadata"]["name"].lower().replace("_", "-")
        source = item["download_info"]
        if not source["url"].startswith("https://files.pythonhosted.org/"):
            raise SystemExit(f"{name} doesn't come from PyPI: {source['url']}")
        checksum = source["archive_info"]["hashes"]["sha256"]
        lines[name] = f"{name}=={item['metadata']['version']} --hash=sha256:{checksum}"
    return lines


def main() -> None:
    project = tomllib.loads((HERE.parents[1] / "pyproject.toml").read_text("utf-8"))["project"]
    needed, gpu = project["dependencies"], project["optional-dependencies"]["gpu"]
    with ThreadPoolExecutor() as several:
        base, everything, tools = several.map(resolve, (needed, needed + gpu, BUILD_TOOLS))
    if any(everything.get(name) != line for name, line in base.items()):
        raise SystemExit("The graphics card files need other versions of the rest.")
    extra = {name: line for name, line in everything.items() if name not in base}
    for file, lines in (("requirements.txt", base), ("requirements-gpu.txt", extra),
                        ("requirements-build.txt", tools)):
        (HERE / file).write_text("\n".join(lines[n] for n in sorted(lines)) + "\n", "ascii")
        print(f"{file}: {len(lines)} packages")


if __name__ == "__main__":
    main()
