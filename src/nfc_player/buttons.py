"""The buttons: a USB input device (evdev) turned into volume steps and track or chapter skips.

- Only key events count. The encoder also sends a constant stream of `EV_ABS` noise from an
  unconnected analog input and an `EV_MSC` scan event before every key: dropped silently.
- Press is value 1, release 0. The encoder sends no autorepeat (value 2), so holding a volume
  button repeats here: one step on press, then one every `REPEAT_SECONDS` until release.
- Next/previous act on press only; the rules are `MusicAssistant.skip`'s.
- A missing or unplugged device is logged once and opened again every `RETRY_SECONDS`, so
  replugging the buttons needs no restart. The service runs on without them.

evdev is imported lazily, so the rest of the service and its tests run without it.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Protocol

log = logging.getLogger(__name__)

EV_KEY = 1  # linux/input-event-codes.h
PRESS, RELEASE = 1, 0
REPEAT_SECONDS = 0.3
RETRY_SECONDS = 2.0


class InputEvent(Protocol):
    type: int
    code: int
    value: int


class Device(Protocol):
    def async_read_loop(self) -> AsyncIterator[InputEvent]: ...
    def close(self) -> None: ...


class Actions(Protocol):
    async def volume_step(self, up: bool) -> None: ...
    async def skip(self, forward: bool) -> None: ...


def open_device(path: str) -> Device:
    from evdev import InputDevice

    device: Device = InputDevice(path)
    return device


class Buttons:
    """Reads the device at `path`; `codes`: key code -> `prev`, `next`, `vol_down`, `vol_up`."""

    def __init__(
        self,
        path: str,
        codes: Mapping[int, str],
        music: Actions,
        *,
        open_device: Callable[[str], Device] = open_device,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._path = path
        self._codes = dict(codes)
        self._music = music
        self._open = open_device
        self._sleep = sleep
        self._device: Device | None = None
        self._held: dict[int, asyncio.Task[None]] = {}  # volume buttons held down

    @property
    def present(self) -> bool:
        return self._device is not None

    async def run(self) -> None:
        """Open the device, read it, and open it again when it goes; until cancelled."""
        quiet = False  # the device's absence has been logged
        while True:
            try:
                device = self._open(self._path)
            except OSError as err:
                if not quiet:
                    log.warning(
                        "buttons not available at %s (%s), retrying every %.0f s",
                        self._path,
                        err,
                        RETRY_SECONDS,
                    )
                    quiet = True
                await self._sleep(RETRY_SECONDS)
                continue
            self._device, quiet = device, False
            log.info("buttons connected: %s", self._path)
            try:
                async for event in device.async_read_loop():
                    await self.handle(event)
                log.warning("buttons: %s stopped sending", self._path)
            except OSError as err:  # ENODEV once unplugged
                log.warning("buttons lost: %s", err)
            finally:
                self._device = None
                self._release_all()
                with contextlib.suppress(OSError):
                    device.close()
            quiet = True  # lost is logged; the failed reopens until it is back are not
            await self._sleep(RETRY_SECONDS)

    async def handle(self, event: InputEvent) -> None:
        if event.type != EV_KEY:
            return  # ABS noise and MSC scan codes, many per second: no log
        action = self._codes.get(event.code)
        if action is None:
            if event.value == PRESS:
                log.info("unmapped button %d", event.code)
            return
        if event.value == PRESS:
            await self._press(event.code, action)
        elif event.value == RELEASE:
            self._release(event.code)
        # Value 2 (autorepeat) is ignored: the encoder sends none, the repeat is our own.

    async def _press(self, code: int, action: str) -> None:
        if action in ("vol_up", "vol_down"):
            if code not in self._held:
                self._held[code] = asyncio.create_task(self._hold(action == "vol_up"))
            return
        try:
            await self._music.skip(action == "next")
        except Exception as err:  # noqa: BLE001 - one failed press must not stop the buttons
            log.warning("%s failed: %s", action, err)

    async def _hold(self, up: bool) -> None:
        """One volume step now, then one every `REPEAT_SECONDS` until cancelled (release)."""
        while True:
            try:
                await self._music.volume_step(up)
            except Exception as err:  # noqa: BLE001
                log.warning("volume %s failed: %s", "up" if up else "down", err)
                return  # no repeat: one warning per press, not three a second
            await self._sleep(REPEAT_SECONDS)

    def _release(self, code: int) -> None:
        task = self._held.pop(code, None)
        if task is not None:
            task.cancel()

    def _release_all(self) -> None:
        """Unplugged while held: no release event will come."""
        for code in list(self._held):
            self._release(code)
