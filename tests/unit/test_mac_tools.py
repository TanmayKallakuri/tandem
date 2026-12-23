"""The Mac's own tools: the name checker, the runner of the try-outs, and how the try-out of the
whole tells whether a mark is in a picture. All of it works anywhere."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from tandem.contracts import MonitorInfo
from tandem.ui import ink
from tandem.ui.overlay import STROKE_W

ROOT = Path(__file__).resolve().parents[2]


def tool(path: str):
    spec = importlib.util.spec_from_file_location(Path(path).stem, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check_names = tool("packaging/mac/check_names.py")
run_all = tool("tests/mac/run_all.py")
live_whole = tool("tests/mac/live_whole.py")

# ------------------------------------------------------------------ check_names

METADATA = '''
misc = {}
constants = """$NSFooName$NSFooSize@{CGSize=dd}$"""
enums = """$kFooOne@1$kFooTwo@-2$"""
misc.update({"FooKind": NewType("FooKind", int), "kAXFooRole": "AXFoo"})
functions = {
    "FooPost": (b"vI^{__CGEvent=}",),
    "FooAsk": (b"i^{__AXUIElement=}^{__CFString=}^@", "", {"arguments": {2: {}}}),
    "FooWith": (b"v@@?{CGRect={CGPoint=dd}{CGSize=dd}}", "", {}),
    "FooLog": (b"v@", "", {"variadic": True}),
}
cftypes = [("FooRef", b"^{__Foo=}", "FooGetTypeID", None)]
r = objc.registerMetaDataForSelector
r(b"NSFoo", b"openURL:options:", {"retval": {"type": "Z"}})
'''
INIT = '''
def _setup():
    dir_func, getattr_func = objc.createFrameworkDirAndGetattr(
        name="Foo", parents=(Bar,), metadict={})

    global FooMask

    def FooMask(kind):
        return 1 << kind
'''


@pytest.fixture
def frameworks(tmp_path):
    for name, metadata, init in (("HIServices", METADATA, INIT), ("Bar", "enums = '$kBar@3$'", "")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "_metadata.py").write_text(metadata, encoding="utf-8")
        (tmp_path / name / "__init__.py").write_text(init, encoding="utf-8")
    return check_names.Frameworks(tmp_path, None)


def problems(source, frameworks, installed=("applicationservices",)):
    return [what for _, what in check_names.check(source, frameworks, set(installed)).problems]


def test_names_that_exist_are_fine(frameworks):
    assert problems("""
