"""The NFC reader: pyscard's monitors (threads) turned into events for the asyncio loop.

- `CardMonitor` reports tags appearing and disappearing, including across a reader replug
  (pyscard watches pcscd's PnP pseudo-reader).
- `ReaderMonitor` reports readers appearing; each new reader gets the buzzer switched off.
- Only the UID is read (`FF CA 00 00 00`). Tags are never written.

pyscard is imported lazily, so the rest of the service and its tests run without it.
"""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

log = logging.getLogger(__name__)

GET_UID = [0xFF, 0xCA, 0x00, 0x00, 0x00]

# ACR1552U escape commands "Get/Set UI Behaviour" (REF-ACR1552U-Series 1.09, 6.2.9-6.2.10).
# Bits 3, 4, 5 are the buzzer on tag presence, tag removal and power-up; the other bits are
# LEDs, so the current value is read back and only the buzzer bits are cleared. The reader
# stores the setting, hence no write when it is already off.
# Needs ifdDriverOptions=0x0001 in libccid's Info.plist (set in the image).
READ_PICC_BEHAVIOUR = [0xE0, 0x00, 0x00, 0x21, 0x00]
WRITE_PICC_BEHAVIOUR = [0xE0, 0x00, 0x00, 0x21, 0x01]
BUZZER_BITS = 0x38
# libccid's IOCTL_SMARTCARD_VENDOR_IFD_EXCHANGE = SCARD_CTL_CODE(1). Windows drivers use 3500,
# which libccid answers with IFD_ERROR_NOT_SUPPORTED ("Card not transacted: 606").
ESCAPE_CONTROL_CODE = 1


class ReaderError(Exception):
    pass


@dataclass(frozen=True)
class TagOn:
    uid: str


@dataclass(frozen=True)
class TagOff:
    uid: str


@dataclass(frozen=True)
class ReaderStatus:
    present: bool


Event = TagOn | TagOff | ReaderStatus
Emit = Callable[[Event], None]


class _TagLike(Protocol):
    reader: str


class _Connection(Protocol):
    def connect(self, mode: int = ...) -> None: ...
    def disconnect(self) -> None: ...
    def transmit(self, command: list[int]) -> tuple[list[int], int, int]: ...
    def control(self, code: int, command: list[int]) -> list[int]: ...


class _Connectable(Protocol):
    def createConnection(self) -> _Connection: ...


class _Tag(_TagLike, _Connectable, Protocol):
    pass


class _Monitor(Protocol):
    def deleteObserver(self, observer: object) -> None: ...


def is_contactless(reader_name: str) -> bool:
    """Figures lie in the NFC field; the reader's SAM (contact chip) slot never holds one."""
    return "SAM" not in reader_name


def uid_from_response(data: list[int], sw1: int, sw2: int) -> str:
    if (sw1, sw2) != (0x90, 0x00) or not data:
        raise ReaderError(f"GET UID failed: SW {sw1:02X}{sw2:02X}")
    return bytes(data).hex().upper()


def switch_buzzer_off(control: Callable[[list[int]], list[int]]) -> bool:
    """Clear the buzzer bit via escape commands. Returns True if a write was needed."""
    response = control(READ_PICC_BEHAVIOUR)
    if len(response) < 6 or response[0] != 0xE1:
        raise ReaderError(f"unexpected answer to READ_PICC_BEHAVIOUR: {bytes(response).hex()}")
    current = response[-1]
    wanted = current & ~BUZZER_BITS
    if wanted == current:
        return False
    control([*WRITE_PICC_BEHAVIOUR, wanted])
    return True


