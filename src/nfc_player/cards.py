"""The card mapping in cards.yaml: UID -> what to play.

Format (version 1):

    version: 1
    cards:
      04A1B2C3D4E580:
        type: playlist
        uri: library://playlist/12
        name: Kinderlieder
        label: Blue elephant

The service owns the file: the link page writes it (atomically, writes serialized by the
caller). It is re-read whenever it changes on disk, so a hand edit still needs no restart.
"""

import logging
import os
from dataclasses import dataclass
from pathlib import Path

import yaml

from .state import write_atomically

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


_NUMERIC_TAGS = frozenset(
    {"tag:yaml.org,2002:int", "tag:yaml.org,2002:float", "tag:yaml.org,2002:timestamp"}
)


class _TextLoader(yaml.SafeLoader):
    """SafeLoader without implicit numbers and dates: plain scalars stay the text written.

    A UID like `04123456` would otherwise be read as an octal int, `12345678` as an int and
    `1E5` as a float, and `str()` of those is no longer the UID on the card.
    """

    yaml_implicit_resolvers = {
        first: [(tag, regexp) for tag, regexp in resolvers if tag not in _NUMERIC_TAGS]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }


def parse_cards(text: str) -> dict[str, Card]:
    data = yaml.load(text, Loader=_TextLoader) or {}  # a SafeLoader subclass: safe
    if not isinstance(data, dict):
        raise CardsError("top level must be a mapping")
    version = data.get("version", str(FORMAT_VERSION))
    if str(version).strip() != str(FORMAT_VERSION):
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


HEADER = "# Written by nfc-player: link, rename and remove cards on its page (port 8080).\n"


def dump_cards(cards: dict[str, Card]) -> str:
    entries: dict[str, dict[str, str]] = {}
    for card in cards.values():
        entry = {"type": card.type, "uri": card.uri, "name": card.name}
        if card.label:
            entry["label"] = card.label
        entries[normalize_uid(card.uid)] = entry
    body = yaml.safe_dump(
        {"version": FORMAT_VERSION, "cards": entries}, sort_keys=False, allow_unicode=True
    )
    return HEADER + body


class CardStore:
    """cards.yaml, read when it changes on disk and written by the link page.

    Writes start from the file as it is on disk, not from the cache, and refuse an invalid
    file instead of overwriting a hand edit in progress. After a write the cache holds the new
    mapping at once, so the next card placed sees it whatever the mtime granularity.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._stamp: tuple[int, int] | None = None
        self._missing = False  # logged once per disappearance, not on every poll
        self._cards: dict[str, Card] = {}

    def get(self, uid: str) -> Card | None:
        self._reload_if_changed()
        return self._cards.get(normalize_uid(uid))

    def all(self) -> list[Card]:
        self._reload_if_changed()
        return list(self._cards.values())

    def link(self, uid: str, type: str, uri: str, name: str, label: str | None = None) -> Card:
        """Link or relink `uid`. `label=None` keeps the existing label, "" removes it."""
        uid = normalize_uid(uid)
        cards = self._read_for_write()
        if label is None and (old := cards.get(uid)) is not None:
            label = old.label
        card = Card(uid=uid, type=type, uri=uri, name=name, label=label or None)
        cards[uid] = card
        self._write(cards)
        return card

    def rename(self, uid: str, label: str) -> Card:
        """Set the label; an empty one removes it. KeyError if the card is not linked."""
        uid = normalize_uid(uid)
        cards = self._read_for_write()
        old = cards[uid]
        card = Card(uid=uid, type=old.type, uri=old.uri, name=old.name, label=label or None)
        cards[uid] = card
        self._write(cards)
        return card

    def remove(self, uid: str) -> None:
        """KeyError if the card is not linked."""
        cards = self._read_for_write()
        del cards[normalize_uid(uid)]
        self._write(cards)

    def _read_for_write(self) -> dict[str, Card]:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        try:
            return parse_cards(text)
        except yaml.YAMLError as err:
            raise CardsError(str(err)) from err

    def _write(self, cards: dict[str, Card]) -> None:
        write_atomically(self._path, dump_cards(cards))
        self._stamp, self._cards, self._missing = _stamp(self._path.stat()), cards, False
        log.info("wrote %d card(s) to %s", len(cards), self._path)

    def _reload_if_changed(self) -> None:
        try:
            stamp = _stamp(self._path.stat())
        except FileNotFoundError:
            if not self._missing:
                log.warning("%s not found, no cards are linked", self._path)
            self._stamp, self._cards, self._missing = None, {}, True
            return
        self._missing = False
        if stamp == self._stamp:
            return
        try:
            cards = parse_cards(self._path.read_text(encoding="utf-8"))
        except (CardsError, yaml.YAMLError) as err:
            # Keep the last good mapping: a typo while editing must not unlink every card.
            log.error("%s is invalid, keeping the previous mapping: %s", self._path, err)
            self._stamp = stamp
            return
        self._stamp, self._cards = stamp, cards
        log.info("loaded %d card(s) from %s", len(cards), self._path)


def _stamp(stat: os.stat_result) -> tuple[int, int]:
    """Inode and mtime in ns: an atomic replace is a new inode even within one mtime tick."""
    return stat.st_ino, stat.st_mtime_ns
