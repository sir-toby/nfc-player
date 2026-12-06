"""What a card on or off the reader does: debounced removal, swap, resume per card.

- Card off starts the removal debounce. The same card back within it changes nothing; a
  different linked card swaps at once; when it runs out, the position is saved, then stop.
- Music (playlist, album, track) resumes where the card left off if it played within the
  resume window, else starts over. Audiobooks resume through Audiobookshelf, radio is live:
  both are just played again.
- A card found on the reader at start while MA already plays its content (the container
  restarted, MA did not) is adopted: no command, so playback runs on without a hiccup.
- An unknown card is not a swap: it changes nothing, so a pending debounce runs out as usual
  and whatever plays stops then. Its UID is logged, which is how a new card is found.

Events and debounce expiry run one at a time under a lock, so an expiry never interleaves
with a card being placed.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from .cards import Card, normalize_uid
from .reader import CardOff, CardOn, Event, ReaderStatus
from .state import CardPosition, Position

log = logging.getLogger(__name__)

MUSIC_TYPES = frozenset({"playlist", "album", "track"})


class Cards(Protocol):
    def get(self, uid: str) -> Card | None: ...


class Music(Protocol):
    async def play(self, uri: str, start: Position | None = None) -> None: ...
    async def stop(self) -> None: ...
    def position(self, uri: str) -> Position | None: ...
    def playing(self, uri: str) -> bool: ...


class Positions(Protocol):
    def get(self, uid: str) -> CardPosition | None: ...
    def put(self, uid: str, position: CardPosition) -> None: ...


class Timer(Protocol):
    def cancel(self) -> object: ...


Schedule = Callable[[float, Callable[[], Awaitable[None]]], Timer]


def call_later(delay: float, callback: Callable[[], Awaitable[None]]) -> asyncio.Task[None]:
    """Run `callback` after `delay` seconds; cancelling the task drops it."""

    async def run() -> None:
        await asyncio.sleep(delay)
        await callback()

    return asyncio.create_task(run())


class Controller:
    def __init__(
        self,
        cards: Cards,
        music: Music,
        positions: Positions,
        *,
        debounce: float = 2.0,
        resume_window: float = 30 * 60.0,
        clock: Callable[[], float] = time.time,
        schedule: Schedule = call_later,
    ) -> None:
        self._cards = cards
        self._music = music
        self._positions = positions
        self._debounce = debounce
        self._resume_window = resume_window
        self._clock = clock
        self._schedule = schedule
        self._lock = asyncio.Lock()
        self._pending: Timer | None = None
        self._generation = 0
        # The card whose content plays: on the reader, or lifted and within the debounce.
        self.current: Card | None = None
        self.last_unknown_uid: str | None = None

    @property
    def removal_pending(self) -> bool:
        return self._pending is not None

    async def handle(self, event: Event) -> None:
        async with self._lock:
            try:
                match event:
                    case CardOn(uid):
                        await self._card_on(uid)
                    case CardOff(uid):
                        self._card_off(uid)
                    case ReaderStatus(present):
                        log.info("reader %s", "ready" if present else "gone")
            except Exception as err:  # noqa: BLE001 - one failed command must not stop the box
                log.error("%s failed: %s", event, err)

    async def _card_on(self, uid: str) -> None:
        current = self.current
        if current is not None and current.uid == normalize_uid(uid):
            if self._pending is not None:
                log.info("card %s back within the debounce: playback continues", uid)
                self._cancel_pending()
            return

        card = self._cards.get(uid)
        if card is None:
            self.last_unknown_uid = uid
            log.warning("unknown card %s", uid)
            return
        self.last_unknown_uid = None
        if current is not None:
            log.info("swap: %s -> %s", current.name, card.name)
            self._cancel_pending()
            self._save(current)
        if current is None and self._music.playing(card.uri):
            self.current = card
            log.info("card %s on: %s already playing, adopting", card.uid, card.name)
            return
        self.current = card
        await self._start(card)

    def _card_off(self, uid: str) -> None:
        if self.last_unknown_uid == uid:
            self.last_unknown_uid = None
        current = self.current
        if current is None or current.uid != normalize_uid(uid) or self._pending is not None:
            return
        self._generation += 1
        generation = self._generation
        self._pending = self._schedule(self._debounce, lambda: self._expire(generation))

    async def shutdown(self) -> None:
        """Let a pending removal take effect now: once the service is gone, nobody would stop."""
        async with self._lock:
            if self._pending is not None:
                self._cancel_pending()
                await self._remove_current()

    async def _expire(self, generation: int) -> None:
        async with self._lock:
            if generation != self._generation or self._pending is None:
                return  # cancelled while waiting for the lock
            self._pending = None
            await self._remove_current()

    async def _remove_current(self) -> None:
        card, self.current = self.current, None
        if card is None:
            return
        log.info("card %s gone: stopping %s", card.uid, card.name)
        try:
            self._save(card)
            await self._music.stop()
        except Exception as err:  # noqa: BLE001
            log.error("stopping %s failed: %s", card.name, err)

    def _cancel_pending(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None
        self._generation += 1

    def _save(self, card: Card) -> None:
        """Remember where `card` is, read before the queue is stopped or replaced."""
        if card.type not in MUSIC_TYPES:
            return
        try:
            position = self._music.position(card.uri)
        except Exception as err:  # noqa: BLE001 - a lost position must not block the stop/swap
            log.warning("could not read the position of %s: %s", card.name, err)
            return
        if position is None:
            log.info("queue no longer plays %s, keeping its saved position", card.name)
            return
        self._positions.put(
            card.uid,
            CardPosition(card.uri, position.index, position.elapsed, played_at=self._clock()),
        )

    async def _start(self, card: Card) -> None:
        start = self._resume_point(card)
        if start is None:
            log.info("card %s on: playing %s (%s)", card.uid, card.name, card.uri)
        else:
            log.info(
                "card %s on: resuming %s at item %d, %.0f s",
                card.uid,
                card.name,
                start.index,
                start.elapsed,
            )
        await self._music.play(card.uri, start)

    def _resume_point(self, card: Card) -> Position | None:
        if card.type not in MUSIC_TYPES:
            return None
        saved = self._positions.get(card.uid)
        if saved is None or saved.uri != card.uri:
            return None
        if not 0 <= self._clock() - saved.played_at < self._resume_window:
            return None
        return saved.position
