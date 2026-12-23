"""One tandem in the menu bar. A second start hands its request to the first and ends: two
would both react to the hotkey, to your hand on the mouse and to "Hey Claude".

The first one holds a lock on a file in tandem's own folder and listens on a socket next to it.
The lock ends with the process, however it ends, so whoever gets it may clear away the socket
file a crash left behind. Folder and files belong to one person: others can't ask.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
import os
import selectors
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .. import config

log = logging.getLogger(__name__)

SETUP, HELLO = "setup", "hello"  # what a second start can ask for
QUIT = "quit"  # asked before tandem is replaced or removed
_REQUESTS = (SETUP, HELLO, QUIT)
_NAME = "tandem-tray"
_PATH_MAX = 103  # bytes a socket's path may have on macOS, <sys/un.h>
_CS_DARWIN_USER_CACHE_DIR = 65538  # <unistd.h>: a short folder of this person's own
_CLAIM_TRIES = 5  # a start that is just looking holds the lock for a moment


def _socket_paths(name: str) -> list[Path]:
    """Where the socket may be, best first. A home folder's path can be too long for it, or be
    on a server that has no sockets."""
    folder = config.data_dir()
    paths = [folder / f"{name}.sock"]
    with contextlib.suppress(OSError, ValueError, AttributeError):
        if short := os.confstr(_CS_DARWIN_USER_CACHE_DIR):  # type: ignore[attr-defined,unused-ignore]
            which = hashlib.sha256(os.fsencode(folder / name)).hexdigest()[:16]
            paths.append(Path(short) / f"tandem-{which}.sock")
    return [p for p in paths if len(os.fsencode(p)) <= _PATH_MAX]


def _try_lock(name: str) -> int | None:
    """The open lock file, or None if another tandem holds it."""
    folder = config.data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    lock = os.open(folder / f"{name}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined,unused-ignore]
    except BlockingIOError:
        os.close(lock)
        return None
    except OSError as exc:  # some file servers have no locks
        log.warning("a second start may not find this one (%s)", exc)
    return lock


def _new_socket() -> socket.socket:
    # Datagrams: one that is sent stays until it is read, whether or not the sender does.
    return socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)  # type: ignore[attr-defined,unused-ignore]


def ask_running(request: str, name: str = _NAME) -> bool | None:
    """Pass ``request`` to the tandem that is already in the menu bar. False if there is none,
    None if there is one that can't be asked."""
    for path in _socket_paths(name):
        with contextlib.suppress(OSError), _new_socket() as sock:
            sock.setblocking(False)
            sock.sendto(request.encode(), str(path))
            return True
    try:
        lock = _try_lock(name)
    except OSError:
        return False
    if lock is None:
        return None
    os.close(lock)
    return False


def say_ready() -> None:
    """Nothing on a Mac waits to hear that tandem is on screen."""


class TrayServer:
    """The first tandem's side of it."""

    def __init__(self, name: str = _NAME) -> None:
        self._name = name
        self._on_request: Callable[[str], None] = lambda _request: None
        self._thread: threading.Thread | None = None
        self._lock: int | None = None
        self._socket: socket.socket | None = None
        self._path: Path | None = None
        self._stop, self._stopped = socket.socketpair()

    def claim(self) -> bool:
        """Become the one in the menu bar. False if there is one already. Requests that come in
        before serve() are kept."""
        if self._lock is not None:
            return True
        try:
            for left in reversed(range(_CLAIM_TRIES)):
                self._lock = _try_lock(self._name)
                if self._lock is not None:
                    break
                if not left:
                    return False
                time.sleep(0.02)
        except OSError as exc:  # better two of them than none
            log.warning("a second start may not find this one (%s)", exc)
            return True
        self._listen()
        return True

    def _listen(self) -> None:
        for path in _socket_paths(self._name):
            sock = _new_socket()
            try:
                path.unlink(missing_ok=True)  # a crash left it: the lock is ours
                sock.bind(str(path))
                path.chmod(0o600)
            except OSError as exc:
                log.debug("no socket at %s: %s", path.name, exc)
                sock.close()
                continue
            self._socket, self._path = sock, path
            return
        log.warning("a second start can't ask this one for anything")

    def serve(self, on_request: Callable[[str], None]) -> None:
        """Answer second starts from now on, on a thread of its own."""
        if self._thread is None and self._socket is not None:
            self._on_request = on_request
            self._thread = threading.Thread(target=self._wait, args=(self._socket,),
                                            name="tandem-tray-server", daemon=True)
            self._thread.start()

    def close(self) -> None:
        """From here on a new start finds nobody."""
        if self._thread is not None:
            self._stop.send(b"x")
            self._thread.join(timeout=3.0)
            self._thread = None
        if self._socket is not None:
            self._socket.close()
            self._socket = None
        if self._path is not None:  # before the lock goes, or it could be the next one's
            with contextlib.suppress(OSError):
                self._path.unlink()
            self._path = None
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None

    def _wait(self, sock: socket.socket) -> None:
        with selectors.DefaultSelector() as ready:
            ready.register(sock, selectors.EVENT_READ)
            ready.register(self._stopped, selectors.EVENT_READ)
            while True:
                if any(key.fileobj is self._stopped for key, _ in ready.select()):
                    self._stopped.recv(1)
                    return
                try:
                    request = sock.recv(64).decode(errors="replace")
                    if request in _REQUESTS:
                        self._on_request(request)
                except Exception:
                    log.exception("a second start's request failed")
