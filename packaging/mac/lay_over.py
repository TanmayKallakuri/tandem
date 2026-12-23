"""On the build Mac: lay the changes that came with the request over the checkout."""

import base64
import io
import json
import os
import tarfile
from pathlib import Path

event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
patch = event["inputs"].get("patch") or ""
if patch:
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(patch)), mode="r:gz") as tar:
        tar.extractall(".", filter="data")
        print(*tar.getnames(), sep="\n")
