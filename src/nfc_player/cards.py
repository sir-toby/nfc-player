"""The card mapping in cards.yaml: UID -> what to play.

Format (version 1):

    version: 1
    cards:
      04A1B2C3D4E580:
        type: playlist
        uri: library://playlist/12
        name: Kinderlieder
        label: Blue elephant

The file is re-read whenever its mtime changes, so a hand edit needs no restart.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

import yaml

log = logging.getLogger(__name__)

FORMAT_VERSION = 1
CONTENT_TYPES = frozenset({"playlist", "album", "track", "audiobook", "radio"})


class CardsError(Exception):
    pass


@dataclass(frozen=True)
class Card:
    uid: str
    type: str
    uri: str
    name: str
    label: str | None = None


def normalize_uid(uid: str) -> str:
    """Upper-case hex without separators, so `04:a1:b2` and `04A1B2` are the same card."""
    return "".join(ch for ch in str(uid) if ch.isalnum()).upper()


def parse_cards(text: str) -> dict[str, Card]:
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise CardsError("top level must be a mapping")
    version = data.get("version", FORMAT_VERSION)
    if version != FORMAT_VERSION:
        raise CardsError(f"unsupported cards.yaml version {version!r}")
    entries = data.get("cards") or {}
    if not isinstance(entries, dict):
        raise CardsError("'cards' must be a mapping of UID to card")

    cards: dict[str, Card] = {}
    for raw_uid, entry in entries.items():
        uid = normalize_uid(raw_uid)
        if not isinstance(entry, dict):
            raise CardsError(f"card {uid}: must be a mapping")
        missing = [key for key in ("type", "uri", "name") if not entry.get(key)]
        if missing:
            raise CardsError(f"card {uid}: missing {', '.join(missing)}")
        if entry["type"] not in CONTENT_TYPES:
            raise CardsError(f"card {uid}: unknown type {entry['type']!r}")
        if uid in cards:
            raise CardsError(f"card {uid}: listed twice")
        cards[uid] = Card(
            uid=uid,
            type=entry["type"],
            uri=str(entry["uri"]),
            name=str(entry["name"]),
            label=entry.get("label"),
        )
    return cards


class CardStore:
    """Read-only view of cards.yaml for now; the link page will write it later."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._mtime: float | None = None
        self._cards: dict[str, Card] = {}

    def get(self, uid: str) -> Card | None:
        self._reload_if_changed()
        return self._cards.get(normalize_uid(uid))

    def _reload_if_changed(self) -> None:
        try:
            mtime = self._path.stat().st_mtime
        except FileNotFoundError:
            log.warning("%s not found, no cards are linked", self._path)
            self._mtime, self._cards = None, {}
            return
        if mtime == self._mtime:
            return
        try:
            cards = parse_cards(self._path.read_text(encoding="utf-8"))
        except (CardsError, yaml.YAMLError) as err:
            # Keep the last good mapping: a typo while editing must not unlink every card.
            log.error("%s is invalid, keeping the previous mapping: %s", self._path, err)
            self._mtime = mtime
            return
        self._mtime, self._cards = mtime, cards
        log.info("loaded %d card(s) from %s", len(cards), self._path)
