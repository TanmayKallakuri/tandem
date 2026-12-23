"""On a real Mac: download Anthropic's login tool, check it, unpack it, ask for its version.

Nobody logs in, and no login file is read: the tool gets an empty folder of its own.
"""

from __future__ import annotations

import platform
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tandem import login as lg

failed = False


def check(ok: bool, what: str) -> None:
    global failed
    failed = failed or not ok
    print(f"{'ok' if ok else 'FAIL'} {what}", flush=True)


def run(command: list[str], folder: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, timeout=20,
                          stdin=subprocess.DEVNULL, env=lg._ant_env(folder), check=False)


def main() -> int:
    if sys.platform != "darwin":
        print("skip login tool: needs a Mac")
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        lg.data_dir = lambda: folder / "data"
        try:
            ant = lg.get_ant()  # both checksums are checked inside
        except (OSError, ValueError) as exc:
            check(False, f"download for {platform.machine()}: {type(exc).__name__}: {exc}")
            return 1
        check(True, f"download, checksums and unpack of {lg.ANT_URL.rsplit('/', 1)[1]}")
        check(lg.find_ant() == ant, "the copy is found again")
        modes = [path.stat().st_mode & 0o777 for path in (ant.parent, ant)]
        check(modes == [0o700, 0o700], f"owner only and runnable: {[oct(m) for m in modes]}")
        attributes = run(["/usr/bin/xattr", str(ant)], folder).stdout
        check("com.apple.quarantine" not in attributes, "not quarantined")
        signed = run(["/usr/bin/codesign", "--verify", "--strict", str(ant)], folder)
        check(signed.returncode == 0, f"signature holds {signed.stderr.strip()}".strip())
        try:
            done = run([str(ant), "--version"], folder)
        except (OSError, subprocess.SubprocessError) as exc:
            check(False, f"ant --version: {type(exc).__name__}")
        else:
            said = (done.stdout + done.stderr).strip()
            check(done.returncode == 0 and lg.ANT_VERSION in said,
                  f"ant --version ({done.returncode}): {said[:100]}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
