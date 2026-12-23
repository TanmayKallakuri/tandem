"""The Mac's clipboard, Keychain, single instance, login item, security prompts and pointer,
with stand-ins for Apple's side."""

from __future__ import annotations

import contextlib
import os
import queue
import socket
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from .mac_fakes import load

OBJC = SimpleNamespace(autorelease_pool=contextlib.nullcontext)


def wait_for(look, seconds=10.0):
    end = time.monotonic() + seconds
    while not (found := look()) and time.monotonic() < end:
        time.sleep(0.002)
    return found


# ------------------------------------------------------------------ clipboard

TEXT = "public.utf8-plain-text"


class Item:
    """An NSPasteboardItem: types in order, None for data its app never delivers."""

    def __init__(self, *types):
        self.data = dict(types)

    @classmethod
    def alloc(cls):
        return cls()

    def init(self):
        return self

    def types(self):
        return list(self.data)

    def dataForType_(self, kind):
        return self.data[kind]

    def setData_forType_(self, data, kind):
        self.data[kind] = data
        return True


class Pasteboard:
    def __init__(self, *items):
        self.items = list(items)
        self.count = 7
        self.options = None
        self.refusals = 0  # how many writes fail
        self.puts = []

    def pasteboardItems(self):
        return self.items

    def types(self):
        return [t for item in self.items or [] for t in item.types()]

    def changeCount(self):
        return self.count

    def prepareForNewContentsWithOptions_(self, options):
        self.options, self.items = options, []
        self.count += 1
        return self.count

    def writeObjects_(self, items):
        if self.refusals:
            self.refusals -= 1
            return False
        self.items = list(items)
        self.puts.append(self.contents())
        return True

    def contents(self):
        return [list(i.data.items()) for i in self.items]

    def person_copies(self, *items):
        self.items, self.count = list(items), self.count + 1


class Mac:
    """The app in front and how long it takes to answer (None: it never does)."""

    def __init__(self):
        self.clock = 0.0
        self.front, self.answers_after, self.asleep = 501, 0.0, set()
        self.error, self.running = 0, True
        self.asked = []
        self.naps = []

    def sleep(self, s):
        self.clock += s
        self.naps.append(s)

    def frontmostApplication(self):
        return SimpleNamespace(processIdentifier=lambda: self.front) if self.front else None

    def app(self, pid):
        return SimpleNamespace(isTerminated=lambda: False) if self.running else None

    def ask(self, pid, _attribute, _none):
        self.asked.append(pid)
        if self.answers_after is None or pid in self.asleep:
            self.clock += 3.0
            return -25204, None
        self.clock += self.answers_after
        return self.error, True


@pytest.fixture
def clip(monkeypatch):
    mac = Mac()
    pb = Pasteboard(Item((TEXT, b"old"), ("public.html", b"<b>old</b>")))
    cb = load(
        monkeypatch, "clipboard", objc=OBJC,
        AppKit=SimpleNamespace(
            NSPasteboard=SimpleNamespace(generalPasteboard=lambda: pb),
            NSPasteboardAccessBehaviorAlwaysDeny=3, NSPasteboardAccessBehaviorAsk=1,
            NSPasteboardContentsCurrentHostOnly=1, NSPasteboardItem=Item,
            NSPasteboardTypeString=TEXT,
            NSRunningApplication=SimpleNamespace(
                runningApplicationWithProcessIdentifier_=mac.app),
            NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: mac)),
        ApplicationServices=SimpleNamespace(
            AXUIElementCopyAttributeValue=mac.ask, AXUIElementCreateApplication=lambda pid: pid,
            AXUIElementSetMessagingTimeout=lambda _app, _s: 0, kAXErrorCannotComplete=-25204))
    later = []
    monkeypatch.setattr(cb, "time", SimpleNamespace(
        sleep=mac.sleep, monotonic=lambda: mac.clock, perf_counter=lambda: mac.clock))
    monkeypatch.setattr(cb, "_in_background", later.append)
    return SimpleNamespace(cb=cb, pb=pb, mac=mac, later=later, old=pb.contents())


def restored(clip):
    """What is on the clipboard, without the mark tandem adds when it puts things back."""
    return [[(t, d) for t, d in item if t != clip.cb.TRANSIENT] for item in clip.pb.contents()]


