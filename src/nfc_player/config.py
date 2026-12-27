"""Settings from the environment. Documented in README.md#configuration and .env.example."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


class ConfigError(Exception):
    pass


# What happens when a tag's content runs out, per type. Radio has no entry: a station never ends.
ON_END_DEFAULTS = {"playlist": "repeat", "album": "stop", "track": "stop", "audiobook": "stop"}
ON_END_CHOICES = frozenset({"repeat", "stop"})

# Button -> key code (evdev EV_KEY). The encoder's inputs 1-4 report 288-291 (BTN_TRIGGER,
# BTN_THUMB, BTN_THUMB2, BTN_TOP); which is which depends on the enclosure, so set per box.
BUTTON_DEFAULTS = {"prev": 288, "next": 289, "vol_down": 290, "vol_up": 291}
KEY_MAX = 767  # linux/input-event-codes.h


@dataclass(frozen=True)
class Settings:
    ma_url: str
    ma_token: str
    ma_player_id: str
    data_dir: Path
    http_port: int
    log_level: str
    resume_window_minutes: float = 30.0
    tag_remove_debounce_seconds: float = 2.0
    on_end: dict[str, str] = field(default_factory=lambda: dict(ON_END_DEFAULTS))
    voice_base_url: str | None = None
    buttons: str | None = None  # input device path; None: no buttons
    button_codes: dict[int, str] = field(
        default_factory=lambda: {code: action for action, code in BUTTON_DEFAULTS.items()}
    )

    @property
    def repeat_types(self) -> frozenset[str]:
        kinds = {kind for kind, action in self.on_end.items() if action == "repeat"}
        if "track" in kinds:
            kinds.add("voice")  # a voice message is a single track
        return frozenset(kinds)

    @property
    def tags_file(self) -> Path:
        return self.data_dir / "tags.yaml"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def off_marker(self) -> Path:
        return self.data_dir / "switched-off"


def _required(env: dict[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def _number(env: dict[str, str], name: str, default: float) -> float:
    raw = env.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if value < 0:
        raise ConfigError(f"{name} must not be negative")
    return value


def _on_end(env: dict[str, str]) -> dict[str, str]:
    on_end = {}
    for kind, default in ON_END_DEFAULTS.items():
        name = f"ON_END_{kind.upper()}"
        value = env.get(name, "").strip().lower() or default
        if value not in ON_END_CHOICES:
            raise ConfigError(f"{name} must be repeat or stop, got {value!r}")
        on_end[kind] = value
    return on_end


def _base_url(env: dict[str, str], name: str) -> str | None:
    raw = env.get(name, "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
        raise ConfigError(f"{name} must be an http(s) URL like http://<box>:8080, got {raw!r}")
    return raw.rstrip("/")


def _button_codes(env: dict[str, str]) -> dict[int, str]:
    """Key code -> action (`prev`, `next`, `vol_down`, `vol_up`) from BUTTON_*."""
    codes: dict[int, str] = {}
    for action, default in BUTTON_DEFAULTS.items():
        name = f"BUTTON_{action.upper()}"
        raw = env.get(name, "").strip()
        try:
            code = int(raw) if raw else default
        except ValueError:
            raise ConfigError(f"{name} must be a key code like {default}, got {raw!r}") from None
        if not 0 < code <= KEY_MAX:
            raise ConfigError(f"{name} must be a key code between 1 and {KEY_MAX}, got {code}")
        if code in codes:
            other = f"BUTTON_{codes[code].upper()}"
            raise ConfigError(f"{name} and {other} are both {code}")
        codes[code] = action
    return codes


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ) if env is None else env
    return Settings(
        ma_url=_required(env, "MA_URL"),
        ma_token=_required(env, "MA_TOKEN"),
        ma_player_id=_required(env, "MA_PLAYER_ID"),
        data_dir=Path(env.get("NFC_PLAYER_DATA", "/data")),
        http_port=int(env.get("HTTP_PORT", "8080")),
        log_level=env.get("LOG_LEVEL", "INFO").upper(),
        resume_window_minutes=_number(env, "RESUME_WINDOW_MINUTES", 30.0),
        tag_remove_debounce_seconds=_number(env, "TAG_REMOVE_DEBOUNCE_SECONDS", 2.0),
        on_end=_on_end(env),
        voice_base_url=_base_url(env, "VOICE_BASE_URL"),
        buttons=env.get("NFC_PLAYER_BUTTONS", "").strip() or None,
        button_codes=_button_codes(env),
    )