import HIServices as H
from HIServices import FooPost, NSFoo, kBar
H.NSFooName, H.kFooTwo, H.FooKind, H.FooRef, H.FooMask(3), H.kAXFooRole
FooPost(0, None)
H.FooAsk(1, "x", None)
H.FooWith(1, print, ((0, 0), (1, 1)))
H.FooLog("%d", 1)
NSFoo.alloc().openURL_options_(1, 2)
""", frameworks) == []


@pytest.mark.parametrize("line, wrong", [
    ("H.FooPosst(0, None)", "HIServices.FooPosst isn't there"),
    ("from HIServices import kFooThree", "HIServices.kFooThree isn't there"),
    ("H.FooAsk(1, 'x')", "HIServices.FooAsk takes 3 arguments, not 2"),
    ("H.NSFoo.openURL_options_(1)", "openURL_options_ has 2 underscores for 1 arguments"),
])
def test_mistakes_are_found(frameworks, line, wrong):
    assert problems(f"import HIServices as H\n{line}", frameworks) == [wrong]


def test_a_framework_nobody_installs_is_found(frameworks):
    assert problems("import HIServices", frameworks, installed=()) == [
        "HIServices isn't installed by packaging/mac/requirements.txt"]


def test_what_pyobjc_does_not_mention_is_listed(frameworks):
    report = check_names.check("import HIServices\nx.setFoo_(1)\n('AXFoo', 'AXBar')",
                               frameworks, {"applicationservices"})
    assert report.problems == [] and report.look_up == [(2, "setFoo:"), (3, "'AXBar'")]


# ------------------------------------------------------------------ run_all


@pytest.fixture
def mac(tmp_path):
    folder = tmp_path / "tests" / "mac"
    folder.mkdir(parents=True)

    def write(name: str, code: str) -> Path:
        path = folder / f"live_{name}.py"
        path.write_text(code, encoding="utf-8")
        return path

    return write


def test_permissions_come_first_and_the_whole_thing_last(mac):
    for name in ("whole", "native", "permissions", "app"):
        folder = mac(name, "").parent
    assert [p.stem for p in run_all.scripts(folder, [])] == [
        "live_permissions", "live_app", "live_native", "live_whole"]
    assert [p.stem for p in run_all.scripts(folder, ["whole", "live_app.py"])] == [
        "live_app", "live_whole"]
    with pytest.raises(SystemExit, match="live_nothing"):
        run_all.scripts(folder, ["nothing"])


@pytest.mark.parametrize("code, result", [
    ("print('ok one'); print('skip two: why')", "ok"),
    ("print('ok one'); print('FAIL two')", "FAIL"),
    ("print('ok one'); raise SystemExit(1)", "FAIL"),
    ("print('skip all: no permission')", "skip"),
    ("print('okay')", "FAIL"),
])
def test_how_a_script_ended(mac, tmp_path, code, result):
    outcome = run_all.run(mac("x", code), tmp_path, 30)
    assert outcome.result == result


def test_what_a_script_leaves_is_kept_apart(mac, tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "older.txt").write_text("someone else's")
    run_all.run(mac("x", "open('out/picture.txt', 'w').write('x'); print('ok drawn')"),
                tmp_path, 30)
    assert sorted(p.relative_to(tmp_path / "out").as_posix()
                  for p in (tmp_path / "out").rglob("*") if p.is_file()) == [
        "older.txt", "x/output.txt", "x/picture.txt"]


def test_a_script_that_hangs_is_ended(mac, tmp_path):
    outcome = run_all.run(mac("x", "print('ok so far')\nimport time\ntime.sleep(60)"), tmp_path, 3)
    assert outcome.result == "TIME" and outcome.lines == ("ok so far",) and outcome.seconds < 20


def test_what_was_skipped_is_named(mac, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(run_all, "HERE", mac("x", "print('ok'); print('skip typing: why')").parent)
    monkeypatch.setattr(run_all, "ROOT", tmp_path)
    monkeypatch.setattr(run_all, "clean_up", lambda: None)
    monkeypatch.setattr(sys, "argv", ["run_all.py"])
    assert run_all.main() == 0
    assert capsys.readouterr().out.endswith("\nnot checked in x: typing: why\n")


@pytest.mark.parametrize("platform, ci, closes", [
    ("darwin", "true", True), ("darwin", "", False), ("win32", "true", False)])
def test_only_a_throw_away_mac_is_cleaned_up(monkeypatch, platform, ci, closes):
    ended: list[str] = []
    monkeypatch.setattr(run_all.sys, "platform", platform)
    monkeypatch.setenv("CI", ci)
    monkeypatch.setattr(run_all.time, "sleep", lambda _s: None)
    monkeypatch.setattr(run_all.subprocess, "run", lambda args, **_: ended.extend(args))
    monkeypatch.setattr(run_all, "_close_finder_windows", lambda: ended.append("Finder"))
    run_all.clean_up()
    assert ({"TextEdit", "CoreServicesUIAgent", "Finder"} <= set(ended)) is closes
    assert closes or not ended


def test_the_table():
    outcomes = [run_all.Outcome("screen", 0, 12.3, ("ok a", "skip b: c")),
                run_all.Outcome("whole", None, 90.0, ("FAIL x",))]
    assert run_all.table(outcomes).splitlines() == [
        "part    result  ok  FAIL  skip  time",
        "screen  ok      1   0     1     12 s",
        "whole   TIME    0   1     0     90 s"]


# ------------------------------------------------------------------ live_whole


SCREENS = [(0, 0, 1024, 665), (0, 0, 1920, 1080), (-3840, -200, 0, 1960)]


def pictures(screen, scale=1):
    """A screen with the mark, and without."""
    x0, y0, x1, y1 = screen
    shape, area = live_whole.a_mark(screen)
    without = Image.new("RGB", ((x1 - x0) * scale, (y1 - y0) * scale), "white")
    drawn = without.copy()
    pen = ImageDraw.Draw(drawn)
    for stroke in ink.strokes_for(ink.parse_shape(shape)):
        pen.line([((x - x0) * scale, (y - y0) * scale) for x, y in stroke],
                 fill=(217, 86, 43), width=round(STROKE_W * scale))
    return drawn, without, area, MonitorInfo(1, x0, y0, x1 - x0, y1 - y0, True)


@pytest.mark.parametrize("scale", [1, 2])
@pytest.mark.parametrize("screen", SCREENS)
def test_a_mark_on_the_screen_is_noticed(screen, scale):
    drawn, without, area, monitor = pictures(screen, scale)
    assert live_whole.changed(drawn, without, area, monitor) >= 1.4 * live_whole.CHANGED
    assert live_whole.changed(without, without, area, monitor) == 0
    assert (screen[0] < area[0] and screen[1] < area[1]
            and area[2] < screen[2] and area[3] < screen[3])


def test_a_retina_picture_can_be_held_against_a_plain_one():
    fine, _, area, monitor = pictures(SCREENS[1], 2)
    drawn, without, _, _ = pictures(SCREENS[1])
    assert live_whole.changed(fine, without, area, monitor) >= live_whole.CHANGED
    assert live_whole.changed(fine, drawn, area, monitor) < live_whole.CHANGED


def test_pictures_are_only_saved_at_the_end(monkeypatch, tmp_path):
    monkeypatch.setattr(live_whole, "OUT", tmp_path)
    live_whole.taken.update({"a.jpg": b"jpeg", "b.png": Image.new("RGB", (2, 2))})
    live_whole.save_pictures()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.jpg", "b.png"]
    assert not live_whole.taken


def test_an_open_textedit_is_a_failure_and_not_a_skip(monkeypatch, tmp_path, capsys):
    """Otherwise the end-to-end test could be missing from a run that ends well."""
    monkeypatch.setattr(live_whole.sys, "platform", "darwin")
    monkeypatch.setattr(live_whole, "OUT", tmp_path)
    monkeypatch.setattr(live_whole, "missing", lambda: [])
    monkeypatch.setattr(live_whole, "textedits", lambda: ["TextEdit"])
    monkeypatch.setattr(live_whole, "failed", False)
    monkeypatch.setattr(live_whole.faulthandler, "dump_traceback_later", lambda *_a, **_k: None)
    monkeypatch.setattr(live_whole.threading, "Timer", lambda *_a: type("T", (), {
        "daemon": False, "start": lambda self: None})())
    assert live_whole.main() == 1
    assert capsys.readouterr().out.startswith("FAIL TextEdit is open already")