def test_paste_puts_the_text_there_and_the_old_content_back(clip):
    seen = []
    assert clip.cb.paste_text("a\r\nb ü 🙂", lambda: seen.append(clip.pb.contents()))
    (item,) = seen[0]
    assert item[0] == (TEXT, "a\nb ü 🙂".encode())
    assert {t for t, _ in item[1:]} == {clip.cb.CONCEALED, clip.cb.TRANSIENT}
    assert restored(clip) == clip.old and clip.pb.options == 1  # and none of it leaves this Mac
    assert not clip.cb.restore_pending()


def test_every_item_and_type_comes_back_in_order(clip):
    files = [Item(("public.file-url", b"file:///a"), ("com.apple.icns", b"\0icon")),
             Item(("public.file-url", b"file:///b"), ("dyn.ah62", b""))]
    clip.pb.person_copies(*files)
    old = clip.pb.contents()
    assert clip.cb.paste_text("x", lambda: None)
    assert restored(clip) == old


def test_an_empty_clipboard_is_empty_again(clip):
    clip.pb.person_copies()
    assert clip.cb.paste_text("x", lambda: None)
    assert clip.pb.contents() == []


@pytest.mark.parametrize("item", [
    Item((TEXT, b"x"), ("public.png", None)),  # its app no longer delivers it
    Item(("com.apple.pasteboard.promised-file-url", b"x")),
    Item(("com.apple.is-remote-clipboard", b""), (TEXT, b"x")),
    Item((TEXT, b"x" * 101)),
])
def test_what_cannot_be_copied_faithfully_is_left_alone(clip, item, monkeypatch):
    monkeypatch.setattr(clip.cb, "_MAX_SAVE_BYTES", 100)
    clip.pb.person_copies(item)
    count = clip.pb.count
    assert clip.cb.paste_text("x", lambda: pytest.fail("pasted")) is False
    assert clip.pb.items == [item] and clip.pb.count == count


@pytest.mark.parametrize("items", [None, [], [Item(("dyn.ah62", b"x"))]])
def test_what_is_only_promised_is_left_alone(clip, items):
    """An older kind of promise: the items don't call it by its name."""
    clip.pb.items = items
    clip.pb.types = lambda: ["Apple files promise pasteboard type"]
    assert clip.cb.paste_text("x", lambda: pytest.fail("pasted")) is False
    assert clip.pb.items is items


def test_slow_data_is_given_up_on(clip, monkeypatch):
    def slow(self, kind):
        clip.mac.clock += 1.5
        return b"x"

    monkeypatch.setattr(Item, "dataForType_", slow)
    assert clip.cb.paste_text("x", lambda: pytest.fail("pasted")) is False
    assert clip.pb.puts == []


@pytest.mark.parametrize("behavior, pastes", [(0, True), (1, False), (2, True), (3, False)])
def test_macos_never_asks_about_the_clipboard_during_a_task(clip, behavior, pastes):
    clip.pb.accessBehavior = lambda: behavior
    assert clip.cb.paste_text("x", lambda: None) is pastes
    clip.pb.person_copies()  # nothing on it, so there is nothing to look at
    assert clip.cb.paste_text("x", lambda: None) is True


def test_something_copied_while_we_look_stays(clip, monkeypatch):
    new = Item((TEXT, b"new"))

    def copied_meanwhile(self, kind):
        clip.pb.person_copies(new)
        return b"x"

    monkeypatch.setattr(Item, "dataForType_", copied_meanwhile)
    assert clip.cb.paste_text("x", lambda: pytest.fail("pasted")) is False
    assert clip.pb.items == [new]


def test_something_copied_during_the_paste_stays(clip):
    new = Item((TEXT, b"new"))
    assert clip.cb.paste_text("x", lambda: clip.pb.person_copies(new))
    assert clip.pb.items == [new]


def test_a_failed_write_puts_the_old_content_back(clip):
    clip.pb.refusals = 2  # ours, and the first try at putting theirs back
    assert clip.cb.paste_text("x", lambda: pytest.fail("pasted")) is False
    assert restored(clip) == clip.old


def test_a_takeover_before_the_paste_puts_the_old_content_back(clip):
    def stop():
        raise RuntimeError("the user took control")

    with pytest.raises(RuntimeError, match="took control"):
        clip.cb.paste_text("x", stop)
    assert restored(clip) == clip.old


def test_a_busy_app_gets_time_before_the_restore(clip):
    clip.mac.answers_after = 1.0
    assert clip.cb.paste_text("x", lambda: None, settle_s=0.4)
    assert clip.mac.naps == [0.4, 0.4] and restored(clip) == clip.old


