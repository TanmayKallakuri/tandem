"""tandem.app, for PyInstaller. build_app.py runs it with a file that says where things are."""

import json
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

sys.path.insert(0, SPECPATH)
import app_contents as contents

told = json.loads(Path(sys.argv[1]).read_text("utf-8"))
sys.path.insert(0, told["src"])  # where the next lines look for tandem
whole = [name for package in contents.WHOLE_PACKAGES
         for name in collect_submodules(package, on_error="ignore")]
# Some packages ask for their own version, or find their parts by it.
metadata = [entry for name in told["shipped"] for entry in copy_metadata(name)]

found = Analysis(
    [str(Path(SPECPATH, "tandem_start.py"))],
    pathex=[told["src"], told["stand_in"]],
    hiddenimports=whole + list(contents.LIBRARIES),
    datas=metadata + collect_data_files("faster_whisper"),
    excludes=list(contents.NEVER),
)
exe = EXE(
    PYZ(found.pure), found.scripts, exclude_binaries=True, name="tandem", console=False,
    upx=False, target_arch=told["machine"],
)
folder = COLLECT(
    exe, [e for e in found.binaries if contents.wanted(e)],
    [e for e in found.datas if contents.wanted(e)], upx=False, name="tandem",
)
app = BUNDLE(
    folder, name="tandem.app", icon=told["icon"], bundle_identifier=contents.APP_ID,
    version=told["version"], info_plist=contents.info_plist(told["version"]),
)
