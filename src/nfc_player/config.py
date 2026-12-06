"""Settings from the environment. Names match the stack README's Environment section."""

import os
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    ma_url: str
    ma_token: str
    ma_player_id: str
    data_dir: Path
    http_port: int
    log_level: str

    @property
    def cards_file(self) -> Path:
        return self.data_dir / "cards.yaml"


def _required(env: dict[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ) if env is None else env
    return Settings(
        ma_url=env.get("MA_URL", "ws://192.168.178.95:8095/ws"),
        ma_token=_required(env, "MA_TOKEN"),
        ma_player_id=_required(env, "MA_PLAYER_ID"),
        data_dir=Path(env.get("NFC_PLAYER_DATA", "/data")),
        http_port=int(env.get("HTTP_PORT", "8080")),
        log_level=env.get("LOG_LEVEL", "INFO").upper(),
    )