@pytest.mark.parametrize("error", [0, -25211, -25204])
def test_an_app_that_cannot_be_asked_is_not_a_busy_one(clip, error):
    clip.mac.error = error
    assert clip.cb.paste_text("x", lambda: None)
    assert restored(clip) == clip.old


@pytest.mark.parametrize("front", [0, os.getpid()])
def test_nobody_in_front_or_tandem_itself_is_not_asked(clip, front):
    clip.mac.front = front
    assert clip.cb.paste_text("x", lambda: None) and clip.mac.asked == []


def test_an_app_that_stops_responding_makes_the_paste_unclear(clip):
    clip.mac.answers_after = None
    with pytest.raises(clip.cb.PasteUnclear, match="stopped responding"):
        clip.cb.paste_text("x", lambda: None)
    assert clip.cb.restore_pending()
    assert clip.pb.contents()[0][0] == (TEXT, b"x")  # it would paste whatever is there now
    clip.mac.answers_after = 0.0
    clip.later[0]()
    assert restored(clip) == clip.old and not clip.cb.restore_pending()


def test_an_app_that_was_quit_is_not_waited_for(clip):
    clip.mac.answers_after, clip.mac.running = None, False
    assert clip.cb.paste_text("x", lambda: None)
    assert restored(clip) == clip.old


@pytest.mark.parametrize("second", ["works", "cancelled", "write fails"])
def test_a_second_paste_takes_over_the_late_restore(clip, second):
    """The clipboard holds tandem's own text: what goes back is still the person's."""
    clip.mac.asleep = {501}
    with pytest.raises(clip.cb.PasteUnclear):
        clip.cb.paste_text("x", lambda: None)
    clip.mac.front = 502  # another app, wide awake
    clip.pb.refusals = int(second == "write fails")
    if second == "cancelled":
        with pytest.raises(ZeroDivisionError):
            clip.cb.paste_text("y", lambda: 1 / 0)
    else:
        assert clip.cb.paste_text("y", lambda: None) is (second == "works")
    assert clip.cb.restore_pending()  # 501 would still paste the old content
    clip.mac.asleep = set()
    for work in clip.later:
        work()
    assert restored(clip) == clip.old and not clip.cb.restore_pending()


def test_the_late_restore_keeps_what_was_copied_meanwhile(clip):
    clip.mac.answers_after = None
    with pytest.raises(clip.cb.PasteUnclear):
        clip.cb.paste_text("x", lambda: None)
    new = Item((TEXT, b"new"))
    clip.pb.person_copies(new)
    clip.mac.running = False
    clip.later[0]()
    assert clip.pb.items == [new]


# ------------------------------------------------------------------ Keychain


class Keychain:
    """One item, and a macOS that asks before any program but its maker reads its secret."""

    names = ("kSecAttrAccessible", "kSecAttrAccessibleWhenUnlockedThisDeviceOnly",
             "kSecAttrAccount", "kSecAttrLabel", "kSecAttrModificationDate", "kSecAttrService",
             "kSecAttrSynchronizable", "kSecClass", "kSecClassGenericPassword",
             "kSecReturnAttributes", "kSecReturnData", "kSecValueData")

    def __init__(self):
        self.item, self.clock = None, 0
        self.mine = True  # this very tandem stored the item
        self.may_ask = True
        self.says, self.asked = 0, 0  # the answer to macOS' question, and how often it asked
        self.asking, self.answered = False, threading.Event()
        self.add_errors = []
        self.added = []

    def security(self):
        return SimpleNamespace(
            **{n: n for n in self.names}, SecItemAdd=self.add, SecItemCopyMatching=self.find,
            SecItemDelete=self.delete, SecKeychainSetUserInteractionAllowed=self.allow_asking,
            errSecAuthFailed=-25293, errSecInteractionNotAllowed=-25308,
            errSecInteractionRequired=-25315, errSecMissingEntitlement=-34018,
            errSecNoSuchAttr=-25303, errSecParam=-50, errSecSuccess=0, errSecUserCanceled=-128)

    def matches(self, query):
        return self.item is not None and all(
            self.item[k] == query[k] for k in ("kSecClass", "kSecAttrService", "kSecAttrAccount"))

    def add(self, item, _):
        self.added.append(item)
        if self.add_errors:
            return self.add_errors.pop(0), None
        if self.item is not None:
            return -25299, None
        self.clock += 1
        self.item, self.mine = {**item, "kSecAttrModificationDate": self.clock}, True
        return 0, None

    def allow_asking(self, on):
        self.may_ask = on
        return 0

    def find(self, query, _):
        assert not self.asking  # macOS would hold it up until the person answered
        if not self.matches(query):
            return -25300, None
        if query.get("kSecReturnAttributes"):
            return 0, {k: v for k, v in self.item.items() if k != "kSecValueData"}
        secret = self.item["kSecValueData"]
        if not self.mine:
            if not self.may_ask:
                return -25308, None
            self.asked, self.asking = self.asked + 1, True
            assert self.answered.wait(10)
            self.asking = False
            if self.says:
                return self.says, None
        return 0, secret

    def delete(self, query):
        assert not self.asking
        if not self.matches(query):
            return -25300
        self.item = None
        return 0


