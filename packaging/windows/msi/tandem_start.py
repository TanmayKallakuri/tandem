"""How tandem.exe starts the installed tandem: pythonw.exe -I -m tandem_start.

pythonw has nowhere to print to, and a failure while loading happens before tandem's own log
exists. This writes it down.
"""

import os
import sys
import time
import traceback


def run() -> int:
    try:
        from tandem.__main__ import main

        return main()
    except SystemExit:
        raise
    except BaseException:
        logs = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                            "tandem", "logs")
        os.makedirs(logs, exist_ok=True)
        with open(os.path.join(logs, "startup.log"), "a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} tandem failed to start\n")
            traceback.print_exc(file=log)
        return 1


if __name__ == "__main__":
    sys.exit(run())
