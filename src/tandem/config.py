"""Settings, loaded from config.toml in `config_dir`: %APPDATA%\\tandem, or on a Mac
~/Library/Application Support/tandem. Every key is optional."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Literal

from .names import MAC, pick
from .voice.config import VoiceConfig

Speed = Literal["auto", "fastest", "default", "careful"]
Tier = Literal["fastest", "default", "careful"]
Backend = Literal["auto", "cli", "api"]
CursorSpeed = Literal["deliberate", "balanced", "fast"]
Approvals = Literal["ask", "watch"]

# Model speed tiers: (model id, effort), quickest first. Most requests are short, so Haiku takes
# them. Sonnet is for jobs with more to them, Opus for when judgement matters more than pace.
MODELS: dict[str, tuple[str, str]] = {
    "fastest": ("claude-haiku-5-5", "low"),
    "default": ("claude-sonnet-5-6", "low"),
    "careful": ("claude-opus-5-6", "medium"),
}
TIERS: tuple[Tier, ...] = ("fastest", "default", "careful")
CLAUDES: dict[Tier, str] = {
    "fastest": "Claude Haiku", "default": "Claude Sonnet", "careful": "Claude Opus",
}
# What people see. On Auto, where everyone starts, tandem picks the tier for each request
# (`tandem.pick`). "default" is what everyone started with once, hence that setting's name.
SPEED_NAMES: dict[str, str] = {
    "auto": "Auto", "fastest": "Fastest", "default": "Balanced", "careful": "Careful",
}

# On a Mac ctrl+space and ctrl+option+space switch the keyboard's language.
DEFAULT_HOTKEY = pick("ctrl+alt+space", "ctrl+shift+space")
# Tried in order when the default is already taken by another app (on Windows Claude Desktop's
# quick entry uses ctrl+alt+space, for one). A hotkey set explicitly in config is never swapped.
HOTKEY_FALLBACKS = (pick("ctrl+shift+space", "cmd+shift+space"), "ctrl+alt+j", "ctrl+alt+k")

# How long a pointer move takes on screen. "fast" teleports.
CURSOR_MOVE_S: dict[str, float] = {"deliberate": 0.35, "balanced": 0.12, "fast": 0.0}


@dataclass(frozen=True)
class GuardianConfig:
    # Programs Claude must never drive. On Windows lowercase exe names, on a Mac the app's name
    # in lowercase as Finder shows it in English, with or without ".app".
    block_processes: tuple[str, ...] = pick((
        "1password.exe", "bitwarden.exe", "keepass.exe", "keepassxc.exe", "lastpass.exe",
        "dashlane.exe", "enpass.exe", "proton pass.exe", "protonpass.exe", "nordpass.exe",
        "roboform.exe", "identities.exe", "keeperpasswordmanager.exe",
        "consent.exe", "credentialuibroker.exe", "logonui.exe",
        "sechealthui.exe", "securityhealthsystray.exe",
        "regedit.exe", "mmc.exe",
    ), (
        "passwords", "passwordsmenubarextra", "keychain access", "certificate assistant",
        "1password", "1password 7", "1password 8", "bitwarden", "keepassxc", "keepassx",
        "macpass", "strongbox", "strongbox pro", "keepassium", "lastpass", "dashlane", "enpass",
        "proton pass", "nordpass", "roboform", "keeper password manager", "secrets", "elpass",
        "buttercup", "padloc",
        # What asks for the password or the fingerprint, and the login window
        "securityagent", "coreautha", "coreauthui", "localauthenticationuiagent",
        "keychain circle notification", "loginwindow",
        "directory utility", "erase assistant",
    ))
    # Apps where Enter means "send".
    messaging_processes: tuple[str, ...] = pick((
        "outlook.exe", "olk.exe", "hxoutlook.exe", "thunderbird.exe", "slack.exe", "ms-teams.exe",
        "teams.exe", "discord.exe", "whatsapp.exe", "whatsapp.root.exe", "telegram.exe",
        "signal.exe", "messenger.exe",
    ), (  # In a Mac's mail apps Return only starts a new line.
        "messages", "slack", "microsoft teams", "microsoft teams classic",
        "microsoft teams (work or school)", "msteams", "discord", "discord ptb",
        "discord canary", "whatsapp", "whatsapp web", "telegram", "telegram desktop",
        "telegram lite", "signal", "messenger", "beeper", "beeper desktop", "texts", "element",
        "wechat", "line", "kakaotalk", "viber", "skype", "skype for business", "webex",
        "zoom.us", "google chat", "google messages", "mattermost", "rocket.chat", "zulip",
        "wire", "threema", "session", "lark", "feishu", "dingtalk", "qq", "caprine", "ferdium",
        "franz", "rambox", "front", "missive",
    ))
    # Browser tab titles that mean the same thing (matched case-insensitively as substrings).
    messaging_titles: tuple[str, ...] = (
        "gmail", "outlook", "slack", "discord", "whatsapp", "messenger", "microsoft teams",
        "telegram", " / x", "twitter", "bluesky", "mastodon",
    )
    # Email: here Ctrl+Enter and Alt+S send (on a Mac Cmd+Return and Cmd+Shift+D), and sending
    # waits for a go-ahead. "mail" is in most webmail titles ("Inbox - Gmail", "Proton Mail");
    # the titles only count in a browser.
    mail_processes: tuple[str, ...] = pick((
        "outlook.exe", "olk.exe", "hxoutlook.exe", "thunderbird.exe", "betterbird.exe",
        "mailclient.exe", "mailspring.exe", "mailbird.exe", "postbox.exe", "proton mail.exe",
        "superhuman.exe", "hey.exe", "missive.exe", "front.exe", "shortwave.exe",
        "spark desktop.exe", "notion mail.exe", "tutanota desktop.exe", "thebat64.exe",
    ), (
        "mail", "microsoft outlook", "outlook", "outlook (pwa)", "spark", "spark desktop",
        "spark mail", "mimestream", "superhuman", "airmail", "airmail 5", "canary mail",
        "thunderbird", "betterbird", "postbox", "mailmate", "em client", "mailspring",
        "proton mail", "protonmail", "gmail", "yahoo mail", "fastmail", "icloud mail", "hey",
        "missive", "front", "shortwave", "notion mail", "tuta mail", "tutanota desktop",
        "newton", "edison mail", "polymail", "mailplane", "kiwi for gmail",
    ))
    mail_titles: tuple[str, ...] = (
        "mail", "outlook", "inbox", "imbox", "superhuman", "roundcube", "missive", "shortwave",
    )
    # Clicking a control whose name matches one of these pauses with a countdown. One that
    # sends waits instead, except in a chat app. Punctuation counts as a space: "don t save".
    review_words: tuple[str, ...] = (
        "send", "submit", "post", "publish", "reply", "reply all", "share", "tweet", "comment",
        "delete", "remove", "discard", "confirm", "i agree", "sign and send", "merge", "deploy",
        "archive", "move to trash", "move to bin", "trash", "erase", "unfriend", "leave group",
        "unsubscribe", "save changes", "accept invite",
        "authorize", "authorise", "install", "allow this time", "allow while visiting the site",
        "senden", "absenden", "löschen", "veröffentlichen", "installieren",
        "envoyer", "supprimer", "publier", "installer",
        "enviar", "eliminar", "borrar", "publicar", "instalar", "excluir", "apagar",
        "invia", "elimina", "pubblica", "installa", "verzenden", "verwijderen", "installeren",
        *pick((), (
            "don t save", "revert changes", "delete data",
            "nicht sichern", "in den papierkorb legen",
            "ne pas enregistrer", "placer dans la corbeille", "mettre à la corbeille",
            "no guardar", "trasladar a la papelera", "mover a la papelera",
            "não salvar", "mover para o lixo", "non salvare", "non registrare",
            "sposta nel cestino", "bewaar niet", "verplaats naar prullenmand",
            "保存しない", "ゴミ箱に入れる", "不存储", "移到废纸篓", "저장 안 함", "휴지통으로 이동",
            "effacer", "wis", "消去", "지우기",
        )),
    )
    # ...and these wait for an explicit go-ahead.
    approve_words: tuple[str, ...] = (
        "pay", "pay now", "purchase", "buy", "buy now", "place order", "checkout", "check out",
        "transfer", "donate", "subscribe", "permanently delete", "delete permanently",
        "delete forever", "empty recycle bin", "empty trash", "format drive", "format disk",
        "factory reset",
        "uninstall", "delete account", "close account", "wipe",
        "place your order", "place my order", "place bid", "book now", "complete booking",
        "confirm booking", "reserve now", "rent now", "start free trial", "start trial",
        "upgrade now", "add funds", "complete payment", "confirm payment", "make payment",
        "submit payment", "preorder", "pre order",
        "start membership", "withdraw", "sell all", "place trade", "submit trade", "confirm trade",
        "erase everything", "erase all", "reset this pc", "reset pc",
        "run anyway", "keep anyway", "enable content", "add extension", "add to chrome",
        "add to edge", "add to firefox",
        "оплатить", "купить", "购买", "立即购买", "付款", "支付", "購入", "購入する",
        "今すぐ購入", "支払う", "注文を確定", "注文を確定する",
        "order now", "complete order", "submit order", "confirm order", "complete purchase",
        "bezahlen", "kaufen", "jetzt kaufen", "zahlungspflichtig bestellen",
        "kostenpflichtig bestellen", "bestellung aufgeben", "endgültig löschen",
        # not a bare "payer": in English that is a column in every insurance tool
        "payer maintenant", "payer ma commande", "acheter", "passer la commande",
        "supprimer définitivement",
        "pagar", "comprar", "realizar pedido", "finalizar compra",
        "eliminar definitivamente", "excluir definitivamente",
        "paga", "acquista", "compra", "effettua ordine", "betalen", "kopen",
        *pick((), (
            "erase", "empty bin", "delete immediately", "open anyway", "always allow",
            "force quit", "restart now", "enable macros",
            "papierkorb entleeren", "sofort löschen", "dennoch öffnen", "trotzdem öffnen",
            "immer erlauben", "sofort beenden",
            "vider la corbeille", "supprimer immédiatement", "ouvrir quand même",
            "toujours autoriser", "forcer à quitter",
            "vaciar papelera", "vaciar la papelera", "eliminar inmediatamente",
            "abrir igualmente", "abrir de todos modos", "permitir siempre", "forzar salida",
            "esvaziar lixo", "apagar imediatamente", "abrir mesmo assim", "forçar encerrar",
            "vuota il cestino", "vuota cestino", "elimina subito", "apri comunque",
            "inizializza", "consenti sempre", "uscita forzata",
            "leeg prullenmand", "prullenmand legen", "verwijder direct", "open toch",
            "ゴミ箱を空にする", "すぐに削除", "このまま開く",
            "清倒废纸篓", "清空废纸篓", "立即删除", "仍要打开", "抹掉",
            "휴지통 비우기", "즉시 삭제", "그래도 열기",
        )),
    )


@dataclass(frozen=True)
class Config:
    speed: Speed = "auto"
    cursor_speed: CursorSpeed = "balanced"
    hotkey: str = DEFAULT_HOTKEY
    monitor: int = 0  # 0 = the monitor holding the foreground window when a task starts
    max_image_edge: int = 1280
    jpeg_quality: int = 70
    settle_quiet_s: float = 0.25
    settle_timeout_s: float = 1.5
    # "ask": Claude shows a step like sending or deleting for a few seconds first, and waits
    # for a yes before one like paying. "watch": the first kind just runs, and the second is
    # shown for a few seconds. Passwords and blocked apps are the same either way.
    approvals: Approvals = "ask"
    review_countdown_s: float = 4.0
    takeover_move_px: int = 12
    double_esc_s: float = 3.0  # time to read "Press Esc again to stop" and do it
    dry_run: bool = False
    # "auto": the Claude API, billed to the Console account you logged in to in the browser or,
    # without a login, to the key you stored. "api": only a key, and one in ANTHROPIC_API_KEY
    # counts too. "cli": the Claude Code you are signed in to yourself. tandem never picks or
    # suggests "cli": Anthropic doesn't let apps made for others run on people's Claude plans.
    # There "auto" speed is always Claude Haiku: a session there keeps the Claude it began with.
    backend: Backend = "auto"
    streamed_execution: bool = True  # api backend: start acting while Claude writes
    drawn_cursor: bool = True  # hide the real cursor, draw Claude's
    thumbnails: bool = True  # show Claude small views of your other monitors
    fast_lane: bool = True  # simple commands ("open Spotify") skip Claude entirely
    guardian: GuardianConfig = field(default_factory=GuardianConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)

    @property
    def tier(self) -> Tier:
        """The one they picked, or the one that starts on Auto."""
        return "fastest" if self.speed == "auto" else self.speed

    @property
    def model(self) -> str:
        return MODELS[self.tier][0]

    @property
    def effort(self) -> str:
        return MODELS[self.tier][1]

    @property
    def thinking(self) -> dict[str, str] | None:
        """Haiku can skip thinking entirely; Sonnet and Opus reject "disabled", so they keep
        adaptive thinking held down by low effort."""
        return {"type": "disabled"} if self.tier == "fastest" else None

    @property
    def cursor_move_s(self) -> float:
        return CURSOR_MOVE_S[self.cursor_speed]


def _mac_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "tandem"


def config_dir() -> Path:
    if MAC:
        return _mac_dir()
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "tandem"


def data_dir() -> Path:
    if MAC:
        return _mac_dir()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "tandem"


def preferences_path() -> Path:
    return config_dir() / "preferences.md"


class ConfigError(ValueError):
    pass


def _check(name: str, value: Any, allowed: dict[str, Any]) -> None:
    if value not in allowed:
        raise ConfigError(f"{name} must be one of {sorted(allowed)}, got {value!r}")


def _names(key: str, values: Any) -> tuple[str, ...]:
    """A list from the [guardian] part. "Slack.app" and "slack" are the same program."""
    low = (str(x).lower() for x in values)
    if MAC and key.endswith("_processes"):
        return tuple(x.strip().removesuffix(".app").removesuffix(".bundle") for x in low)
    return tuple(low)


def from_dict(data: dict[str, Any]) -> Config:
    data = dict(data)
    known = {f.name for f in fields(Config)}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown config keys: {sorted(unknown)}")
    guardian_raw = data.pop("guardian", None)
    voice_raw = data.pop("voice", None)
    if data.get("speed") == "balanced":  # its name in the menus
        data["speed"] = "default"
    cfg = Config(**data)
    if voice_raw is not None:
        vknown = {f.name for f in fields(VoiceConfig)}
        vunknown = set(voice_raw) - vknown
        if vunknown:
            raise ConfigError(f"unknown [voice] keys: {sorted(vunknown)}")
        cfg = replace(cfg, voice=VoiceConfig(**voice_raw))
    if guardian_raw is not None:
        gknown = {f.name for f in fields(GuardianConfig)}
        gunknown = set(guardian_raw) - gknown
        if gunknown:
            raise ConfigError(f"unknown [guardian] keys: {sorted(gunknown)}")
        cfg = replace(cfg, guardian=GuardianConfig(
            **{k: _names(k, v) for k, v in guardian_raw.items()}
        ))
    _check("speed", cfg.speed, SPEED_NAMES)
    _check("cursor_speed", cfg.cursor_speed, CURSOR_MOVE_S)
    _check("approvals", cfg.approvals, {"ask": 1, "watch": 1})
    _check("backend", cfg.backend, {"auto": 1, "cli": 1, "api": 1})
    if not 320 <= cfg.max_image_edge <= 2576:
        raise ConfigError("max_image_edge must be between 320 and 2576")
    if not 1 <= cfg.jpeg_quality <= 95:
        raise ConfigError("jpeg_quality must be between 1 and 95")
    return cfg


def load(path: Path | None = None) -> Config:
    path = path or (config_dir() / "config.toml")
    if not path.exists():
        return Config()
    with path.open("rb") as fh:
        return from_dict(tomllib.load(fh))
