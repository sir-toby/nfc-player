"""The tag mapping in tags.yaml: UID -> what to play.

Format (version 1):

    version: 1
    tags:
      04A1B2C3D4E580:
        type: playlist
        uri: library://playlist/12
        name: Kinderlieder
        label: Blue elephant
      04B7C2D1E2F380:
        type: voice
        uri: builtin://track/http://box:8080/voice/Xq3...Zw.webm
        name: Gute Nacht von Oma
        label: Oma

`voice` is a message stored by the service itself (voice.py), not content from MA.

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
CONTENT_TYPES = frozenset({"playlist", "album", "track", "audiobook", "radio", "voice"})


class TagsError(Exception):
    pass


@dataclass(frozen=True)
class Tag:
    uid: str
    type: str
    uri: str
    name: str
    label: str | None = None


def normalize_uid(uid: str) -> str:
    """Upper-case hex without separators, so `04:a1:b2` and `04A1B2` are the same tag."""
    return "".join(ch for ch in str(uid) if ch.isalnum()).upper()


_NUMERIC_YAML_TAGS = frozenset(
    {"tag:yaml.org,2002:int", "tag:yaml.org,2002:float", "tag:yaml.org,2002:timestamp"}
)


class _TextLoader(yaml.SafeLoader):
    """SafeLoader without implicit numbers and dates: plain scalars stay the text written.

    A UID like `04123456` would otherwise be read as an octal int, `12345678` as an int and
    `1E5` as a float, and `str()` of those is no longer the UID on the tag.
    """

    yaml_implicit_resolvers = {
        first: [
            (yaml_tag, regexp)
            for yaml_tag, regexp in resolvers
            if yaml_tag not in _NUMERIC_YAML_TAGS
        ]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }


def parse_tags(text: str) -> dict[str, Tag]:
    data = yaml.load(text, Loader=_TextLoader) or {}  # a SafeLoader subclass: safe
    if not isinstance(data, dict):
        raise TagsError("top level must be a mapping")
    version = data.get("version", str(FORMAT_VERSION))
    if str(version).strip() != str(FORMAT_VERSION):
        raise TagsError(f"unsupported tags.yaml version {version!r}")
    entries = data.get("tags") or {}
    if not isinstance(entries, dict):
        raise TagsError("'tags' must be a mapping of UID to tag")

    tags: dict[str, Tag] = {}
    for raw_uid, entry in entries.items():
        uid = normalize_uid(raw_uid)
        if not isinstance(entry, dict):
            raise TagsError(f"tag {uid}: must be a mapping")
        missing = [key for key in ("type", "uri", "name") if not entry.get(key)]
        if missing:
            raise TagsError(f"tag {uid}: missing {', '.join(missing)}")
        if entry["type"] not in CONTENT_TYPES:
            raise TagsError(f"tag {uid}: unknown type {entry['type']!r}")
        if uid in tags:
            raise TagsError(f"tag {uid}: listed twice")
        tags[uid] = Tag(
            uid=uid,
            type=entry["type"],
            uri=str(entry["uri"]),
            name=str(entry["name"]),
            label=entry.get("label"),
        )
    return tags


HEADER = "# Written by nfc-player: link, rename and remove tags on its page (port 8080).\n"


def dump_tags(tags: dict[str, Tag]) -> str:
    entries: dict[str, dict[str, str]] = {}
    for tag in tags.values():
        entry = {"type": tag.type, "uri": tag.uri, "name": tag.name}
        if tag.label:
            entry["label"] = tag.label
        entries[normalize_uid(tag.uid)] = entry
    body = yaml.safe_dump(
        {"version": FORMAT_VERSION, "tags": entries}, sort_keys=False, allow_unicode=True
    )
    return HEADER + body


class TagStore:
    """tags.yaml, read when it changes on disk and written by the link page.

    Writes start from the file as it is on disk, not from the cache, and refuse an invalid
    file instead of overwriting a hand edit in progress. After a write the cache holds the new
    mapping at once, so the next tag placed sees it whatever the mtime granularity.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._stamp: tuple[int, int] | None = None
        self._missing = False  # logged once per disappearance, not on every poll
        self._tags: dict[str, Tag] = {}

    def get(self, uid: str) -> Tag | None:
        self._reload_if_changed()
        return self._tags.get(normalize_uid(uid))

    def all(self) -> list[Tag]:
        self._reload_if_changed()
        return list(self._tags.values())

    def link(self, uid: str, type: str, uri: str, name: str, label: str | None = None) -> Tag:
        """Link or relink `uid`. `label=None` keeps the existing label, "" removes it."""
        uid = normalize_uid(uid)
        tags = self._read_for_write()
        if label is None and (old := tags.get(uid)) is not None:
            label = old.label
        tag = Tag(uid=uid, type=type, uri=uri, name=name, label=label or None)
        tags[uid] = tag
        self._write(tags)
        return tag

    def rename(self, uid: str, label: str) -> Tag:
        """Set the label; an empty one removes it. KeyError if the tag is not linked."""
        uid = normalize_uid(uid)
        tags = self._read_for_write()
        old = tags[uid]
        tag = Tag(uid=uid, type=old.type, uri=old.uri, name=old.name, label=label or None)
        tags[uid] = tag
        self._write(tags)
        return tag

    def remove(self, uid: str) -> None:
        """KeyError if the tag is not linked."""
        tags = self._read_for_write()
        del tags[normalize_uid(uid)]
        self._write(tags)

    def read(self) -> dict[str, Tag]:
        """The file as it is on disk, not the cache; TagsError if it is invalid."""
        return self._read_for_write()

    def _read_for_write(self) -> dict[str, Tag]:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        try:
            return parse_tags(text)
        except yaml.YAMLError as err:
            raise TagsError(str(err)) from err

    def _write(self, tags: dict[str, Tag]) -> None:
        write_atomically(self._path, dump_tags(tags))
        self._stamp, self._tags, self._missing = _stamp(self._path.stat()), tags, False
        log.info("wrote %d tag(s) to %s", len(tags), self._path)

    def _reload_if_changed(self) -> None:
        try:
            stamp = _stamp(self._path.stat())
        except FileNotFoundError:
            if not self._missing:
                log.warning("%s not found, no tags are linked", self._path)
            self._stamp, self._tags, self._missing = None, {}, True
            return
        self._missing = False
        if stamp == self._stamp:
            return
        try:
            tags = parse_tags(self._path.read_text(encoding="utf-8"))
        except (TagsError, yaml.YAMLError) as err:
            # Keep the last good mapping: a typo while editing must not unlink every tag.
            log.error("%s is invalid, keeping the previous mapping: %s", self._path, err)
            self._stamp = stamp
            return
        self._stamp, self._tags = stamp, tags
        log.info("loaded %d tag(s) from %s", len(tags), self._path)


def _stamp(stat: os.stat_result) -> tuple[int, int]:
    """Inode and mtime in ns: an atomic replace is a new inode even within one mtime tick."""
    return stat.st_ino, stat.st_mtime_ns
