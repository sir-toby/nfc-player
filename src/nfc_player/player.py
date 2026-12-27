"""What a tag on or off the reader does: debounced removal, swap, resume per tag.

- Tag off starts the removal debounce. The same tag back within it changes nothing; a
  different linked tag swaps at once; when it runs out, the position is saved, then stop.
- Music (playlist, album, track) resumes where the tag left off if it played within the
  resume window, else starts over. Audiobooks resume through Audiobookshelf, radio is live:
  both are just played again.
- A tag found on the reader at start while MA already plays its content (the container
  restarted, MA did not) is adopted: no command, so playback runs on without a hiccup.
- An unknown tag is not a swap: it changes nothing, so a pending debounce runs out as usual
  and whatever plays stops then. Its UID is logged, which is how a new tag is found.
- Content that runs out repeats or stops per type (`repeat_types`). Content that ended starts
  at the top next time, a finished audiobook too.
- A voice message always plays from the start: no resume, nothing saved, not even its end.
- Last action wins: once MA's queue no longer plays the tag's content (other music started
  in the MA app), the tag is detached. Its last position seen in the queue is saved, lifting
  it does nothing, placing it again resumes. Pause, skip or volume from the app are not a
  takeover: the queue still plays the tag's content.

Events, queue updates and debounce expiry run one at a time under a lock, so an expiry never
interleaves with a tag being placed.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import replace
from typing import Protocol

from .music import QueueChanged
from .power import PowerChanged
from .reader import Event, ReaderStatus, TagOff, TagOn
from .state import Position, TagPosition
from .tags import Tag, normalize_uid

log = logging.getLogger(__name__)

MUSIC_TYPES = frozenset({"playlist", "album", "track"})
ENDING_TYPES = MUSIC_TYPES | {"audiobook", "voice"}  # radio is live, it never ends


class Tags(Protocol):
    def get(self, uid: str) -> Tag | None: ...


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
    def playing_anything(self) -> bool: ...


class Positions(Protocol):
    def get(self, uid: str) -> TagPosition | None: ...
    def put(self, uid: str, position: TagPosition) -> None: ...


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
        tags: Tags,
        music: Music,
        positions: Positions,
        *,
        debounce: float = 2.0,
        resume_window: float = 30 * 60.0,
        repeat_types: Collection[str] = frozenset({"playlist"}),
        clock: Callable[[], float] = time.time,
        schedule: Schedule = call_later,
        is_on: Callable[[], bool] = lambda: True,
    ) -> None:
        self._tags = tags
        self._music = music
        self._positions = positions
        self._debounce = debounce
        self._resume_window = resume_window
        self._repeat_types = frozenset(repeat_types)
        self._clock = clock
        self._schedule = schedule
        self._is_on = is_on
        self._switched_on = is_on()
        self._placed_while_off: str | None = None
        self._lock = asyncio.Lock()
        self._pending: Timer | None = None
        self._generation = 0
        # The tag whose content plays: on the reader, or lifted and within the debounce.
        self.current: Tag | None = None
        self.last_unknown_uid: str | None = None
        # Queue updates about the current tag, see `_queue_changed`.
        self._seen = False
        self._last_position: Position | None = None
        self._ended = False

    @property
    def removal_pending(self) -> bool:
        return self._pending is not None

    @property
    def _active(self) -> bool:
        return self._switched_on and self._is_on()

    async def handle(self, event: Event | QueueChanged | PowerChanged) -> None:
        async with self._lock:
            try:
                match event:
                    case TagOn(uid):
                        if self._active:
                            await self._tag_on(uid)
                        else:
                            self._placed_while_off = uid
                    case TagOff(uid):
                        self._forget_placed(uid)
                        if self._active:
                            self._tag_off(uid)
                        elif self.current is not None and self.current.uid == normalize_uid(uid):
                            self._let_go()
                    case PowerChanged(True):
                        await self._switch_on()
                    case PowerChanged(False):
                        self._switched_on = False
                        if self._pending is not None:
                            self._let_go()
                    case ReaderStatus(present):
                        log.info("reader %s", "ready" if present else "gone")
                        if not present and not self._active:
                            self._placed_while_off = None
                            self._let_go()
                    case QueueChanged():
                        self._queue_changed(event)
            except Exception as err:  # noqa: BLE001 - one failed command must not stop the box
                log.error("%s failed: %s", event, err)

    async def _switch_on(self) -> None:
        self._switched_on = True
        if not self._is_on():
            return
        placed, self._placed_while_off = self._placed_while_off, None
        if placed is None:
            return
        if self._other_music_plays(placed):
            log.info("tag %s was placed while off: other music plays, not starting it", placed)
            return
        await self._tag_on(placed)

    def _other_music_plays(self, uid: str) -> bool:
        tag = self._tags.get(uid)
        return self._music.playing_anything() and (tag is None or not self._music.playing(tag.uri))

    def _forget_placed(self, uid: str) -> None:
        placed = self._placed_while_off
        if placed is not None and normalize_uid(placed) == normalize_uid(uid):
            self._placed_while_off = None

    def _let_go(self) -> None:
        self._cancel_pending()
        tag, self.current = self.current, None
        if tag is not None:
            log.info("tag %s let go: %s plays on", tag.uid, tag.name)
            self._save(tag)

    async def _tag_on(self, uid: str) -> None:
        current = self.current
        if current is not None and current.uid == normalize_uid(uid):
            if self._pending is not None:
                log.info("tag %s back within the debounce: playback continues", uid)
                self._cancel_pending()
            return

        tag = self._tags.get(uid)
        if tag is None:
            self.last_unknown_uid = uid
            log.warning("unknown tag %s", uid)
            return
        self.last_unknown_uid = None
        if current is not None:
            log.info("swap: %s -> %s", current.name, tag.name)
            self._cancel_pending()
            self._save(current)
        if current is None and self._music.playing(tag.uri):
            self.current = tag
            log.info("tag %s on: %s already playing, adopting", tag.uid, tag.name)
            self._follow(seen=True, position=self._music.position(tag.uri))
            return
        self.current = tag
        await self._start(tag)

    def _tag_off(self, uid: str) -> None:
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
        if not self._active:
            self._let_go()
            return
        tag, self.current = self.current, None
        if tag is None:
            return
        log.info("tag %s gone: stopping %s", tag.uid, tag.name)
        try:
            self._save(tag)
            await self._music.stop()
        except Exception as err:  # noqa: BLE001
            log.error("stopping %s failed: %s", tag.name, err)

    def _cancel_pending(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None
        self._generation += 1

    def _save(self, tag: Tag) -> None:
        """Remember where `tag` is, read before the queue is stopped or replaced."""
        if tag.type not in MUSIC_TYPES:
            return
        if self._ended:
            # MA still reports the finished queue (e.g. the album's last track): keep the
            # "ended" mark, so the tag starts from the top next time.
            log.info("%s ended, keeping it marked as ended", tag.name)
            return
        try:
            position = self._music.position(tag.uri)
        except Exception as err:  # noqa: BLE001 - a lost position must not block the stop/swap
            log.warning("could not read the position of %s: %s", tag.name, err)
            return
        if position is None:
            log.info("queue no longer plays %s, keeping its saved position", tag.name)
            return
        self._positions.put(
            tag.uid,
            TagPosition(tag.uri, position.index, position.elapsed, played_at=self._clock()),
        )

    async def _start(self, tag: Tag) -> None:
        saved = self._positions.get(tag.uid)
        ended = saved is not None and saved.uri == tag.uri and saved.ended
        start = self._resume_point(tag)
        if ended:
            log.info("tag %s on: %s ended last time, from the top", tag.uid, tag.name)
        elif start is None:
            log.info("tag %s on: playing %s (%s)", tag.uid, tag.name, tag.uri)
        else:
            log.info(
                "tag %s on: resuming %s at item %d, %.0f s",
                tag.uid,
                tag.name,
                start.index,
                start.elapsed,
            )
        self._follow(seen=False, position=None)
        repeat = tag.type in self._repeat_types if tag.type in ENDING_TYPES else None
        # Music from the top is just no resume point; an audiobook's position is the provider's.
        from_start = ended and tag.type not in MUSIC_TYPES
        await self._music.play(tag.uri, start, repeat=repeat, from_start=from_start)
        if from_start and saved is not None:
            # Started over once; from now on the provider's own resume position is right again.
            self._positions.put(tag.uid, replace(saved, ended=False))

    def _follow(self, *, seen: bool, position: Position | None) -> None:
        self._seen, self._last_position, self._ended = seen, position, False

    def _queue_changed(self, queue: QueueChanged) -> None:
        """Follow the current tag's content in MA's queue: track it, see it end or go.

        Detach guard: after the box's own commands the queue passes through old, empty and
        loading states. So a takeover counts only once the queue has been seen *playing* the
        tag's content since the box started it (`_seen`). Updates that were already on their
        way still show the content before the command (not playing, or other content), so they
        neither confirm nor detach. If the queue never matches the tag's URI, the tag is
        simply never detached: lifting it stops, as before.
        """
        tag = self.current
        if tag is None:
            return
        if not queue.plays(tag.uri):
            if self._seen:
                self._detach(tag)
            return
        if not self._seen:
            if not queue.playing:
                return
            self._seen = True
        if queue.position is not None:
            self._last_position = queue.position
        if queue.ended and not self._ended and tag.type in ENDING_TYPES:
            log.info("%s ended", tag.name)
            if tag.type != "voice":  # starts from the top anyway
                self._positions.put(
                    tag.uid, TagPosition(tag.uri, 0, 0.0, played_at=self._clock(), ended=True)
                )
        self._ended = queue.ended

    def _detach(self, tag: Tag) -> None:
        """MA plays something else now: forget the tag, keep where it was."""
        log.info("MA queue took over from tag %s: %s detached", tag.uid, tag.name)
        self._cancel_pending()
        self.current = None
        position = self._last_position
        if tag.type in MUSIC_TYPES and position is not None:
            self._positions.put(
                tag.uid,
                TagPosition(
                    tag.uri,
                    position.index,
                    position.elapsed,
                    played_at=self._clock(),
                    ended=self._ended,
                ),
            )

    def _resume_point(self, tag: Tag) -> Position | None:
        if tag.type not in MUSIC_TYPES:
            return None
        saved = self._positions.get(tag.uid)
        if saved is None or saved.uri != tag.uri or saved.ended:
            return None
        if not 0 <= self._clock() - saved.played_at < self._resume_window:
            return None
        return saved.position
