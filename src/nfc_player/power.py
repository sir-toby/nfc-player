import contextlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .buttons import Actions

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PowerChanged:
    on: bool


class Power:
    def __init__(self, off_marker: Path, on_change: Callable[[PowerChanged], None]) -> None:
        self._off_marker = off_marker
        self._on_change = on_change
        self._on = not off_marker.exists()

    @property
    def on(self) -> bool:
        return self._on

    def switch(self, on: bool) -> None:
        if on == self._on:
            return
        self._persist(on)
        self._on = on
        log.info("player switched %s", "on" if on else "off")
        self._on_change(PowerChanged(on))

    def _persist(self, on: bool) -> None:
        try:
            self._mark(on)
            self._sync_directory()
        except OSError:
            with contextlib.suppress(OSError):
                self._mark(self._on)
            raise

    def _mark(self, on: bool) -> None:
        if on:
            self._off_marker.unlink(missing_ok=True)
        else:
            self._off_marker.touch()

    def _sync_directory(self) -> None:
        directory = os.open(self._off_marker.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


class ActionsWhileOn:
    def __init__(self, actions: Actions, power: Power) -> None:
        self._actions = actions
        self._power = power

    async def volume_step(self, up: bool) -> None:
        if self._power.on:
            await self._actions.volume_step(up)

    async def skip(self, forward: bool) -> None:
        if self._power.on:
            await self._actions.skip(forward)
