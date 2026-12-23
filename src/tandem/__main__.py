"""Command line.

    tandem                      tray app; press the hotkey and type what you want done
    tandem run "TASK"           do one task now, then exit
    tandem doctor [--claude]    check capture, UI Automation, input and (optionally) Claude
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from dataclasses import replace

from . import __version__
from .config import SPEED_NAMES, ConfigError, data_dir, load


def _doctor(with_claude: bool) -> int:
    from .capture import MssScreen
    from .inspect import UiaInspector
    from .win.dpi import make_dpi_aware

    ok = True

    def line(good: bool, label: str, detail: str) -> None:
        nonlocal ok
        ok &= good
        print(f"  [{'ok' if good else '!!'}] {label}: {detail}")

    make_dpi_aware()
    cfg = load()
    print(f"tandem {__version__} · speed {SPEED_NAMES[cfg.speed].lower()} "
          f"({'starts with ' if cfg.speed == 'auto' else ''}{cfg.model}, effort {cfg.effort})")
    screen = MssScreen(max_edge=cfg.max_image_edge, jpeg_quality=cfg.jpeg_quality)
    mons = screen.monitors()
    line(bool(mons), "monitors",
         ", ".join(f"{m.index}: {m.width}x{m.height}{'*' if m.is_primary else ''}" for m in mons))
    try:
        t = time.perf_counter()
        f = screen.capture()
        line(True, "capture",
             f"{f.width}x{f.height} frame, {len(f.jpeg) // 1024} KB, "
             f"{(time.perf_counter() - t) * 1000:.0f} ms")
    except Exception as exc:
        line(False, "capture", f"{exc} (is the screen locked?)")
    insp = UiaInspector()
    try:
        fg = insp.foreground()
        line(bool(fg.process_name), "UI Automation",
             f"front window {fg.window_title[:50]!r} ({fg.process_name or 'unknown'})")
    finally:
        insp.close()

    if with_claude and cfg.backend != "cli":
        from .login import saved_login
        from .onboarding import KeyCheck, check_key, check_login
        from .win.credentials import load_api_key

        what, found = "API key", None  # a free request either way
        if cfg.backend == "auto" and saved_login() is not None:
            what, found = "login", asyncio.run(check_login())
        elif key := load_api_key(allow_env=cfg.backend == "api"):
            found = asyncio.run(check_key(key))
        line(found is KeyCheck.OK, "Claude",
             "not connected yet; run tandem login or tandem set-api-key" if found is None else
             f"your {what} works" if found is KeyCheck.OK else f"{what} {found.value}")
    elif with_claude:
        print("  ... asking Claude Code for a one-word reply")
        try:
            print(f"  [ok] Claude: {asyncio.run(_claude_ping(cfg.model))!r}")
        except Exception as exc:
            line(False, "Claude", str(exc)[:200])
    print("all good" if ok else "some checks failed")
    return 0 if ok else 1


async def _claude_ping(model: str) -> str:
    from .brain import CLI_ARGS, HAS_SDK, NO_SDK, PLAN_ENV

    if not HAS_SDK:
        raise RuntimeError(NO_SDK)
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        TextBlock,
    )

    opts = ClaudeAgentOptions(tools=[], setting_sources=[], strict_mcp_config=True,
                              system_prompt="Reply with exactly one word.", model=model,
                              env=dict(PLAN_ENV), extra_args=dict(CLI_ARGS), max_turns=1)
    out: list[str] = []
    async with ClaudeSDKClient(options=opts) as client:
        await client.query("Say ready.")
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                out += [b.text for b in msg.content if isinstance(b, TextBlock)]
    return " ".join(out).strip()


def _install_crash_reporting(logdir) -> None:  # type: ignore[no-untyped-def]
    """Make every failure leave a trace in the log folder: uncaught errors in any thread go
    to tandem.log, native crashes and fatal errors dump every thread's stack to crash.log."""
    import faulthandler
    import threading

    crash = (logdir / "crash.log").open("a", encoding="utf-8")  # kept open on purpose
    faulthandler.enable(file=crash, all_threads=True)
    root = logging.getLogger("tandem")

    def thread_hook(args: threading.ExceptHookArgs) -> None:
        name = args.thread.name if args.thread is not None else "?"
        root.error("uncaught error in thread %s", name,
                   exc_info=args.exc_value if args.exc_value is not None else True)

    threading.excepthook = thread_hook
    sys.excepthook = lambda t, v, tb: root.critical("uncaught error", exc_info=(t, v, tb))


ONLY_HERE = ("Anthropic couldn't be told, so the login is deleted on this PC but may stay valid "
             "there until it runs out.")


def _other_choice(wanted: str) -> str:
    """Why tandem won't use the "key" or "login" that was just stored, or ""."""
    try:
        backend = load().backend
    except ConfigError:
        return ""  # starting tandem says what is wrong with the file
    uses = {"cli": "your Claude plan through Claude Code"}
    if wanted == "login":
        uses["api"] = "only an API key"
    return "" if backend not in uses else (
        f'Your settings say backend = "{backend}", so tandem keeps using {uses[backend]}. '
        "Choose the other way in Setup to switch.")


