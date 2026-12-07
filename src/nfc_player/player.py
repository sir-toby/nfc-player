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
- Content that runs out repeats or stops per type (`repeat_types`). Content that ended starts
  at the top next time, a finished audiobook too.
- Last action wins: once MA's queue no longer plays the card's content (other music started
  in the MA app), the card is detached. Its last position seen in the queue is saved, lifting
  it does nothing, placing it again resumes. Pause, skip or volume from the app are not a
  takeover: the queue still plays the card's content.

Events, queue updates and debounce expiry run one at a time under a lock, so an expiry never
interleaves with a card being placed.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import replace
from typing import Protocol

from .cards import Card, normalize_uid
from .music import QueueChanged
from .reader import CardOff, CardOn, Event, ReaderStatus
from .state import CardPosition, Position

log = logging.getLogger(__name__)

MUSIC_TYPES = frozenset({"playlist", "album", "track"})
ENDING_TYPES = MUSIC_TYPES | {"audiobook"}  # radio is live, it never ends


class Cards(Protocol):
    def get(self, uid: str) -> Card | None: ...


class Music(Protocol):
    async def play(
        self,
        uri: str,
        start: Position | None = None,
        *,
        repeat: bool | None = None,
        from_start: bool = False,
    ) -> None: ...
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
        repeat_types: Collection[str] = frozenset({"playlist"}),
        clock: Callable[[], float] = time.time,
        schedule: Schedule = call_later,
    ) -> None:
        self._cards = cards
        self._music = music
        self._positions = positions
        self._debounce = debounce
        self._resume_window = resume_window
        self._repeat_types = frozenset(repeat_types)
        self._clock = clock
        self._schedule = schedule
        self._lock = asyncio.Lock()
        self._pending: Timer | None = None
        self._generation = 0
        # The card whose content plays: on the reader, or lifted and within the debounce.
        self.current: Card | None = None
        self.last_unknown_uid: str | None = None
        # Queue updates about the current card, see `_queue_changed`.
        self._seen = False
        self._last_position: Position | None = None
        self._ended = False

    @property
    def removal_pending(self) -> bool:
        return self._pending is not None

    async def handle(self, event: Event | QueueChanged) -> None:
        async with self._lock:
            try:
                match event:
                    case CardOn(uid):
                        await self._card_on(uid)
                    case CardOff(uid):
                        self._card_off(uid)
                    case ReaderStatus(present):
                        log.info("reader %s", "ready" if present else "gone")
                    case QueueChanged():
                        self._queue_changed(event)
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
            self._follow(seen=True, position=self._music.position(card.uri))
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
        saved = self._positions.get(card.uid)
        ended = saved is not None and saved.uri == card.uri and saved.ended
        start = self._resume_point(card)
        if ended:
            log.info("card %s on: %s ended last time, from the top", card.uid, card.name)
        elif start is None:
            log.info("card %s on: playing %s (%s)", card.uid, card.name, card.uri)
        else:
            log.info(
                "card %s on: resuming %s at item %d, %.0f s",
                card.uid,
                card.name,
                start.index,
                start.elapsed,
            )
        self._follow(seen=False, position=None)
        repeat = card.type in self._repeat_types if card.type in ENDING_TYPES else None
        # Music from the top is just no resume point; an audiobook's position is the provider's.
        from_start = ended and card.type not in MUSIC_TYPES
        await self._music.play(card.uri, start, repeat=repeat, from_start=from_start)
        if from_start and saved is not None:
            # Started over once; from now on the provider's own resume position is right again.
            self._positions.put(card.uid, replace(saved, ended=False))

    def _follow(self, *, seen: bool, position: Position | None) -> None:
        self._seen, self._last_position, self._ended = seen, position, False

    def _queue_changed(self, queue: QueueChanged) -> None:
        """Follow the current card's content in MA's queue: track it, see it end or go.

        Detach guard: after the box's own commands the queue passes through old, empty and
        loading states. So a takeover counts only once the queue has been seen *playing* the
        card's content since the box started it (`_seen`). Updates that were already on their
        way still show the content before the command (not playing, or other content), so they
        neither confirm nor detach. If the queue never matches the card's URI, the card is
        simply never detached: lifting it stops, as before.
        """
        card = self.current
        if card is None:
            return
        if not queue.plays(card.uri):
            if self._seen:
                self._detach(card)
            return
        if not self._seen:
            if not queue.playing:
                return
            self._seen = True
        if queue.position is not None:
            self._last_position = queue.position
        if queue.ended and not self._ended and card.type in ENDING_TYPES:
            log.info("%s ended", card.name)
            self._positions.put(
                card.uid, CardPosition(card.uri, 0, 0.0, played_at=self._clock(), ended=True)
            )
        self._ended = queue.ended

    def _detach(self, card: Card) -> None:
        """MA plays something else now: forget the card, keep where it was."""
        log.info("MA queue took over from card %s: %s detached", card.uid, card.name)
        self._cancel_pending()
        self.current = None
        position = self._last_position
        if card.type in MUSIC_TYPES and position is not None:
            self._positions.put(
                card.uid,
                CardPosition(
                    card.uri,
                    position.index,
                    position.elapsed,
                    played_at=self._clock(),
                    ended=self._ended,
                ),
            )

    def _resume_point(self, card: Card) -> Position | None:
        if card.type not in MUSIC_TYPES:
            return None
        saved = self._positions.get(card.uid)
        if saved is None or saved.uri != card.uri or saved.ended:
            return None
        if not 0 <= self._clock() - saved.played_at < self._resume_window:
            return None
        return saved.position