@pytest.fixture
def keys(monkeypatch):
    chain = Keychain()
    data = SimpleNamespace(dataWithBytes_length_=lambda raw, n: raw[:n])
    module = load(monkeypatch, "credentials", Security=chain.security(),
                  Foundation=SimpleNamespace(NSData=data))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return SimpleNamespace(chain=chain, cred=module)


def test_a_key_is_stored_read_replaced_and_deleted(keys):
    assert keys.cred.read_stored_key() is None and not keys.cred.delete_key()
    assert keys.cred.store_key("  sk-one \n") and keys.cred.read_stored_key() == "sk-one"
    assert keys.cred.store_key("sk-two") and keys.cred.load_api_key() == "sk-two"
    item = keys.chain.item
    assert (item["kSecAttrService"], item["kSecAttrAccount"]) == ("tandem", "anthropic-api-key")
    assert item["kSecAttrAccessible"] == "kSecAttrAccessibleWhenUnlockedThisDeviceOnly"
    assert item["kSecAttrSynchronizable"] is False
    assert keys.cred.delete_key() and keys.cred.read_stored_key() is None


def updated(keys):
    """Another tandem than the one that stored the key, with its question on the screen."""
    keys.cred.store_key("sk-secret")
    keys.chain.mine = False
    assert not keys.cred.when_answered(lambda: None)  # nobody has asked for the key yet
    assert keys.cred.load_api_key() is None  # at once: the person hasn't answered
    done = threading.Event()
    assert keys.cred.when_answered(done.set)
    return done


def test_the_question_after_an_update_holds_nothing_up(keys, caplog):
    done = updated(keys)
    assert [keys.cred.load_api_key() for _ in range(3)] == [None] * 3 and not done.is_set()
    keys.chain.answered.set()
    assert done.wait(10) and keys.chain.asked == 1
    assert [keys.cred.load_api_key() for _ in range(3)] == ["sk-secret"] * 3
    assert keys.chain.asked == 1 and "sk-secret" not in caplog.text
    assert not keys.cred.when_answered(done.set)


@pytest.mark.parametrize("no", [-128, -25293])
def test_macos_asks_once_and_a_no_means_no_key(keys, no):
    done = updated(keys)
    keys.chain.says = no
    keys.chain.answered.set()
    assert done.wait(10)
    assert [keys.cred.load_api_key() for _ in range(3)] == [None] * 3
    assert keys.chain.asked == 1 and not keys.cred.when_answered(done.set)
    assert keys.cred.store_key("sk-secret")  # typed in again
    assert [keys.cred.load_api_key() for _ in range(3)] == ["sk-secret"] * 3
    assert keys.chain.asked == 1


def test_a_key_typed_in_while_macos_asks_waits_for_the_answer(keys):
    done, stored = updated(keys), []
    typing = threading.Thread(target=lambda: stored.append(keys.cred.store_key("sk-new")))
    typing.start()
    assert keys.cred.read_stored_key() is None and not stored  # and reading still never waits
    keys.chain.says = -128
    keys.chain.answered.set()
    typing.join(10)
    assert done.wait(10) and stored == [True] and keys.cred.read_stored_key() == "sk-new"


def test_a_question_nobody_answers_ends_the_wait_for_a_new_key(keys, monkeypatch, caplog):
    done = updated(keys)
    monkeypatch.setattr(keys.cred, "_ANSWER_S", 0.05)
    assert not keys.cred.store_key("sk-new") and not keys.cred.delete_key()
    assert "sk-new" not in caplog.text
    keys.chain.answered.set()
    assert done.wait(10) and keys.cred.read_stored_key() == "sk-secret"


