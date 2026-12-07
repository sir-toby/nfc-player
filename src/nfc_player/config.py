"""Settings from the environment. Documented in README.md#configuration and .env.example."""

import os
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(Exception):
    pass


# What happens when a card's content runs out, per type. Radio has no entry: a station never ends.
ON_END_DEFAULTS = {"playlist": "repeat", "album": "stop", "track": "stop", "audiobook": "stop"}
ON_END_CHOICES = frozenset({"repeat", "stop"})


@dataclass(frozen=True)
class Settings:
    ma_url: str
    ma_token: str
    ma_player_id: str
    data_dir: Path
    http_port: int
    log_level: str
    resume_window_minutes: float = 30.0
    card_remove_debounce_seconds: float = 2.0
    on_end: dict[str, str] = field(default_factory=lambda: dict(ON_END_DEFAULTS))

    @property
    def repeat_types(self) -> frozenset[str]:
        return frozenset(kind for kind, action in self.on_end.items() if action == "repeat")

    @property
    def cards_file(self) -> Path:
        return self.data_dir / "cards.yaml"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "state.json"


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
        card_remove_debounce_seconds=_number(env, "CARD_REMOVE_DEBOUNCE_SECONDS", 2.0),
        on_end=_on_end(env),
    )
