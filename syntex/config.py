"""Configuration: one JSON file, dataclass-backed, env-overridable.

Layout (``config.json`` next to ``main.py`` or in ``$SYNTEX_HOME``)::

    {
      "general":  {"threads": 25, "timeout": 25, "retries": 3, ...},
      "proxy":    {"enabled": false, "file": "", "sources": [...], ...},
      "captcha":  {"provider": "capsolver", "api_key": ""},
      "notify":   {"discord_webhook": "", "telegram_token": "", "telegram_chat": ""},
      "bot":      {"token": "", "owner_id": 0, "allowed_users": []},
      "modules":  {"balance": {...}, "rewards": {...}}
    }
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

CONFIG_NAME = "config.json"

DEFAULT_PROXY_SOURCES = [
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies_anonymous/http.txt",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=10000&country=all",
]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def base_dir() -> Path:
    """Project root (folder holding main.py)."""
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    root = Path(os.environ.get("SYNTEX_HOME") or base_dir())
    path = root / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #
@dataclass
class GeneralConfig:
    threads: int = 25
    timeout: int = 25
    retries: int = 3
    retry_backoff: float = 1.5
    delay_min: float = 0.15
    delay_max: float = 0.60
    update_interval: float = 2.0
    user_agent: str = USER_AGENT
    accept_language: str = "en-US,en;q=0.9"
    verify_ssl: bool = False
    impersonate: str = "chrome124"
    output_dir: str = "results"
    hits_file: str = "hits.txt"
    save_json: bool = True
    resume: bool = True
    stop_on_proxy_dead: bool = False
    max_errors_before_stop: int = 0  # 0 = never stop

    def clamp(self) -> "GeneralConfig":
        self.threads = max(1, min(int(self.threads or 1), 500))
        self.timeout = max(5, min(int(self.timeout or 25), 180))
        self.retries = max(0, min(int(self.retries or 0), 10))
        return self


@dataclass
class ProxyConfig:
    enabled: bool = False
    file: str = ""
    sources: List[str] = field(default_factory=lambda: list(DEFAULT_PROXY_SOURCES))
    validate: bool = True
    test_url: str = "https://httpbin.org/ip"
    validate_timeout: int = 10
    pool_limit: int = 400
    min_pool: int = 3
    refresh_gap: int = 120
    dead_cooldown: int = 90
    rotate_every: int = 1  # requests per proxy before rotating

    @property
    def proxies(self) -> List[str]:
        return load_proxy_file(self.file) if self.file else []


@dataclass
class CaptchaConfig:
    provider: str = ""          # capsolver | anticaptcha | capmonster | yescaptcha | ddddocr
    api_key: str = ""
    service: str = ""           # provider-specific service id
    retries: int = 2
    timeout: int = 180


@dataclass
class NotifyConfig:
    discord_webhook: str = ""
    discord_username: str = "Syntex Checker"
    discord_avatar: str = ""
    telegram_token: str = ""
    telegram_chat: str = ""
    min_status: str = "HIT"     # HIT | VALID | ALL
    batch: int = 5


@dataclass
class BotConfig:
    token: str = ""
    owner_id: int = 0
    allowed_users: List[int] = field(default_factory=list)
    threads: int = 25
    max_file_mb: int = 50
    results_dir: str = "results"


@dataclass
class ModuleConfig:
    """Per-module switches. Keys mirror ModuleInfo.name."""

    account: Dict[str, Any] = field(default_factory=dict)
    orders: Dict[str, Any] = field(default_factory=dict)
    balance: Dict[str, Any] = field(default_factory=dict)
    rewards: Dict[str, Any] = field(default_factory=dict)
    minecraft: Dict[str, Any] = field(default_factory=dict)
    xbox: Dict[str, Any] = field(default_factory=dict)
    xboxcodes: Dict[str, Any] = field(default_factory=dict)
    nitro: Dict[str, Any] = field(default_factory=dict)
    gift: Dict[str, Any] = field(default_factory=dict)
    redeem: Dict[str, Any] = field(default_factory=dict)
    ban: Dict[str, Any] = field(default_factory=dict)
    inbox: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Config:
    general: GeneralConfig = field(default_factory=GeneralConfig)
    proxy: ProxyConfig = field(default_factory=ProxyConfig)
    captcha: CaptchaConfig = field(default_factory=CaptchaConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    bot: BotConfig = field(default_factory=BotConfig)
    modules: ModuleConfig = field(default_factory=ModuleConfig)
    path: str = ""

    # -- io --------------------------------------------------------------- #
    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload.pop("path", None)
        return payload

    def save(self, path: Optional[str] = None) -> Path:
        target = Path(path or self.path or (base_dir() / CONFIG_NAME))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        self.path = str(target)
        return target

    @staticmethod
    def load(path: Optional[str] = None) -> "Config":
        target = Path(
            path
            or os.environ.get("SYNTEX_CONFIG")
            or (base_dir() / CONFIG_NAME)
        )
        cfg = Config()
        if target.exists():
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
            except Exception:
                raw = {}
            cfg = Config.from_dict(raw)
        cfg.path = str(target)
        cfg.apply_env()
        cfg.general.clamp()
        return cfg

    @staticmethod
    def from_dict(raw: Dict[str, Any]) -> "Config":
        def build(cls, key):
            section = raw.get(key) or {}
            allowed = {f for f in cls.__dataclass_fields__}
            return cls(**{k: v for k, v in section.items() if k in allowed})

        return Config(
            general=build(GeneralConfig, "general"),
            proxy=build(ProxyConfig, "proxy"),
            captcha=build(CaptchaConfig, "captcha"),
            notify=build(NotifyConfig, "notify"),
            bot=build(BotConfig, "bot"),
            modules=build(ModuleConfig, "modules"),
        )

    def apply_env(self) -> "Config":
        """Env vars win (handy for docker / systemd)."""
        env = os.environ
        if env.get("SYNTEX_THREADS"):
            self.general.threads = int(env["SYNTEX_THREADS"])
        if env.get("SYNTEX_TIMEOUT"):
            self.general.timeout = int(env["SYNTEX_TIMEOUT"])
        if env.get("SYNTEX_PROXY_FILE"):
            self.proxy.file = env["SYNTEX_PROXY_FILE"]
            self.proxy.enabled = True
        if env.get("SYNTEX_PROXY"):
            self.proxy.enabled = True
        if env.get("DISCORD_WEBHOOK"):
            self.notify.discord_webhook = env["DISCORD_WEBHOOK"]
        if env.get("BOT_TOKEN"):
            self.bot.token = env["BOT_TOKEN"]
        if env.get("OWNER_ID"):
            try:
                self.bot.owner_id = int(env["OWNER_ID"])
            except ValueError:
                pass
        if env.get("CAPTCHA_KEY"):
            self.captcha.api_key = env["CAPTCHA_KEY"]
        return self

    # -- helpers ---------------------------------------------------------- #
    def module_opts(self, name: str) -> Dict[str, Any]:
        return getattr(self.modules, name, {}) or {}


# --------------------------------------------------------------------------- #
# Proxy file helpers
# --------------------------------------------------------------------------- #
def load_proxy_file(path: str) -> List[str]:
    """Read a proxy list: ``host:port``, ``user:pass@host:port`` or URLs."""
    if not path:
        return []
    target = Path(path)
    if not target.exists():
        return []
    out: List[str] = []
    for line in target.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.append(normalize_proxy(line))
    return [p for p in out if p]


def normalize_proxy(value: str) -> str:
    """``1.2.3.4:8080`` -> ``http://1.2.3.4:8080`` (keeps scheme if present)."""
    value = (value or "").strip()
    if not value:
        return ""
    if "://" in value:
        return value
    return f"http://{value}"


def load_combos(path: str) -> List[str]:
    """Read a combo file **or** a folder / ``.zip`` (recursive, deduped)."""
    from .core.sources import scan_paths

    if not path:
        return []
    target = Path(path).expanduser()
    if not target.exists():
        return []
    return [combo.raw for combo in scan_paths([target]).combos]


DEFAULT_CONFIG = Config()