def test_macos_may_ask_again_after_every_read(keys, monkeypatch):
    keys.cred.store_key("sk-one")
    assert keys.cred.read_stored_key() and keys.chain.may_ask

    def broken():
        assert not keys.chain.may_ask
        raise ValueError("no such thing")

    keys.cred.store_key("sk-two")
    monkeypatch.setattr(keys.cred, "_read_secret", broken)
    assert keys.cred.load_api_key() is None and keys.chain.may_ask


def test_a_key_stored_by_another_tandem_is_noticed(keys):
    keys.cred.store_key("sk-one")
    assert keys.cred.read_stored_key() == "sk-one"
    keys.chain.item = {**keys.chain.item, "kSecValueData": b"sk-two",
                       "kSecAttrModificationDate": 99}
    assert keys.cred.read_stored_key() == "sk-two"


def test_a_locked_keychain_is_tried_again(keys):
    done = updated(keys)
    keys.chain.says = -25308
    keys.chain.answered.set()
    assert done.wait(10)
    keys.chain.says = 0
    assert keys.cred.read_stored_key() is None
    again = threading.Event()
    assert not keys.cred.when_answered(again.set) or again.wait(10)
    assert keys.cred.read_stored_key() == "sk-secret" and keys.chain.asked == 2


@pytest.mark.parametrize("errors, stored", [([-50], True), ([-34018], True), ([-128], False)])
def test_a_keychain_that_lacks_some_attributes(keys, errors, stored, caplog):
    keys.chain.add_errors = errors
    assert keys.cred.store_key("sk-secret") is stored
    assert (keys.cred.read_stored_key() == "sk-secret") is stored
    assert "sk-secret" not in caplog.text


def test_the_environment_only_counts_when_asked_for(keys, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env")
    assert keys.cred.load_api_key() is None
    assert keys.cred.load_api_key(allow_env=True) == "sk-env"
    keys.cred.store_key("sk-one")
    assert keys.cred.load_api_key(allow_env=True) == "sk-one"


# ------------------------------------------------------------------ one tandem


class LoopbackDatagrams(socket.socket):
    """A Unix datagram socket for a PC without them: the file names a UDP port."""

    ports: set[int] = set()  # noqa: RUF012

    def __init__(self):
        super().__init__(socket.AF_INET, socket.SOCK_DGRAM)

    def bind(self, path):
        with open(path, "x") as fh:  # an existing file is "address in use"
            super().bind(("127.0.0.1", 0))
            fh.write(str(self.getsockname()[1]))
        self.ports.add(self.getsockname()[1])

    def sendto(self, data, path):
        with open(path) as fh:
            port = int(fh.read())
        if port not in self.ports:
            raise ConnectionRefusedError
        return super().sendto(data, ("127.0.0.1", port))

    def close(self):
        if self.fileno() >= 0:
            with contextlib.suppress(OSError):
                self.ports.discard(self.getsockname()[1])
        super().close()


def windows_flock(fd, _how):
    import msvcrt

    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        raise BlockingIOError from exc


@pytest.fixture
def one(monkeypatch, tmp_path):
    if sys.platform == "win32":
        monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(
            LOCK_EX=2, LOCK_NB=4, flock=windows_flock))
    single = load(monkeypatch, "single")
    if not hasattr(socket, "AF_UNIX"):
        monkeypatch.setattr(single, "_new_socket", LoopbackDatagrams)
    folder = tmp_path / "tandem"
    monkeypatch.setattr(single.config, "data_dir", lambda: folder)
    monkeypatch.setattr(single, "_PATH_MAX", 1000)
    return single


def test_a_second_start_hands_over_its_request(one):
    assert one.ask_running(one.HELLO) is False
    first, second = one.TrayServer(), one.TrayServer()
    assert first.claim() and first.claim() and not second.claim()
    assert one.ask_running(one.SETUP) is True  # the first is still starting: kept for later
    heard: queue.Queue[str] = queue.Queue()
    first.serve(heard.put)
    assert heard.get(timeout=5) == one.SETUP
    for request in (one.HELLO, one.QUIT):
        assert one.ask_running(request) is True and heard.get(timeout=5) == request
    first.close()
    first.close()
    assert one.ask_running(one.HELLO) is False
    assert second.claim()  # and again, with the same names
    second.close()


def test_a_failing_or_unknown_request_does_not_end_it(one):
    heard: queue.Queue[str] = queue.Queue()

    def answer(request):
        heard.put(request)
        raise RuntimeError("boom")

    server = one.TrayServer()
    assert server.claim()
    server.serve(answer)
    assert one.ask_running("format the disk") is True
    for _ in range(2):
        assert one.ask_running(one.SETUP) is True and heard.get(timeout=5) == one.SETUP
    server.close()