class TagTracker:
    """Turns added/removed tags per reader into TagOn/TagOff with UIDs.

    pyscard identifies a tag by (reader, ATR), and every NTAG has the same ATR, so the UID
    is read once on arrival and remembered per reader for the removal.
    """

    def __init__(self, read_uid: Callable[[_Tag], str], emit: Emit) -> None:
        self._read_uid = read_uid
        self._emit = emit
        self._uids: dict[str, str] = {}

    def update(self, added: Iterable[_Tag], removed: Iterable[_TagLike]) -> None:
        # Removals first: a swap within one poll then reads as off + on, in that order.
        for tag in removed:
            uid = self._uids.pop(tag.reader, None)
            if uid is not None:
                self._emit(TagOff(uid))
        for tag in added:
            if not is_contactless(tag.reader):
                continue
            try:
                uid = self._read_uid(tag)
            except Exception as err:  # noqa: BLE001 - a bad read must not kill the monitor
                log.warning("could not read UID on %s: %s", tag.reader, err)
                continue
            self._uids[tag.reader] = uid
            self._emit(TagOn(uid))


class ReaderTracker:
    """Keeps the set of connected readers and switches the buzzer off on each new one."""

    def __init__(self, buzzer_off: Callable[[_Connectable], None], emit: Emit) -> None:
        self._buzzer_off = buzzer_off
        self._emit = emit
        self._names: set[str] = set()

    @property
    def present(self) -> bool:
        return bool(self._names)

    def update(self, added: Iterable[_Connectable], removed: Iterable[object]) -> None:
        before = self.present
        for reader in removed:
            self._names.discard(str(reader))
            log.warning("reader removed: %s", reader)
        for reader in added:
            self._names.add(str(reader))
            log.info("reader connected: %s", reader)
            try:
                self._buzzer_off(reader)
            except Exception as err:  # noqa: BLE001
                # A reader with a SAM slot shows up twice; the SAM side refuses UI commands.
                log.debug("buzzer-off failed on %s: %s", reader, err)
        if self.present != before:
            self._emit(ReaderStatus(self.present))


def _read_uid(tag: _Tag) -> str:
    connection = tag.createConnection()
    connection.connect()
    try:
        data, sw1, sw2 = connection.transmit(GET_UID)
    finally:
        connection.disconnect()
    return uid_from_response(data, sw1, sw2)


def _buzzer_off(reader: _Connectable) -> None:
    from smartcard.scard import SCARD_CTL_CODE, SCARD_SHARE_DIRECT

    connection = reader.createConnection()
    connection.connect(mode=SCARD_SHARE_DIRECT)
    try:
        code = SCARD_CTL_CODE(ESCAPE_CONTROL_CODE)
        changed = switch_buzzer_off(lambda command: connection.control(code, command))
    finally:
        connection.disconnect()
    log.info("buzzer %s on %s", "switched off" if changed else "already off", reader)


class Reader:
    """Starts pyscard's monitors; events reach `emit` from pyscard's threads."""

    def __init__(self, emit: Emit) -> None:
        self._tags = TagTracker(_read_uid, emit)
        self._readers = ReaderTracker(_buzzer_off, emit)
        self._monitors: list[tuple[_Monitor, object]] = []

    @property
    def present(self) -> bool:
        return self._readers.present

    def start(self) -> None:
        from smartcard.CardMonitoring import CardMonitor, CardObserver
        from smartcard.ReaderMonitoring import ReaderMonitor, ReaderObserver

        readers, tags = self._readers, self._tags

        class _Readers(ReaderObserver):  # type: ignore[misc]
            def update(
                self, observable: object, handlers: tuple[list[_Connectable], list[_Connectable]]
            ) -> None:
                readers.update(*handlers)

        class _Tags(CardObserver):  # type: ignore[misc]
            def update(self, observable: object, handlers: tuple[list[_Tag], list[_Tag]]) -> None:
                tags.update(*handlers)

        # Readers first, so the buzzer is off before the first tag is seen.
        reader_monitor, reader_observer = ReaderMonitor(), _Readers()
        reader_monitor.addObserver(reader_observer)
        tag_monitor, tag_observer = CardMonitor(), _Tags()
        tag_monitor.addObserver(tag_observer)
        self._monitors = [(reader_monitor, reader_observer), (tag_monitor, tag_observer)]

    def stop(self) -> None:
        for monitor, observer in self._monitors:
            monitor.deleteObserver(observer)
        self._monitors = []
