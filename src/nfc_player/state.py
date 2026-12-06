"""Where each music card stopped: state.json in the data dir, next to cards.yaml.

Format (version 1):

    {
      "version": 1,
      "positions": {
        "04A1B2C3D4E580": {
          "uri": "library://playlist/12",
          "index": 3,
          "elapsed": 61.5,
          "played_at": 1796572800.0
        }
      }
    }

- `uri`: what the card played when the position was taken. A card relinked to other content
  in cards.yaml no longer matches, so its old position is ignored.
- `index`: queue index (0-based), `elapsed`: seconds into that item.
- `played_at`: Unix time (UTC seconds) when it was last playing; decides the resume window.

Written only on events (card gone for good, swap), never periodically: the SD card wears.
Written atomically (temp file in the same directory, fsync, `os.replace`), because the box
is unplugged without warning. A missing or unreadable file means "no positions".
"""

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

log = logging.getLogger(__name__)

FORMAT_VERSION = 1


@dataclass(frozen=True)
class Position:
    """A spot in the player queue: item `index`, `elapsed` seconds into it."""

    index: int
    elapsed: float


@dataclass(frozen=True)
class CardPosition:
    uri: str
    index: int
    elapsed: float
    played_at: float

    @property
    def position(self) -> Position:
        return Position(self.index, self.elapsed)


def parse_state(text: str) -> dict[str, CardPosition]:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("top level must be an object")
    if data.get("version") != FORMAT_VERSION:
        raise ValueError(f"unsupported state.json version {data.get('version')!r}")
    positions = data.get("positions", {})
    if not isinstance(positions, dict):
        raise ValueError("'positions' must be an object")
    return {
        uid: CardPosition(
            uri=str(entry["uri"]),
            index=int(entry["index"]),
            elapsed=float(entry["elapsed"]),
            played_at=float(entry["played_at"]),
        )
        for uid, entry in positions.items()
    }


def dump_state(positions: dict[str, CardPosition]) -> str:
    body = {"version": FORMAT_VERSION, "positions": {u: asdict(p) for u, p in positions.items()}}
    return json.dumps(body, indent=2, sort_keys=True) + "\n"


def write_atomically(path: Path, text: str) -> None:
    """Readers see the old file or the new one, never half of it, even after a power cut."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class PositionStore:
    """Loaded once at start: this process is the only writer."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._positions = self._load()

    def get(self, uid: str) -> CardPosition | None:
        return self._positions.get(uid)

    def put(self, uid: str, position: CardPosition) -> None:
        self._positions[uid] = position
        try:
            write_atomically(self._path, dump_state(self._positions))
        except OSError as err:
            # Kept in memory; losing a resume position must not stop playback.
            log.error("could not write %s: %s", self._path, err)

    def _load(self) -> dict[str, CardPosition]:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            log.info("%s not found, no saved positions yet", self._path)
            return {}
        except OSError as err:
            log.error("could not read %s, starting without positions: %s", self._path, err)
            return {}
        try:
            positions = parse_state(text)
        except (ValueError, KeyError, TypeError) as err:
            # json.JSONDecodeError is a ValueError. The next save overwrites the file.
            log.error("%s is invalid, starting without positions: %s", self._path, err)
            return {}
        log.info("loaded %d saved position(s) from %s", len(positions), self._path)
        return positions