def test_the_socket_a_crash_left_is_cleared_away(one, tmp_path, monkeypatch):
    (tmp_path / "tandem").mkdir()
    monkeypatch.chdir(tmp_path)  # the whole path is too long for a socket on a Mac
    crashed = one._new_socket()
    crashed.bind("tandem/tandem-tray.sock")
    crashed.close()
    assert one.ask_running(one.HELLO) is False
    server = one.TrayServer()
    assert server.claim() and one.ask_running(one.HELLO) is True
    server.close()
    assert not (tmp_path / "tandem" / "tandem-tray.sock").exists()


def test_one_without_a_socket_is_there_but_cannot_be_asked(one, monkeypatch):
    monkeypatch.setattr(one, "_socket_paths", lambda name: [])
    server = one.TrayServer()
    assert server.claim() and one.ask_running(one.HELLO) is None
    server.serve(lambda request: None)
    server.close()
    assert one.ask_running(one.HELLO) is False


def test_a_long_home_folder_gets_a_short_socket(one, monkeypatch, tmp_path):
    monkeypatch.setattr(one, "_PATH_MAX", 103)
    monkeypatch.setattr(one.os, "confstr", lambda which: "/var/folders/zz/abc/C/", raising=False)
    monkeypatch.setattr(one.config, "data_dir", lambda: tmp_path / ("ü" * 60))
    (path,) = one._socket_paths("tandem-tray")
    assert len(os.fsencode(path)) <= 103 and path.name.startswith("tandem-")
    assert one._socket_paths("tandem-tray") == [path]  # both sides find the same one
    monkeypatch.setattr(one.config, "data_dir", lambda: tmp_path / ("ü" * 61))
    assert one._socket_paths("tandem-tray") != [path]


def test_ready_is_for_windows_only(one):
    one.say_ready()


# ------------------------------------------------------------------ at login


class LoginItem:
    def __init__(self):
        self.state, self.switched_off, self.opened = 3, False, 0

    def mainAppService(self):
        return self

    def status(self):
        return self.state

    def registerAndReturnError_(self, _):
        self.state = 2 if self.switched_off else 1
        return (not self.switched_off, "denied" if self.switched_off else None)

    def unregisterAndReturnError_(self, _):
        self.state = 0
        return True, None

    def openSystemSettingsLoginItems(self):
        self.opened += 1


@pytest.fixture
def login(monkeypatch):
    if sys.platform == "win32":
        monkeypatch.setitem(sys.modules, "pwd", SimpleNamespace())
    item = LoginItem()
    app = SimpleNamespace(path="/Applications/tandem.app", id="app.tandem.desktop",
                          read_only=False)
    bundle = SimpleNamespace(bundlePath=lambda: app.path, bundleIdentifier=lambda: app.id)
    auto = load(monkeypatch, "autostart",
                Foundation=SimpleNamespace(NSBundle=SimpleNamespace(mainBundle=lambda: bundle)),
                ServiceManagement=SimpleNamespace(SMAppService=item, SMAppServiceStatusEnabled=1,
                                                  SMAppServiceStatusRequiresApproval=2))
    monkeypatch.setattr(auto.os, "ST_RDONLY", 1, raising=False)
    monkeypatch.setattr(auto.os, "statvfs",
                        lambda path: SimpleNamespace(f_flag=int(app.read_only)), raising=False)
    return SimpleNamespace(auto=auto, item=item, app=app)


def test_starting_at_login_on_and_off(login):
    assert login.auto.available() and not login.auto.enabled()
    assert login.auto.set_enabled(True) and login.auto.enabled()
    assert login.auto.set_enabled(False) and not login.auto.enabled()


def test_switched_off_in_system_settings_is_only_undone_there(login):
    login.item.switched_off = True
    assert not login.auto.set_enabled(True) and not login.auto.enabled()
    assert login.item.opened == 1


@pytest.mark.parametrize("change", [
    {"path": "/Volumes/tandem/tandem.app", "read_only": True},
    {"path": "/private/var/folders/zz/T/AppTranslocation/1-2/d/tandem.app"},
    {"path": "/opt/python/Python.app", "id": "org.python.python"},
    {"path": "/opt/tandem", "id": None},
])
def test_only_an_app_that_stays_where_it_is_can(login, change):
    for name, value in change.items():
        setattr(login.app, name, value)
    login.item.state = 1
    assert not login.auto.available() and not login.auto.enabled()
    assert not login.auto.set_enabled(True) and login.auto.set_enabled(False)