def _set_api_key(*, remove: bool) -> int:
    """Prompt for the key without echoing it, check it, store it. Never prints the key."""
    import getpass

    from .win import credentials

    if remove:
        print("removed" if credentials.delete_key() else "no stored key")
        return 0
    key = getpass.getpass("Anthropic API key (input hidden): ").strip()
    if not key.startswith("sk-ant-"):
        print("That doesn't look like an Anthropic API key (they start with sk-ant-).")
        return 2
    try:
        import anthropic

        anthropic.Anthropic(api_key=key, max_retries=0).models.list(limit=1)  # free check
    except Exception as exc:
        print(f"The key was rejected: {type(exc).__name__}. Nothing was stored.")
        return 1
    if not credentials.store_key(key):
        print("Couldn't write to Windows Credential Manager.")
        return 1
    if other := _other_choice("key"):
        print(f"Stored. {other}")
        return 0
    from .login import LogoutResult, log_out, saved_login

    if saved_login() is not None:  # it would come first, and the other account would pay
        out = log_out()
        if out is LogoutResult.STILL_THERE:
            print("Stored, but tandem couldn't log out of the account you logged in to in the "
                  "browser, and that one still pays. Quit tandem and run "
                  "tandem login --remove.")
            return 1
        print("Logged out of the account you logged in to in the browser.")
        if out is LogoutResult.ONLY_HERE:
            print(ONLY_HERE)
    print("Stored. tandem will use it from its next start.")
    return 0


def _login(*, remove: bool) -> int:
    """Log in to a Claude Console account in the browser, or out again."""
    import threading

    from .login import (
        LOGOUT_TIMEOUT_S,
        BrowserLogin,
        LoginResult,
        LogoutResult,
        log_out,
        login_dir,
    )
    from .onboarding import KeyCheck, check_login

    if remove:
        out = log_out()
        print({LogoutResult.DONE: "Logged out.", LogoutResult.ONLY_HERE: ONLY_HERE}.get(
            out, "The login couldn't be deleted. Quit tandem and retry."))
        return 1 if out is LogoutResult.STILL_THERE else 0
    print("Your browser opens Anthropic's login page. Finish there; Ctrl+C cancels.")
    attempt, results = BrowserLogin(), [LoginResult.FAILED]
    # In a thread: Windows doesn't let Ctrl+C interrupt the wait for the login tool.
    worker = threading.Thread(target=lambda: results.append(attempt.run()), daemon=True)
    shown = False
    try:
        worker.start()
        while worker.is_alive():
            worker.join(0.2)
            if attempt.page and not shown:
                shown = True
                print(f"If no page opened, open this one yourself:\n{attempt.page}")
    except KeyboardInterrupt:
        if not attempt.cancel():
            # It cleans up after itself, which can mean telling Anthropic about it.
            worker.join(LOGOUT_TIMEOUT_S + 5 if any(login_dir().glob("new-*")) else 1)
            print("Cancelled.")
            return 1
        worker.join()  # too late: it had just finished
    result = results[-1]
    if result is not LoginResult.OK:
        print(f"Not logged in: {result.value.replace('_', ' ')}.")
        return 1
    if asyncio.run(check_login()) is not KeyCheck.OK:
        print("You're logged in, but Claude didn't answer a test request. Try "
              "tandem doctor --claude in a minute.")
        return 1
    print(f"Logged in. {_other_choice('login') or 'tandem will use it from its next start.'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tandem", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"tandem {__version__}")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="log more, including what you say to tandem and what Claude writes")
    ap.add_argument("--voice", action="store_true",
                    help="start in voice conversation mode (always listening)")
    ap.add_argument("--at-login", action="store_true",
                    help="start quietly; Windows uses this when you let it start tandem")
    sub = ap.add_subparsers(dest="cmd")
    run = sub.add_parser("run", help="do one task now, then exit")
    run.add_argument("task")
    run.add_argument("--speed", choices=("auto", "fastest", "balanced", "careful", "default"),
                     help="how fast Claude works (default is the old name of balanced)")
    run.add_argument("--dry-run", action="store_true",
                     help="show what Claude would do without touching anything")
    run.add_argument("--stay", action="store_true", help="keep running after the task")
    key = sub.add_parser("set-api-key",
                         help="store your Anthropic API key in Windows Credential Manager")
    key.add_argument("--remove", action="store_true", help="delete the stored key")
    login = sub.add_parser("login", help="log in to your Claude Console account in the browser")
    login.add_argument("--remove", action="store_true", help="log out")
    sub.add_parser("setup", help="start tandem and open the setup window "
                                 "(also in the tray menu)")
    doc = sub.add_parser("doctor", help="check that everything works")
    doc.add_argument("--claude", action="store_true", help="also send Claude a one-word prompt")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")

    logdir = data_dir() / "logs"
    logdir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(logdir / "tandem.log", encoding="utf-8"),
                  logging.StreamHandler(sys.stderr)],
    )
    _install_crash_reporting(logdir)
    os.environ.pop("ANTHROPIC_LOG", None)  # the SDK would undo the next lines when it loads
    # Third-party debug logs print whole objects (qasync logs every Frame it hands back);
    # screen contents must never reach the log file.
    for noisy in ("qasync", "comtypes", "PIL", "asyncio", "anthropic", "httpx", "httpcore",
                  "httpx2", "httpcore2", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        cfg = load()
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    if args.cmd == "doctor":
        return _doctor(args.claude)
    if args.cmd == "set-api-key":
        return _set_api_key(remove=args.remove)
    if args.cmd == "login":
        return _login(remove=args.remove)
    if args.voice:
        cfg = replace(cfg, voice=replace(cfg.voice, enabled=True))

    from .app import run_app

    if args.cmd == "run":
        if args.speed:
            cfg = replace(cfg, speed="default" if args.speed == "balanced" else args.speed)
        if args.dry_run:
            cfg = replace(cfg, dry_run=True)
        return run_app(cfg, task=args.task, exit_when_done=not args.stay)
    return run_app(cfg, setup=args.cmd == "setup", greet=not args.at_login)


if __name__ == "__main__":
    raise SystemExit(main())
