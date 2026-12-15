"""Voice messages: audio files in <data>/voice/, played by MA over HTTP from this service.

- A voice tag's URI is `builtin://track/<VOICE_BASE_URL>/voice/<id>.<ext>`. Without the
  `builtin://track/` prefix MA takes a plain URL for a sound effect, which never ends.
- `<id>` is random and made here; the extension comes from the file's first bytes, never from
  the browser. Only names matching `FILE_NAME` are written, served or deleted.
- New files are written to a temp name, fsynced and renamed, like tags.yaml. A file no tag
  points to is deleted (`delete_orphans`).
"""

import logging
import os
import re
import secrets
from pathlib import Path

log = logging.getLogger(__name__)

URI_PREFIX = "builtin://track/"
MAX_BYTES = 20 * 1024 * 1024
SNIFF_BYTES = 12  # enough for every signature below
TEMP_PREFIX = ".upload-"
FILE_NAME = re.compile(r"[A-Za-z0-9_-]{22}\.(ogg|webm|m4a|aac|mp3|wav|flac)")
_URI_FILE = re.compile(r".*/voice/(" + FILE_NAME.pattern + r")")

MEDIA_TYPES = {
    "ogg": "audio/ogg",
    "webm": "audio/webm",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "flac": "audio/flac",
}


def sniff(head: bytes) -> str | None:
    """The extension for an audio container recognised by its first bytes, else None."""
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"\x1a\x45\xdf\xa3"):  # EBML: WebM / Matroska
        return "webm"
    if head[4:8] == b"ftyp":  # MP4 / M4A
        return "m4a"
    # ADTS (raw AAC, e.g. Signal voice notes): sync 0xFFF and layer 00. Before MP3, whose
    # frame sync 0xFFE overlaps it and whose layer is never 00.
    if len(head) >= 2 and head[0] == 0xFF and head[1] & 0xF6 == 0xF0:
        return "aac"
    if head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "wav"
    if head.startswith(b"fLaC"):
        return "flac"
    return None


def file_of(uri: str) -> str | None:
    """The file name a voice URI points to, whatever base URL it was made with."""
    match = _URI_FILE.fullmatch(uri) if uri.startswith(URI_PREFIX) else None
    return match.group(1) if match else None


class TooLarge(Exception):
    pass


class NotAudio(Exception):
    pass


class Upload:
    """One file being received: written to a temp name in the voice dir until `commit`."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.size = 0
        self.extension: str | None = None
        self._head = b""
        self._file = open(  # noqa: SIM115 - closed in commit/discard
            directory / f"{TEMP_PREFIX}{secrets.token_hex(8)}.tmp", "xb"
        )
        self.temp = Path(self._file.name)

    def write(self, chunk: bytes) -> None:
        """TooLarge past MAX_BYTES, NotAudio once the first bytes match no audio container."""
        self.size += len(chunk)
        if self.size > MAX_BYTES:
            raise TooLarge
        if self.extension is None and len(self._head) < SNIFF_BYTES:
            self._head += chunk[: SNIFF_BYTES - len(self._head)]
            if len(self._head) == SNIFF_BYTES:
                self._check_head()
        self._file.write(chunk)

    def finish(self) -> None:
        """All bytes are in: flush to disk. NotAudio for a file shorter than the signatures."""
        if self.extension is None:
            self._check_head()
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()

    def commit(self) -> str:
        """Rename to the final name; returns it."""
        name = f"{secrets.token_urlsafe(16)}.{self.extension}"
        os.replace(self.temp, self.directory / name)
        return name

    def discard(self) -> None:
        self._file.close()
        self.temp.unlink(missing_ok=True)

    def _check_head(self) -> None:
        self.extension = sniff(self._head)
        if self.extension is None:
            raise NotAudio


class VoiceFiles:
    """The voice dir and the base URL MA reaches it at; `base_url=None` means disabled."""

    def __init__(self, data_dir: Path, base_url: str | None) -> None:
        self.directory = data_dir / "voice"
        self.base_url = base_url

    @property
    def enabled(self) -> bool:
        return self.base_url is not None

    def uri(self, name: str) -> str:
        return f"{URI_PREFIX}{self.base_url}/voice/{name}"

    def path(self, name: str) -> Path | None:
        """The file for a served name, or None: bad name or no such file."""
        if not FILE_NAME.fullmatch(name):
            return None
        path = self.directory / name
        return path if path.is_file() else None

    def upload(self) -> Upload:
        return Upload(self.directory)

    def delete(self, name: str) -> None:
        if FILE_NAME.fullmatch(name):
            (self.directory / name).unlink(missing_ok=True)

    def delete_orphans(self, uris: list[str], *, temp_files: bool = False) -> None:
        """Delete the voice files none of `uris` points to; `temp_files` also leftover uploads.

        Temp files only at startup: later one may belong to an upload in progress.
        """
        keep = {name for uri in uris if (name := file_of(uri))}
        try:
            entries = list(self.directory.iterdir())
        except FileNotFoundError:
            return
        for path in entries:
            orphan = FILE_NAME.fullmatch(path.name) and path.name not in keep
            leftover = temp_files and path.name.startswith(TEMP_PREFIX)
            if orphan or leftover:
                try:
                    path.unlink(missing_ok=True)
                    log.info("deleted unused voice file %s", path.name)
                except OSError as err:
                    log.error("could not delete %s: %s", path, err)