@pytest.mark.parametrize("ago, item_on, expect", [
    (20, True, True), (20, False, False), (3600, True, False), (-500, True, False),
    (None, True, False),
])
def test_launched_at_login(login, monkeypatch, ago, item_on, expect):
    login.item.state = int(item_on)
    now = login.auto.time.time()
    monkeypatch.setattr(login.auto, "_logged_in_at", lambda: None if ago is None else now - ago)
    assert login.auto.launched_at_login() is expect


def test_not_knowing_when_the_login_was_is_no_login(login, monkeypatch):
    def fails():
        raise OSError

    monkeypatch.setattr(login.auto, "_logged_in_at", fails)
    assert login.auto.launched_at_login() is False


def test_the_layout_of_a_login_record(login):
    """struct utmpx on a 64-bit Mac."""
    record = login.auto._Utmpx
    assert [getattr(record, name).offset for name in ("line", "pid", "type", "seconds")] == [
        260, 292, 296, 304]


# ------------------------------------------------------------------ security prompts


@pytest.fixture
def prompts(monkeypatch):
    mac = SimpleNamespace(session={"kCGSSessionOnConsoleKey": 1}, front="com.apple.finder",
                          agents={}, windows=[])
    workspace = SimpleNamespace(frontmostApplication=lambda: mac.front and SimpleNamespace(
        bundleIdentifier=lambda: mac.front, processIdentifier=lambda: 7))
    running = SimpleNamespace(runningApplicationsWithBundleIdentifier_=lambda b: [
        SimpleNamespace(processIdentifier=lambda pid=pid: pid) for pid in mac.agents.get(b, [])])
    mac.integrity = load(
        monkeypatch, "integrity", objc=OBJC,
        AppKit=SimpleNamespace(NSRunningApplication=running,
                               NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace)),
        Quartz=SimpleNamespace(
            CGSessionCopyCurrentDictionary=lambda: mac.session,
            CGWindowListCopyWindowInfo=lambda _which, _window: mac.windows, kCGNullWindowID=0,
            kCGWindowAlpha="alpha", kCGWindowLayer="layer", kCGWindowListOptionOnScreenOnly=1,
            kCGWindowOwnerName="name", kCGWindowOwnerPID="pid"))
    return mac


def test_an_ordinary_desktop_is_no_security_prompt(prompts):
    prompts.windows = [{"name": "Finder", "pid": 3, "alpha": 1.0}, {"name": "loginwindow"}]
    prompts.agents = {"com.apple.SecurityAgent": [9]}  # running, with nothing on screen
    assert prompts.integrity.secure_desktop_active() is False
    prompts.front, prompts.windows = None, None
    assert prompts.integrity.secure_desktop_active() is False


@pytest.mark.parametrize("change", [
    {"session": None},
    {"session": {"kCGSSessionOnConsoleKey": 1, "CGSSessionScreenIsLocked": 1}},
    {"session": {"kCGSSessionOnConsoleKey": 0}},  # somebody else uses the screen
    {"session": {}},
    {"front": "com.apple.loginwindow", "windows": [{"name": "Anmeldung", "pid": 7}]},
    {"front": "com.apple.loginwindow", "windows": [{"name": "loginwindow", "pid": 7,
                                                    "alpha": 0.0}]},  # still fading in
    {"front": "com.apple.loginwindow", "windows": None},  # nothing is known
    {"front": "com.apple.loginwindow", "windows": [{"name": "SecurityAgent", "pid": 9}]},
    # whether to shut down, with the app that was in front still said to be there (macOS 15)
    {"windows": [{"name": "loginwindow", "pid": 7, "layer": 1000}]},
    {"windows": [{"name": "loginwindow", "pid": 7, "layer": 1000, "alpha": 0.0}]},
    {"windows": [{"name": "Anmeldung", "pid": 7, "layer": 1000}],
     "agents": {"com.apple.loginwindow": [7]}},
    {"front": "com.apple.SecurityAgent"},
    {"windows": [{"name": "SecurityAgent", "pid": 9, "alpha": 1.0}]},
    {"windows": [{"name": "coreautha", "pid": 9}]},
    {"windows": [{"name": "Sicherheit", "pid": 9}], "agents": {"com.apple.SecurityAgent": [9]}},
])
def test_locked_or_asking_for_a_password(prompts, change):
    for name, value in change.items():
        setattr(prompts, name, value)
    assert prompts.integrity.secure_desktop_active() is True


