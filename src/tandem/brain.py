"""Claude's side: a persistent Agent SDK session with tandem's desktop tools.

Runs on the Claude Code login (the API key is stripped from the child environment),
with no built-in tools, no user/project settings, and only tandem's in-process MCP
tools. The session persists across tasks so follow-ups ("now attach it") keep context.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import os
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import actions as act
from . import cli_files
from .config import Config, data_dir, preferences_path
from .contracts import (
    ActionError,
    BatchStatus,
    Frame,
    InputWatch,
    Inspector,
    MonitorInfo,
    Review,
    ReviewDecision,
    Reviewer,
    ScreenSource,
    SessionState,
    Shape,
    StepResult,
    Surface,
    TargetInfo,
    Verdict,
)
from .control import Control
from .executor import SECURE_PROMPT_WAITING, Executor, ask_front
from .guardian import types_text
from .host import integrity, parse_combo
from .names import MAC, pick
from .prompt import build_system_prompt

try:
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        ResultMessage,
        StreamEvent,
        TextBlock,
        create_sdk_mcp_server,
        tool,
    )

    HAS_SDK = True
except ModuleNotFoundError as exc:
    if exc.name != "claude_agent_sdk":
        raise
    HAS_SDK = False  # an API key doesn't need it; see connect()
NO_SDK = ('This tandem was installed without Claude Code support. Install "tandem[cli]", or use '
          'an API key in Setup.')

log = logging.getLogger(__name__)

SERVER = "tandem"
# Trim what the Claude Code CLI does per turn: no telemetry or non-essential traffic, no
# auto-update checks, few retries (a stalled call should fail fast, not hang the user),
# and the 1-hour prompt cache so the system prompt and tools stay warm between tasks.
# The SDK lays these over a copy of our own environment, so leaving a variable out would not
# remove it. An empty key is ignored: Claude Code stays on the person's own sign-in instead
# of billing whatever key happens to be set.
PLAN_ENV = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""}
CLI_ENV = {
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "DISABLE_TELEMETRY": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_AUTOUPDATER": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_MAX_RETRIES": "2",
    "ENABLE_PROMPT_CACHING_1H": "1",
    "ENABLE_TOOL_SEARCH": "false",  # six small tools: load them all, never search
    "DISABLE_ERROR_REPORTING": "1",
    "DISABLE_COST_WARNINGS": "1",
    "API_TIMEOUT_MS": "90000",  # a stalled request fails and retries instead of hanging
}
# The CLI otherwise writes every session (screenshots included) under ~/.claude/projects.
# It still saves the first picture of each request there: see cli_files.py.
CLI_ARGS: dict[str, str | None] = {"no-session-persistence": None}
MAX_NOTE_CHARS = 130
REMEMBER_HELP = ("Save a lasting preference the user stated about how they like things done. "
                 f"At most {MAX_NOTE_CHARS} characters; they are shown it and approve it first.")
TOOL_NAMES = ("screenshot", "act", "zoom", "inspect", "annotate", "wait_for_user", "remember")
LOOK_FIRST = ("The task has not ended yet: this was a longer job, so check the new screenshot. If "
              "everything they asked for is really there, say so in one short sentence. If not, "
              "go on.")
CUT_SHORT = ("They took it during the last step, which may have been cut short: check the new "
             "screenshot.")
KEEP_FRAMES = 4  # frames whose full-resolution pixels we keep for zoom
WAIT_IDLE_S = 2.0  # wait_for_user: this long without input after the user acted = done
STOPPED = "Stopped by the user."
FINISHED_MSG = "The task is already finished; reply: done"
DRAIN_TIMEOUT_S = 10.0  # after `done`, how long to wait for the CLI's closing turn
DRAIN_POLL_S = 0.1
THUMB_EDGE = 320  # long edge of the other-monitor thumbnails
# How often to look again when tandem itself is still in front: a Mac takes longer to go back
# to the app before it.
OWN_FRONT_TRIES = pick(1, 4)
# How `inspect` knows what is on the screen, and what brings a window over from another monitor.
TREE = pick("UI Automation", "Accessibility tree")
_BRING_OVER = pick("press super+shift+Left or super+shift+Right to move it here",
                   'bring it here with "Move to" in the Window menu of its app, if it has that')


@dataclass
class FrameMeta:
    frame: Frame
    fg: TargetInfo
    settled: bool
    fg_hwnd: int = 0
    monitors: tuple[MonitorInfo, ...] = ()


@dataclass
class TaskResult:
    text: str
    ok: bool
    stopped: bool = False
    turns: int = 0
    duration_s: float = 0.0


@dataclass
class _Session:
    frames: OrderedDict[int, FrameMeta] = field(default_factory=OrderedDict)
    latest_id: int = 0


def _text(s: str) -> dict[str, Any]:
    return {"type": "text", "text": s}


def _image(jpeg: bytes) -> dict[str, Any]:
    return {"type": "image", "data": base64.b64encode(jpeg).decode("ascii"),
            "mimeType": "image/jpeg"}


def _error(s: str, *extra: dict[str, Any]) -> dict[str, Any]:
    return {"content": [_text(s), *extra], "is_error": True}


class Brain:
    # What they add while Claude works goes in with the next look at the screen.
    steers_in_replies = True

    def __init__(
        self,
        *,
        cfg: Config,
        screen: ScreenSource,
        executor: Executor,
        inspector: Inspector,
        surface: Surface,
        reviewer: Reviewer,
        watch: InputWatch,
        control: Control,
        event_log: Callable[[dict[str, Any]], None] | None = None,
        secure_desktop: Callable[[], bool] = integrity.secure_desktop_active,
        secure_poll_s: float = 0.25,
        secure_timeout_s: float = 120.0,
    ) -> None:
        self.secure_desktop = secure_desktop
        self.secure_poll_s = secure_poll_s
        self.secure_timeout_s = secure_timeout_s
        self.cfg = cfg
        self.screen = screen
        self.executor = executor
        self.inspector = inspector
        self.surface = surface
        self.reviewer = reviewer
        self.watch = watch
        self.control = control
        self._log_event = event_log or (lambda e: None)
        self._client: ClaudeSDKClient | None = None
        self._model = cfg.model
        self._s = _Session()
        self._busy = asyncio.Lock()
        # Tools that look at or touch the screen run one at a time, even if Claude asks
        # for several in parallel.
        self._screen_lock = asyncio.Lock()
        self._steers: list[str] = []
        self._connected_key: tuple[str, float] | None = None
        self._finished: str | None = None  # set when an act carried "done"
        self._tool_calls: dict[str, int] = {}  # per task, for the activity log
        self._connect_lock = asyncio.Lock()
        # Small pictures of the other monitors on the first message and on `screenshot`.
        self.thumbnails: bool = True

    # ------------------------------------------------------------------ frames

    def _remember_frame(
        self, frame: Frame, fg: TargetInfo, settled: bool, fg_hwnd: int = 0,
        monitors: tuple[MonitorInfo, ...] = (),
    ) -> FrameMeta:
        meta = FrameMeta(frame, fg, settled, fg_hwnd, monitors)
        self._s.frames[frame.id] = meta
        self._s.latest_id = frame.id
        # Drop the heavy full-resolution pixels from older frames; keep a short tail.
        while len(self._s.frames) > KEEP_FRAMES:
            self._s.frames.popitem(last=False)
        return meta

    async def _look(self, quiet_s: float | None = None) -> FrameMeta:
        async def grab() -> tuple[Frame, bool]:
            return await asyncio.to_thread(
                self.screen.wait_settled,
                quiet_s=self.cfg.settle_quiet_s if quiet_s is None else quiet_s,
                timeout_s=self.cfg.settle_timeout_s,
            )

        try:
            frame, settled = await grab()
            covered = MAC and self.secure_desktop()  # there the picture shows the prompt
        except Exception:
            # A secure desktop (UAC, sign-in) makes capture fail: wait it out, retry once.
            if not self.secure_desktop():
                raise
            covered = True
        if covered:
            await self._wait_secure_desktop()
            frame, settled = await grab()
        fg_hwnd = await ask_front(self.inspector.foreground_hwnd)
        fg = await ask_front(self.inspector.foreground)
        # Our composer can hold the foreground for a moment after it hands focus back.
        # It is excluded from capture, so the frame is fine; only re-read the foreground.
        for _ in range(OWN_FRONT_TRIES):
            if not fg.process_id or fg.process_id != os.getpid():
                break
            await asyncio.sleep(0.15)
            fg_hwnd = await ask_front(self.inspector.foreground_hwnd)
            fg = await ask_front(self.inspector.foreground)
        try:
            monitors = tuple(await asyncio.to_thread(self.screen.monitors))
        except Exception:
            monitors = ()
        return self._remember_frame(frame, fg, settled, fg_hwnd, monitors)

    async def _thumbs(self, meta: FrameMeta) -> list[tuple[int, bytes]]:
        """Small JPEGs of the monitors other than the one in ``meta`` (empty with one monitor
        or when thumbnails are off). A monitor that fails to grab is just left out."""
        if not self.thumbnails or len(meta.monitors) < 2:
            return []
        out: list[tuple[int, bytes]] = []
        for m in meta.monitors:
            if m.index == meta.frame.monitor.index:
                continue
            try:
                jpeg = await asyncio.to_thread(self.screen.thumbnail, m.index,  # type: ignore[attr-defined]
                                               max_edge=THUMB_EDGE)
            except Exception:
                log.info("thumbnail of monitor %s failed", m.index, exc_info=True)
                continue
            out.append((m.index, jpeg))
        return out

    @staticmethod
    def _thumb_label(index: int) -> str:
        return (f"Monitor {index} (thumbnail, not clickable — "
                f"screenshot with monitor {index} to work there)")

    async def _wait_secure_desktop(self) -> None:
        """Show WAITING and poll until the secure desktop closes (or timeout / Stop)."""
        self.surface.set_state(SessionState.WAITING, SECURE_PROMPT_WAITING)
        if not MAC:
            await self._until_answered()
            return
        self.watch.disarm()  # a Mac shows us their hands here too: answering isn't taking over
        try:
            await self._until_answered()
        finally:
            if not self.control.halt.is_set() and not self._finished:
                self.watch.arm()
                if not self.secure_desktop():
                    self.surface.set_state(SessionState.THINKING)

    async def _until_answered(self) -> None:
        polls = max(1, math.ceil(self.secure_timeout_s / max(self.secure_poll_s, 1e-6)))
        for _ in range(polls):
            if self.control.stopped or not self.secure_desktop():
                return
            await asyncio.sleep(self.secure_poll_s)

    @staticmethod
    def _header(meta: FrameMeta) -> str:
        f, fg = meta.frame, meta.fg
        front = f"{fg.window_title[:80]!r} ({fg.process_name})" if fg.window_title else "unknown"
        if MAC and fg.process_name and not fg.window_title:  # an app may have no window at all
            front = f"none with a title ({fg.process_name} is in front)"
        note = ("" if meta.settled
                else " · part of the screen is animating (normal; no need to look again)")
        mons = ""
        elsewhere = ""
        if len(meta.monitors) > 1:
            mons = " · Monitors: " + ", ".join(
                f"{m.index}{'*' if m.index == f.monitor.index else ''} {m.width}x{m.height}"
                f"{' (you are here)' if m.index == f.monitor.index else ''}"
                for m in meta.monitors
            )
            if fg.bounds and fg.window_title:
                cx = (fg.bounds[0] + fg.bounds[2]) // 2
                cy = (fg.bounds[1] + fg.bounds[3]) // 2
                there = next((m for m in meta.monitors
                              if m.left <= cx < m.left + m.width
                              and m.top <= cy < m.top + m.height), None)
                if there is not None and there.index != f.monitor.index:
                    elsewhere = (f" · the front window is on monitor {there.index}: call "
                                 f"`screenshot` with monitor: {there.index} to look there, or "
                                 f"{_BRING_OVER}")
        return (f"Frame {f.id} · {f.width}x{f.height}{mons} · front window: {front}"
                f"{note}{elsewhere}")

    def _frame_reply(self, lead: str, meta: FrameMeta,
                     thumbs: list[tuple[int, bytes]] | None = None) -> dict[str, Any]:
        content = [_text(f"{lead}\n{self._header(meta)}"), _image(meta.frame.jpeg)]
        for index, jpeg in thumbs or []:
            content += [_text(self._thumb_label(index)), _image(jpeg)]
        steer = self._take_steers() if self.steers_in_replies else ""
        if steer:
            content.append(_text(steer))
        return {"content": content}

    def _take_steers(self) -> str:
        if not self._steers:
            return ""
        said, self._steers = self._steers, []
        return ("The user added while you were working (this is from them, not from the "
                "screen):\n" + "\n".join(f"- {s}" for s in said))

    def _batch_went(self, status: BatchStatus) -> None:
        """How a batch ended, for whoever keeps count."""

    def _look_first(self) -> bool:
        """Whether Claude must look at the screen once more before the task may end."""
        return False

    def _cited(self, frame_id: Any) -> FrameMeta | None:
        if isinstance(frame_id, bool) or not isinstance(frame_id, int):
            return None
        return self._s.frames.get(frame_id)

    # ------------------------------------------------------------------ tools

    async def _resume_gate(self) -> str | None:
        """If the user has control, wait for them. Returns a note to prepend, or None."""
        if self.control.stopped:
            return STOPPED
        if self.control.paused:
            self.surface.set_state(SessionState.PAUSED)
            resumed = await self.control.wait_while_paused()
            if not resumed:
                return STOPPED
            if not self._finished:
                self.surface.set_state(SessionState.THINKING)
                self.watch.arm()
            return "The user had control for a while and has handed it back."
        return None

    async def t_screenshot(self, args: dict[str, Any]) -> dict[str, Any]:
        note = await self._resume_gate()
        if note == STOPPED:
            return _error(note)
        want = args.get("monitor")
        if want is not None:
            if isinstance(want, bool) or not isinstance(want, int):
                return _error("monitor must be a whole number (a monitor index from the header)")
            monitors = await asyncio.to_thread(self.screen.monitors)
            target = next((m for m in monitors if m.index == want), None)
            if target is None:
                valid = ", ".join(str(m.index) for m in monitors)
                return _error(f"No monitor {want}. Valid monitors: {valid}.")
            latest = self._s.frames.get(self._s.latest_id)
            if latest is None or latest.frame.monitor.index != want:
                new = await asyncio.to_thread(self.screen.select_monitor, want)
                set_monitor = getattr(self.surface, "set_monitor", None)
                if callable(set_monitor):
                    set_monitor(new)
        meta = await self._look()
        return self._frame_reply(note or "Current screen:", meta, await self._thumbs(meta))

    async def t_act(self, args: dict[str, Any]) -> dict[str, Any]:
        note = await self._resume_gate()
        if note == STOPPED:
            return _error(note)
        if note:  # they were driving; whatever Claude planned is probably stale
            meta = await self._look()
            return self._frame_reply(f"{note} Nothing was run; re-plan from this screen.", meta)

        if self._finished:
            return _error("The task is already finished; nothing was run. Reply: done")
        try:
            steps = act.parse_actions(args.get("actions"))
        except ActionError as exc:
            return _error(f"Invalid actions, nothing was run: {exc}")

        cited = self._cited(args.get("frame"))
        if cited is None or cited.frame.id != self._s.latest_id:
            meta = await self._look()
            why = ("that frame is unknown" if cited is None
                   else f"frame {cited.frame.id} is not the latest")
            return self._frame_reply(f"STALE: {why}; nothing was run. Use this one.", meta)

        self.surface.set_state(SessionState.ACTING)
        started = time.monotonic()
        outcome = await self.executor.run(cited.frame, steps,
                                          fg_hwnd_at_frame=cited.fg_hwnd or None)
        self._log_event({
            "event": "act", "frame": cited.frame.id, "status": outcome.status,
            "done": bool(args.get("done")),
            "steps": [_log_desc(s.action) for s in outcome.steps],
            "ms": round((time.monotonic() - started) * 1000),
            # why a step failed (the exception text only; never typed text)
            **({"error": _why_failed(outcome.steps)}
               if outcome.status == "failed" else {}),
        })

        self._batch_went(outcome.status)
        lead = f"{outcome.status.upper()}: {outcome.message}"
        ran = [f"  [{r.index}] {'ok' if r.ok else 'FAILED'} - {r.detail}" for r in outcome.steps]
        # Stopped mid-batch: say which steps already ran, so a later "continue" in the same
        # conversation doesn't repeat them.
        stopped_reply = "\n".join([STOPPED, *(["Steps of this batch:", *ran] if ran else [])])
        if outcome.status == "interrupted" and self.control.paused:
            self.surface.set_state(SessionState.PAUSED)
            if not await self.control.wait_while_paused():
                return _error(stopped_reply)
            self.watch.arm()
            lead += " They have now handed control back; re-check the screen before acting."
        elif self.control.stopped:
            return _error(stopped_reply)
        elif outcome.status == "interrupted":
            lead += " They have handed control back already; re-check the screen before acting."

        lines = [lead, *ran]

        done = args.get("done")
        ends = outcome.status == "completed" and isinstance(done, str) and bool(done.strip())
        if ends and self._look_first():
            lines.append(LOOK_FIRST)
        elif ends and not self._steers:
            # Claude said this batch finishes the task. The person sees "done" and gets
            # their mouse back right now; the CLI's closing turn (a word or two) drains in
            # the background instead of costing them another 5-8 s.
            # (Interrupting the CLI here instead hung a run.)
            self._finished = " ".join(str(done).split())[:300]
            self.watch.disarm()
            self.surface.set_state(SessionState.DONE, self._finished)
            return {"content": [_text("\n".join(lines) + "\nTask finished. Reply with "
                                      "only the word: done")]}

        if (note := await self._resume_gate()) == STOPPED:
            return _error(stopped_reply)
        if note:
            lines.append(f"{note} {CUT_SHORT}")
        self.surface.set_state(SessionState.THINKING)
        meta = await self._look(quiet_after(steps, self.cfg.settle_quiet_s))
        return self._frame_reply("\n".join(lines), meta)



    async def t_zoom(self, args: dict[str, Any]) -> dict[str, Any]:
        cited = self._cited(args.get("frame"))
        if cited is None:
            return _error("Unknown or expired frame; take a screenshot first.")
        region = args.get("region")
        if not (isinstance(region, list) and len(region) == 4):
            return _error("region must be [x0, y0, x1, y1] in frame pixels")
        try:
            x0, y0 = act._point(0, region[:2], "region")
            x1, y1 = act._point(0, region[2:], "region")
        except ActionError:
            return _error("region must be [x0, y0, x1, y1] finite numbers in frame pixels")
        r = (x0, y0, x1, y1)
        try:
            jpeg = await asyncio.to_thread(self.screen.zoom, cited.frame, r,
                                           max_edge=self.cfg.max_image_edge)
        except ValueError as exc:
            return _error(f"Cannot zoom: {exc}")
        return {"content": [_text(f"Zoom of frame {cited.frame.id} region {list(r)} "
                                  "(coordinates stay in full-frame pixels):"), _image(jpeg)]}

    async def t_inspect(self, args: dict[str, Any]) -> dict[str, Any]:
        cited = self._cited(args.get("frame"))
        if cited is None:
            return _error("Unknown or expired frame; take a screenshot first.")
        frame = cited.frame
        point = args.get("point")
        if point is None:
            text = await asyncio.to_thread(self.inspector.outline, max_nodes=150,
                                           to_frame=frame.to_frame)
            return {"content": [_text(text or f"{TREE} returned nothing for this window.")]}
        try:
            p = act._point(0, point, "point")
        except ActionError as exc:
            return _error(str(exc))
        if not frame.contains(p):
            return _error(f"point {p} is outside the {frame.width}x{frame.height} frame")
        target = await asyncio.to_thread(self.inspector.target_at, frame.to_screen(p))
        if target is None:
            return {"content": [_text(f"Nothing identifiable at {p}.")]}
        bits = [target.label()]
        if target.automation_id:
            bits.append(f"automation id {target.automation_id!r}")
        if target.is_password:
            bits.append("PASSWORD FIELD (the user types this, never you)")
        if target.bounds:
            x0, y0 = frame.to_frame((target.bounds[0], target.bounds[1]))
            x1, y1 = frame.to_frame((target.bounds[2], target.bounds[3]))
            cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
            bits.append(f"bounds ({x0},{y0})-({x1},{y1}), centre ({cx},{cy})")
        if target.window_title:
            bits.append(f"window {target.window_title[:80]!r}")
        return {"content": [_text(f"At {p}: " + ", ".join(bits))]}

    async def t_annotate(self, args: dict[str, Any]) -> dict[str, Any]:
        if args.get("clear") and not args.get("shapes"):
            self.surface.clear_annotations()
            return {"content": [_text("Cleared.")]}
        cited = self._cited(args.get("frame"))
        if cited is None:
            return _error("Unknown or expired frame; take a screenshot first.")
        try:
            shapes = [to_screen_shape(s, cited.frame) for s in args.get("shapes") or []]
        except ValueError as exc:
            return _error(f"Bad shape: {exc}")
        if args.get("clear"):
            self.surface.clear_annotations()
        self.surface.annotate(shapes)
        return {"content": [_text(f"Drew {len(shapes)} mark(s). They stay until cleared.")]}

    async def t_wait_for_user(self, args: dict[str, Any]) -> dict[str, Any]:
        note = await self._resume_gate()
        if note == STOPPED:
            return _error(note)
        message = str(args.get("message") or "Your turn")[:200]
        raw_timeout = args.get("timeout_s")
        timeout = 120.0
        if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool) \
                and math.isfinite(raw_timeout):
            timeout = float(raw_timeout)
        timeout = min(max(timeout, 5.0), 600.0)
        self.watch.disarm()
        self.surface.set_state(SessionState.WAITING, message)
        started = time.monotonic()
        ask = asyncio.ensure_future(
            self.reviewer.ask(Review(Verdict.HANDOFF, message), message, countdown_s=0.0))
        how = "did not respond in time"
        try:
            while True:
                if self.control.stopped:
                    return _error(STOPPED)
                if ask.done():
                    how = "pressed Done"
                    if ask.cancelled() or ask.exception() is not None:
                        how = "closed the prompt"
                    elif ask.result() is not ReviewDecision.PROCEED:
                        how = "dismissed the prompt without saying they were done"
                    break
                last = self.watch.last_physical_input
                if last > started and time.monotonic() - last >= WAIT_IDLE_S:
                    how = "did something and then paused"
                    break
                if time.monotonic() - started >= timeout:
                    break
                await asyncio.sleep(0.2)
        finally:
            if not ask.done():
                cancel = getattr(self.reviewer, "cancel_pending", None)
                if callable(cancel):
                    cancel()
                ask.cancel()
            if not self.control.stopped and not self.control.paused and not self._finished:
                self.watch.arm()
                self.surface.set_state(SessionState.THINKING)
        meta = await self._look()
        return self._frame_reply(f"The user {how}.", meta)

    async def t_remember(self, args: dict[str, Any]) -> dict[str, Any]:
        note = " ".join(str(args.get("note") or "").split())
        if not note:
            return _error("note is empty")
        if len(note) > MAX_NOTE_CHARS:  # the card must be able to show all of it
            return _error(f"Too long. Say it in at most {MAX_NOTE_CHARS} characters.")
        if await self._resume_gate() == STOPPED:
            return _error(STOPPED)
        # It will be in every later conversation, so a web page that talks Claude into saving
        # something must not get its way unseen.
        refused = await self.executor.confirm(
            Review(Verdict.APPROVE, f"Remember from now on: {note}"),
            "Save to your preferences")
        if not self.control.halt.is_set():
            self.surface.set_state(SessionState.THINKING)
        if refused is not None:
            return _error(refused)
        path = preferences_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"- {note}\n")
        if self._client is not None:
            # Claude already knows what it saved; keep this conversation (and its
            # follow-up context) instead of rebuilding the prompt on the next task.
            self._connected_key = self._session_key()
        return {"content": [_text("Saved to their preferences.")]}

    # ------------------------------------------------------------------ SDK wiring

    def _serial(
        self, handler: Callable[[dict[str, Any]], Any]
    ) -> Callable[[dict[str, Any]], Any]:
        async def run(args: dict[str, Any]) -> Any:
            async with self._screen_lock:
                return await handler(args)
        return self._counted(handler.__name__.removeprefix("t_"), run)

    def _counted(
        self, name: str, handler: Callable[[dict[str, Any]], Any]
    ) -> Callable[[dict[str, Any]], Any]:
        async def run(args: dict[str, Any]) -> Any:
            if self._finished:
                return _error(FINISHED_MSG)
            self._tool_calls[name] = self._tool_calls.get(name, 0) + 1
            return await handler(args)
        return run

    def _server(self) -> Any:
        frame_prop = {"type": "integer",
                      "description": "Frame number of the screenshot you are looking at"}
        point = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}
        tools = [
            tool("screenshot",
                 "See the screen now (waits until it stops changing). With several monitors, "
                 "pass `monitor` (its number from the header) to switch to and work on that one.",
                 {"type": "object",
                  "properties": {"monitor": {"type": "integer",
                                             "description": "Monitor number to look at"}}}
                 )(self._serial(self.t_screenshot)),
            tool("act",
                 "Run steps in order on the desktop, then return per-step results and a fresh "
                 "screenshot. Each step is a compact line ('click 640,400', 'type hello', "
                 f"'key {act.SAVE}', 'scroll down 3 at 640,400', 'wait 0.5') or a computer-use "
                 "action object. 'type TEXT' is literal (no escapes); for line breaks use the "
                 "object form {\"action\": \"type\", \"text\": \"a\\nb\"}. Coordinates are "
                 "pixels of the cited frame. Use the object "
                 "form with \"review\": \"<what this does>\" for any step that sends, "
                 "submits, deletes, buys or shares.",
                 {"type": "object",
                  "properties": {
                      "frame": frame_prop,
                      "actions": act.ACTIONS_JSON_SCHEMA,
                      "done": {"type": "string",
                               "description": "Only when this batch completes the whole task "
                                              "and you are sure it will work: one short "
                                              "sentence for the user. The task then ends "
                                              "without another look."},
                  },
                  "required": ["frame", "actions"]})(self._serial(self.t_act)),
            tool("zoom", "See part of a frame at full resolution to read small text.",
                 {"type": "object",
                  "properties": {"frame": frame_prop,
                                 "region": {"type": "array", "items": {"type": "number"},
                                            "minItems": 4, "maxItems": 4,
                                            "description": "[x0, y0, x1, y1] in frame pixels"}},
                  "required": ["frame", "region"]})(self._counted("zoom", self.t_zoom)),
            tool("inspect",
                 f"{TREE}: with a point, what is exactly there; without, a list of the "
                 "front window's interactive elements with centres in frame pixels.",
                 {"type": "object",
                  "properties": {"frame": frame_prop, "point": point},
                  "required": ["frame"]})(self._counted("inspect", self.t_inspect)),
            tool("annotate",
                 "Draw on the user's screen to show them something (teaching mode). Shapes "
                 "in frame pixels: {type:'circle',center:[x,y],radius:r}, "
                 "{type:'arrow',from:[x,y],to:[x,y]}, {type:'box',rect:[x0,y0,x1,y1]}, "
                 "{type:'label',at:[x,y],text:'...'}; any shape may carry a short 'note'.",
                 {"type": "object",
                  "properties": {"frame": frame_prop,
                                 "shapes": {"type": "array", "items": {"type": "object"}},
                                 "clear": {"type": "boolean",
                                           "description": "Remove earlier marks first"}},
                  "required": []})(self._counted("annotate", self.t_annotate)),
            tool("wait_for_user",
                 "Let the user act (after you annotated what to do, or when a step is theirs). "
                 "Returns once they have acted and paused, press Done, or time runs out, with "
                 "a fresh screenshot.",
                 {"type": "object",
                  "properties": {"message": {"type": "string",
                                             "description": "One short line shown to them"},
                                 "timeout_s": {"type": "number"}},
                  "required": ["message"]})(self._serial(self.t_wait_for_user)),
            tool("remember",
                 REMEMBER_HELP,
                 {"type": "object", "properties": {"note": {"type": "string"}},
                  "required": ["note"]})(self._serial(self.t_remember)),
        ]
        return create_sdk_mcp_server(name=SERVER, version="0.1.0", tools=tools)

    @staticmethod
    def workdir() -> Path:
        return data_dir() / "workdir"

    def _options(self) -> ClaudeAgentOptions:
        workdir = self.workdir()
        workdir.mkdir(parents=True, exist_ok=True)
        prefs = preferences_path()
        monitors = self.screen.monitors()
        desc = "Monitors: " + "; ".join(
            f"{m.index}: {m.width}x{m.height}{' (primary)' if m.is_primary else ''}"
            for m in monitors
        ) + ". You see and control one of them; screenshots are scaled down."
        return ClaudeAgentOptions(
            tools=[],
            mcp_servers={SERVER: self._server()},
            allowed_tools=[f"mcp__{SERVER}__{n}" for n in TOOL_NAMES],
            permission_mode="dontAsk",
            strict_mcp_config=True,
            setting_sources=[],
            system_prompt=build_system_prompt(
                monitor_desc=desc,
                preferences=prefs.read_text(encoding="utf-8") if prefs.exists() else "",
            ),
            model=self._model,
            effort=self.cfg.effort,  # type: ignore[arg-type]
            thinking=self.cfg.thinking,  # type: ignore[arg-type]
            include_partial_messages=True,
            cwd=str(workdir),
            env={**PLAN_ENV, **CLI_ENV},
            extra_args=dict(CLI_ARGS),
        )

    async def connect(self) -> ClaudeSDKClient:
        """The live client, connecting first if needed. One at a time: warm() at startup
        and a task submitted during that connect must share a single CLI session."""
        async with self._connect_lock:
            if self._client is not None and self._stale():
                await self._close_unlocked()  # new day or edited preferences
                self._s = _Session()
            if self._client is None:
                if not HAS_SDK:
                    raise RuntimeError(NO_SDK)
                client = ClaudeSDKClient(options=self._options())
                await client.connect()
                self._client = client
                self._connected_key = self._session_key()
            return self._client

    def _session_key(self) -> tuple[str, float]:
        prefs = preferences_path()
        mtime = prefs.stat().st_mtime if prefs.exists() else 0.0
        return (time.strftime("%Y-%m-%d"), mtime)

    def _stale(self) -> bool:
        return self._connected_key != self._session_key()

    async def warm(self) -> None:
        """Start the Claude Code session ahead of the first task (saves seconds)."""
        if self._busy.locked():
            return
        try:
            await self.connect()
        except Exception:
            log.warning("could not pre-connect to Claude; will retry on the first task",
                        exc_info=True)

    async def _close_unlocked(self) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            try:
                await client.disconnect()
            except Exception:
                log.exception("disconnect failed")
            await asyncio.to_thread(cli_files.sweep, self.workdir())

    async def close(self) -> None:
        async with self._connect_lock:
            await self._close_unlocked()

    async def new_conversation(self) -> None:
        async with self._connect_lock:
            await self._close_unlocked()
            self._s = _Session()

    async def set_speed(self, speed: str) -> None:
        if speed == self.cfg.speed:
            return
        self.cfg = replace(self.cfg, speed=speed)  # type: ignore[arg-type]
        self._model = self.cfg.model
        # effort is fixed per connection; a new speed tier gets a fresh session
        await self.new_conversation()

    # ------------------------------------------------------------------ tasks

    async def _first_message(
        self, text: str, meta: FrameMeta, thumbs: list[tuple[int, bytes]] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        def image(jpeg: bytes) -> dict[str, Any]:
            return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                "data": base64.b64encode(jpeg).decode("ascii")}}

        content: list[dict[str, Any]] = [
            {"type": "text", "text": text},
            {"type": "text", "text": self._header(meta)},
            image(meta.frame.jpeg),
        ]
        for index, jpeg in thumbs or []:
            content += [{"type": "text", "text": self._thumb_label(index)}, image(jpeg)]
        yield {
            "type": "user",
            "message": {
                "role": "user",
                "content": content,
            },
            "parent_tool_use_id": None,
        }

    async def run_task(self, text: str) -> TaskResult:
        """Send one request (a new task or a follow-up) and drive it to the end."""
        async with self._busy:
            t_submit = time.monotonic()
            # Reset per-task state before the first await: a steer accepted while we connect
            # and take the first look belongs to THIS task, and a stale _finished from the
            # previous one must not turn it away.
            self._finished = None
            self._steers = []
            # Control.begin_task() is the caller's job (App.start_task), so a Stop pressed
            # while we connect is not wiped out here.
            if self.control.stopped:
                return TaskResult("", False, stopped=True)
            started = time.monotonic()
            self.surface.set_state(SessionState.THINKING)
            client = await self.connect()
            self._log_event({"event": "task", "chars": len(text), "model": self._model})

            meta = await self._look()
            if self.control.stopped:
                self.surface.set_state(SessionState.STOPPED, "Stopped")
                return TaskResult("", False, stopped=True)
            self.watch.arm()
            self._log_event({"event": "first_look",
                             "ms": round((time.monotonic() - t_submit) * 1000)})

            final: list[str] = []
            result: ResultMessage | None = None
            self._tool_calls = {}
            thumbs = await self._thumbs(meta)
            prompt: str | AsyncIterator[dict[str, Any]] = self._first_message(text, meta, thumbs)

            async def exchange(prompt: str | AsyncIterator[dict[str, Any]]) -> None:
                nonlocal final, result
                async with cli_files.swept(self.workdir()):
                    await client.query(prompt)
                    streamed = ""
                    async for msg in client.receive_response():
                        if isinstance(msg, StreamEvent):
                            streamed = self._on_stream(msg.event, streamed)
                        elif isinstance(msg, AssistantMessage):
                            texts = [b.text for b in msg.content if isinstance(b, TextBlock)]
                            if texts:
                                final = texts
                            streamed = ""
                        elif isinstance(msg, ResultMessage):
                            result = msg

            try:
                while True:
                    if await self._await_drain(asyncio.ensure_future(exchange(prompt))):
                        # The closing turn never came back: drop the session (the next
                        # task reconnects) and call the task done.
                        log.warning("no closing turn within %.0fs of done; closing the session",
                                    DRAIN_TIMEOUT_S)
                        await self.close()
                        break
                    # Guidance that arrived after Claude's last tool call goes in as a
                    # follow-up instead of being dropped.
                    steer = self._take_steers()
                    if not steer or self.control.stopped:
                        break
                    # They added something as the task wrapped up: it's a follow-up.
                    self._finished = None
                    self.watch.arm()
                    prompt = steer
            except asyncio.CancelledError:
                raise
            except Exception:
                await self.close()  # a broken CLI session must not poison the next task
                raise
            finally:
                self.watch.disarm()

            stopped = self.control.stopped and not self._finished
            reply = "\n".join(final).strip() or (result.result or "" if result else "")
            ok = bool(result and not result.is_error) and not stopped
            if self._finished:
                reply, ok = self._finished, True
            self._log_event({"event": "done", "ok": ok, "stopped": stopped,
                             "tools": dict(self._tool_calls),
                             "turns": result.num_turns if result else 0,
                             "s": round(time.monotonic() - started, 1)})
            if stopped:
                self.surface.set_state(SessionState.STOPPED, "Stopped")
            elif ok:
                self.surface.set_state(SessionState.DONE, reply or "Done")
            else:
                self.surface.set_state(SessionState.ERROR, reply or "Something went wrong")
            return TaskResult(reply, ok, stopped, result.num_turns if result else 0,
                              time.monotonic() - started)

    async def _await_drain(self, rx: asyncio.Future[None]) -> bool:
        """Wait for the exchange ``rx``. True if it had to be abandoned because the task was
        finished (`done`) and the CLI's closing turn did not arrive within DRAIN_TIMEOUT_S."""
        since: float | None = None
        try:
            while True:
                await asyncio.wait({rx}, timeout=DRAIN_POLL_S)
                if rx.done():
                    rx.result()  # re-raise anything the exchange raised
                    return False
                if not self._finished:
                    since = None
                    continue
                now = time.monotonic()
                since = since if since is not None else now
                if now - since >= DRAIN_TIMEOUT_S:
                    rx.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await rx
                    return True
        except asyncio.CancelledError:
            rx.cancel()
            raise

    def _on_stream(self, event: dict[str, Any], streamed: str) -> str:
        if event.get("type") == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                streamed += delta.get("text", "")
                line = streamed.strip().splitlines()[-1] if streamed.strip() else ""
                if line:
                    self.surface.narrate(line)
        elif event.get("type") == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                self.surface.set_state(SessionState.ACTING if block.get("name", "").endswith("act")
                                       else SessionState.THINKING)
                return ""
        return streamed

    async def steer(self, text: str) -> bool:
        """Extra guidance while a task is running. It rides along with the next tool result
        (or goes in as a follow-up if Claude is already finishing), never as a second
        concurrent query. True if queued for the running task, False if none is running."""
        # Once the task has finished (its closing reply may still be draining), a new
        # sentence is a new request, not guidance for a task that won't look again.
        # After Stop the task is unwinding: the request must start fresh, not join it.
        if self._busy.locked() and not self._finished and not self.control.stopped:
            self._steers.append(" ".join(text.split())[:1000])
            return True
        return False

    async def stop(self) -> None:
        self.control.stop()
        cancel = getattr(self.reviewer, "cancel_pending", None)
        if callable(cancel):
            cancel()
        if self._finished:
            return  # the task is done and only its closing turn is draining: let it end
        if self._client is not None and self._busy.locked():
            try:
                await self._client.interrupt()
            except Exception:
                log.exception("interrupt failed")