def test_an_app_that_quit_leaves_no_prompt_behind(prompts):
    """With no app to take its place, macOS says the login window is in front."""
    prompts.front = "com.apple.loginwindow"
    prompts.windows = [{"name": "Finder", "pid": 3, "alpha": 1.0}]
    assert prompts.integrity.secure_desktop_active() is False


def test_an_invisible_prompt_window_does_not_count(prompts):
    prompts.windows = [{"name": "SecurityAgent", "pid": 9, "alpha": 0.0}]
    assert prompts.integrity.secure_desktop_active() is False


def test_nothing_to_raise_on_a_mac(prompts):
    i = prompts.integrity
    assert i.own_integrity() < i.RID_HIGH and not i.is_above_us(1)
    assert i.relaunch_as_admin(["-m", "tandem"]) is False


# ------------------------------------------------------------------ pointer


@pytest.fixture
def pointer(monkeypatch):
    mac = SimpleNamespace(depth=0, visible=True, error=0, allowed=True, hooks=[], front=1)

    def change(by):
        if not mac.error:
            mac.depth += by
            if mac.depth in (0, 1):  # hiding it once more changes nothing
                mac.visible = not mac.depth
        return mac.error

    workspace = SimpleNamespace(frontmostApplication=lambda: SimpleNamespace(
        processIdentifier=lambda: mac.front))
    cursor = load(monkeypatch, "cursor", objc=OBJC, AppKit=SimpleNamespace(
        NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace)), Quartz=SimpleNamespace(
        CGCursorIsVisible=lambda: mac.tells and mac.visible,
        CGDisplayHideCursor=lambda _display: change(1),
        CGDisplayShowCursor=lambda _display: change(-1), CGMainDisplayID=lambda: 1))
    mac.tells = True
    monkeypatch.setattr(cursor, "_LOOK_S", 0.002)
    monkeypatch.setattr(cursor, "_set_in_background", lambda: mac.allowed)
    monkeypatch.setattr(cursor.atexit, "register", mac.hooks.append)
    mac.cursor, mac.hider = cursor, cursor.SystemCursorHider()
    return mac


def test_hiding_twice_needs_showing_once(pointer):
    assert pointer.hider.restore() and pointer.depth == 0
    assert pointer.hider.hide() and pointer.hider.hide()
    assert pointer.hider.hidden and pointer.depth == 1
    assert pointer.hider.restore() and pointer.hider.restore()
    assert not pointer.hider.hidden and pointer.depth == 0


@pytest.mark.parametrize("tells", [True, False])
def test_a_pointer_that_macos_brings_back_is_hidden_again(pointer, tells):
    pointer.tells = tells  # whether macOS admits that it is visible
    pointer.hider.hide()
    for app in (2, 1):
        pointer.visible, pointer.front = True, app  # another app came to the front
        assert wait_for(lambda: not pointer.visible)
    assert pointer.hider.restore() and pointer.visible and pointer.depth == 0
    pointer.front = 3
    time.sleep(0.05)
    assert pointer.visible and pointer.depth == 0  # nobody hides it any more


def test_a_normal_exit_gives_the_pointer_back(pointer):
    pointer.hider.hide()
    pointer.hider.restore()
    pointer.hider.hide()
    (at_exit,) = pointer.hooks
    at_exit()
    assert pointer.depth == 0


def test_a_macos_that_does_not_allow_it_is_reported(pointer, monkeypatch):
    pointer.allowed = False
    assert not pointer.hider.supported and not pointer.hider.hide()
    assert pointer.depth == 0 and pointer.hider.restore()

    def gone():
        raise OSError("no such library")

    monkeypatch.setattr(pointer.cursor, "_set_in_background", gone)
    assert not pointer.cursor.SystemCursorHider().supported


def test_a_refused_call_is_not_taken_for_success(pointer):
    pointer.error = 1000
    assert not pointer.hider.hide() and not pointer.hider.hidden
    pointer.error = 0
    pointer.hider.hide()
    pointer.error = 1000
    assert not pointer.hider.restore() and pointer.hider.hidden
    pointer.error = 0
    assert pointer.hider.restore() and pointer.depth == 0


def test_hiding_from_several_threads_counts_once(pointer):
    threads = [threading.Thread(target=pointer.hider.hide) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert pointer.depth == 1
    assert pointer.cursor.reset_system_cursors() is True