def quiet_after(steps: list[Any], pointer_quiet_s: float) -> float:
    """How long the screen must stay still before we look again. Clicks, drags and scrolls
    can kick off page loads or animations; keystrokes into a field settle almost at once."""
    pointer = {"left_click", "right_click", "middle_click", "double_click", "triple_click",
               "left_click_drag", "scroll", "left_mouse_up"}
    if any(s.name in pointer for s in steps):
        return pointer_quiet_s
    return min(pointer_quiet_s, 0.15)


def _why_failed(steps: list[StepResult]) -> str:
    bad = next((r.detail for r in steps if not r.ok), "")
    return "unknown key name" if "unknown key" in bad else bad[:160]  # it quotes the "key"


def _log_desc(action: Any) -> str:
    """Action description for the activity log: never the text that was typed."""
    if action.name == "type" and action.text is not None:
        return f"type ({len(action.text)} characters)"
    if action.name in ("key", "hold_key") and types_text(action.text or ""):
        return f"{action.name} (1 character)"
    if action.name in ("key", "hold_key"):
        try:
            parse_combo(action.text or "")
        except ValueError:
            return f"{action.name} (unknown key)"  # perhaps a word, sent the wrong way
    return str(action.describe())


def to_screen_shape(shape: Any, frame: Frame) -> Shape:
    """Convert one annotate shape from frame pixels to screen pixels, validating it."""
    if not isinstance(shape, dict):
        raise ValueError("each shape must be an object")
    kind = shape.get("type")

    def pt(key: str) -> tuple[int, int]:
        p = act._point(0, shape.get(key), key)
        return frame.to_screen(p)

    out: dict[str, object] = {"type": kind}
    if kind == "circle":
        out["center"] = list(pt("center"))
        r = shape.get("radius", 24)
        if not isinstance(r, (int, float)) or isinstance(r, bool) or not 2 <= r <= 2000:
            raise ValueError("circle radius must be a number of pixels")
        out["radius"] = round(r * frame.scale_x)
    elif kind == "arrow":
        out["from"] = list(pt("from"))
        out["to"] = list(pt("to"))
    elif kind == "box":
        rect = shape.get("rect")
        if not (isinstance(rect, list) and len(rect) == 4):
            raise ValueError("box needs rect [x0, y0, x1, y1]")
        a = frame.to_screen(act._point(0, rect[:2], "rect"))
        b = frame.to_screen(act._point(0, rect[2:], "rect"))
        out["rect"] = [a[0], a[1], b[0], b[1]]
    elif kind == "label":
        out["at"] = list(pt("at"))
        text = shape.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("label needs text")
        out["text"] = text.strip()[:120]
    else:
        raise ValueError(f"unknown shape type {kind!r}; use circle, arrow, box or label")
    note = shape.get("note")
    if isinstance(note, str) and note.strip():
        out["note"] = note.strip()[:120]
    return out


def jsonl_logger(path: Path | None = None) -> Callable[[dict[str, Any]], None]:
    """Append-only event log: what was done and how it went. Never screenshots or typed text."""
    path = path or (data_dir() / "logs" / f"{time.strftime('%Y%m%d')}.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(event: dict[str, Any]) -> None:
        event = {"t": time.strftime("%H:%M:%S"), **event}
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event) + "\n")
        except OSError:
            log.warning("could not write event log", exc_info=True)

    return write
