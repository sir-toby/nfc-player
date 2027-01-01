"""The Music Assistant connection: one WebSocket, reconnected with backoff.

A `MusicAssistantClient` cannot be reused after it disconnects, so every attempt builds a new one,
and with it a new subscription to the target queue's updates.
"""

import asyncio
import bisect
import contextlib
import logging
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from aiohttp import ClientSession
from music_assistant_client import MusicAssistantClient
from music_assistant_models.enums import (
    EventType,
    MediaType,
    PlaybackState,
    QueueOption,
    RepeatMode,
)
from music_assistant_models.errors import AuthenticationFailed

from .state import Position

if TYPE_CHECKING:
    from music_assistant_models.media_items import MediaItemChapter
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

log = logging.getLogger(__name__)

READY_TIMEOUT = 30.0
BACKOFF_MAX = 30.0
# `autoplay` replaced `dont_stop_the_music` in schema 101; `play_media(start_position)` is 102.
AUTOPLAY_SCHEMA = 101
START_POSITION_SCHEMA = 102
# Previous after this many seconds of a chapter goes back to its start, not to the one before.
RESTART_AFTER_SECONDS = 5.0
# Next/previous in an audiobook without chapter metadata: a jump of this many seconds.
NO_CHAPTER_JUMP_SECONDS = 300.0


class NotConnectedError(Exception):
    pass


@dataclass(frozen=True)
class QueueChanged:
    """The target queue after an update from MA, taken when the update arrived.

    A snapshot, not a live view: by the time the controller handles it, the queue may have
    moved on (to content started in the MA app, say), and what it played before is gone.
    """

    uris: frozenset[str | None]  # what the queue is filled from, see `_uris`
    playing: bool
    ended: bool  # ran to its end with repeat off
    position: Position | None  # Position(0, 0) once ended, as `MusicAssistant.position`

    def plays(self, uri: str) -> bool:
        return uri in self.uris


ClientFactory = Callable[[str, ClientSession | None, str], MusicAssistantClient]


class MusicAssistant:
    def __init__(
        self,
        url: str,
        token: str,
        player_id: str,
        client_factory: ClientFactory = MusicAssistantClient,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        on_queue_change: Callable[[QueueChanged], None] | None = None,
    ) -> None:
        self._url = url
        self._token = token
        self.player_id = player_id
        self._client_factory = client_factory
        self._clock = clock
        self._wall_clock = wall_clock
        self._on_queue_change = on_queue_change
        self._client: MusicAssistantClient | None = None
        self._down_since: float | None = clock()
        self._connected = asyncio.Event()

    @property
    def connected(self) -> bool:
        return self._client is not None

    async def wait_connected(self) -> None:
        """Return once connected; at once if already connected."""
        await self._connected.wait()

    def down_for(self) -> float:
        """Seconds since the connection was lost (or since start); 0 while connected."""
        return 0.0 if self._down_since is None else self._clock() - self._down_since

    async def play(
        self,
        uri: str,
        start: Position | None = None,
        *,
        repeat: bool | None = None,
        from_start: bool = False,
    ) -> None:
        """Replace the queue with `uri`; with `start`, continue at that item and second.

        Resume is `play_media(replace)` + `play_index(index, seek_position)`: two commands that
        work on every server schema. `play_media`'s own `start_position` needs schema 102 and is
        meant for audiobooks and episodes, and `start_item` wants a track id, not an index, so
        neither lands on index + position alone. `play_media` returns once the queue is filled,
        so the index exists when `play_index` follows; the first item may sound for a moment.

        `repeat` sets the queue's repeat mode (all / off) first, None leaves it. Autoplay is
        always switched off: a tag plays its content and nothing MA picks after it.
        `from_start` overrides a resume position kept by the provider (a finished
        Audiobookshelf book would resume at its end): `start_position=0` where the server has
        it, else a jump to the first item at second 0.
        """
        client = self._require_client()
        await self._prepare(client, repeat)
        if from_start and _schema(client) >= START_POSITION_SCHEMA:
            await client.player_queues.play_media(
                queue_id=self.player_id,
                media=uri,
                option=QueueOption.REPLACE,
                shuffle=False,
                start_position=0.0,
            )
            return
        await client.player_queues.play_media(
            queue_id=self.player_id, media=uri, option=QueueOption.REPLACE, shuffle=False
        )
        if from_start:
            await client.player_queues.play_index(self.player_id, 0, seek_position=0)
        elif start is not None and (start.index, int(start.elapsed)) != (0, 0):
            await client.player_queues.play_index(
                self.player_id, start.index, seek_position=int(start.elapsed)
            )

    async def _prepare(self, client: MusicAssistantClient, repeat: bool | None) -> None:
        """Queue settings before the content goes in; only what differs from the cached queue."""
        queues = client.player_queues
        queue = queues.get(self.player_id)
        if repeat is not None:
            mode = RepeatMode.ALL if repeat else RepeatMode.OFF
            if queue is None or queue.repeat_mode != mode:
                await queues.repeat(self.player_id, mode)
        if queue is None or queue.autoplay_enabled:
            if _schema(client) >= AUTOPLAY_SCHEMA:
                await queues.autoplay(self.player_id, False)
            else:
                await queues.dont_stop_the_music(self.player_id, False)

    async def stop(self) -> None:
        client = self._require_client()
        await client.player_queues.stop(self.player_id)

    async def volume_step(self, up: bool) -> None:
        """One volume step on the player (`players/cmd/volume_up|down`), playing or not."""
        players = self._require_client().players
        await (players.volume_up if up else players.volume_down)(self.player_id)

    async def skip(self, forward: bool) -> None:
        """Next or previous track or audiobook chapter; only while one of those plays.

        A track: a jump to the queue index from `skip_index`, not MA's own next/previous (those
        only wrap with repeat on). An audiobook is one queue item, so its chapters are a seek
        within it, to the second from `chapter_seek` (±5 min if MA reports no chapters).
        Radio is live and podcast episodes are queue items of their own (not chapters): for
        those, and with nothing playing (paused, ended, empty), the press is ignored. Whether a
        tag or the MA app started it does not matter: the queue's current item decides.
        """
        client = self._require_client()
        queue = client.player_queues.get(self.player_id)
        direction = "next" if forward else "previous"
        if queue is None or queue.state != PlaybackState.PLAYING or not queue.items:
            log.info("%s: nothing playing, ignored", direction)
            return
        item = queue.current_item
        kind = MediaType.UNKNOWN if item is None else item.media_type
        if item is None or kind not in (MediaType.TRACK, MediaType.AUDIOBOOK):
            log.info("%s: %s plays, not a track or audiobook, ignored", direction, kind.value)
            return
        position = self._position(queue)
        if position is None:
            log.info("%s: no current item, ignored", direction)
            return
        if kind == MediaType.AUDIOBOOK:
            await self._skip_chapter(client, item, position.elapsed, forward)
            return
        index = skip_index(position.index, queue.items, forward)
        log.info("%s: item %d -> %d", direction, position.index, index)
        await client.player_queues.play_index(self.player_id, index, seek_position=0)

    async def _skip_chapter(
        self, client: MusicAssistantClient, item: "QueueItem", elapsed: float, forward: bool
    ) -> None:
        direction = "next" if forward else "previous"
        chapters = _chapters(item)
        target = chapter_seek(elapsed, chapters, item.duration, forward)
        if target is None:
            log.info("%s: no chapters, ±5 min would pass the end, ignored", direction)
            return
        if not chapters:
            log.info("%s: no chapters, ±5 min: %d s -> %d s", direction, elapsed, target)
        else:
            log.info(
                "%s: chapter %d -> %d (%d s)",
                direction,
                _chapter_at(elapsed, chapters) + 1,
                _chapter_at(target, chapters) + 1,
                target,
            )
        # Whole seconds, rounded up: a fractional chapter start rounded down would land in the
        # chapter before, and the next "next" would go to the same chapter again.
        await client.player_queues.seek(self.player_id, math.ceil(target))

    def playing(self, uri: str) -> bool:
        """Whether the queue is playing `uri` right now, e.g. still from before a restart."""
        queue = self._require_client().player_queues.get(self.player_id)
        return queue is not None and queue.state == PlaybackState.PLAYING and _plays(queue, uri)

    def playing_anything(self) -> bool:
        queue = self._require_client().player_queues.get(self.player_id)
        return queue is not None and queue.state == PlaybackState.PLAYING

    def position(self, uri: str) -> Position | None:
        """Where the queue is in `uri`, from the client's cached queue state.

        None if the queue plays something else (changed in the MA app, say): then there is
        nothing to save for this tag, and its last good position must stay. A queue that
        ran to its end resumes from the start.
        """
        queue = self._require_client().player_queues.get(self.player_id)
        if queue is None or not _plays(queue, uri):
            return None
        return self._position(queue)

    def _position(self, queue: "PlayerQueue") -> Position | None:
        if queue.current_index is None:
            return None
        if queue.ended:
            return Position(0, 0.0)
        elapsed = queue.elapsed_time
        if queue.state == PlaybackState.PLAYING:
            # The cache is only updated every few seconds while playing.
            stale = max(0.0, self._wall_clock() - queue.elapsed_time_last_updated)
            elapsed += stale * queue.playback_speed
        item = queue.current_item
        if item is not None and item.duration:
            elapsed = min(elapsed, item.duration)
        return Position(queue.current_index, max(0.0, elapsed))

    # Read-only views for the link page (detect.py)

    def cached_queue(self) -> "PlayerQueue | None":
        """The target `PlayerQueue` from the client's cache (items only as a count), or None."""
        return self._require_client().player_queues.get(self.player_id)

    async def fetch_queue_items(self, limit: int) -> "list[QueueItem]":
        """The target queue's first `limit` `QueueItem`s, fetched from MA (not cached)."""
        client = self._require_client()
        return await client.player_queues.get_queue_items(self.player_id, limit=limit)

    def _queue_changed(self, client: MusicAssistantClient) -> None:
        """Hand the target queue's current state to `on_queue_change`.

        Called for the client's queue events. The client updates its queue cache in a listener
        it subscribed when it was built, and listeners are called in order, so the cache read
        here already holds the update.
        """
        if self._on_queue_change is None or client is not self._client:
            return
        queue = client.player_queues.get(self.player_id)
        if queue is None:
            return
        self._on_queue_change(
            QueueChanged(
                uris=frozenset(_uris(queue)),
                playing=queue.state == PlaybackState.PLAYING,
                ended=queue.ended,
                position=self._position(queue),
            )
        )

    def _require_client(self) -> MusicAssistantClient:
        if self._client is None:
            raise NotConnectedError("not connected to Music Assistant")
        return self._client

    async def run(self, session: ClientSession | None = None) -> None:
        """Stay connected until cancelled."""
        backoff = 1.0
        while True:
            if await self._connect_once(session):
                backoff = 1.0
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    async def _connect_once(self, session: ClientSession | None) -> bool:
        """One connection attempt, held until it drops. Returns True if it got connected."""
        client = self._client_factory(self._url, session, self._token)
        ready = asyncio.Event()
        listen = asyncio.create_task(client.start_listening(ready))
        ready_wait = asyncio.create_task(ready.wait())
        got_connected = False
        try:
            done, _ = await asyncio.wait(
                {listen, ready_wait}, timeout=READY_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
            )
            if ready_wait not in done:
                if listen in done:
                    listen.result()  # raises the connection error
                raise TimeoutError(f"no answer from {self._url} within {READY_TIMEOUT:.0f} s")

            got_connected = True
            self._client, self._down_since = client, None
            self._connected.set()
            log.info("connected to Music Assistant at %s", self._url)
            # Time updates too: they keep the position seen last before a takeover current.
            client.subscribe(
                lambda _event: self._queue_changed(client),
                (EventType.QUEUE_UPDATED, EventType.QUEUE_TIME_UPDATED),
                self.player_id,
            )
            self._queue_changed(client)  # the queue may have changed while disconnected
            if client.players.get(self.player_id) is None:
                log.error("MA_PLAYER_ID %s is not a player in Music Assistant", self.player_id)
            await listen
            log.warning("Music Assistant connection closed")
        except AuthenticationFailed as err:
            log.error("Music Assistant refused the token (expired or revoked?): %s", err)
        except Exception as err:  # noqa: BLE001 - any failure means: wait and try again
            log.warning("Music Assistant unreachable: %s", err)
        finally:
            ready_wait.cancel()
            listen.cancel()
            if self._client is client or self._down_since is None:
                self._client, self._down_since = None, self._clock()
                self._connected.clear()
            with contextlib.suppress(Exception):
                await client.disconnect()
        return got_connected


def skip_index(index: int, items: int, forward: bool) -> int:
    """The queue index next/previous jumps to, from item `index` of `items` items.

    Next on the last item wraps to the first. Previous always goes one back, however long the
    item has played, except on the first item, which restarts (no wrap backwards: a press at the
    start of a playlist must not jump to its end).
    """
    if forward:
        return (index + 1) % items
    return max(0, index - 1)


def chapter_seek(
    elapsed: float, chapters: "Sequence[MediaItemChapter]", duration: float | None, forward: bool
) -> float | None:
    """The second in an audiobook next/previous seeks to, from `elapsed` seconds into it.

    With `chapters` (`MediaItemChapter`s, any order), next goes to the start of the next
    chapter and wraps from the last one to the first; previous after
    `RESTART_AFTER_SECONDS` of a chapter goes to its start, earlier to the start of the chapter
    before, except in the first chapter, which restarts too.

    Without chapters, a jump of `NO_CHAPTER_JUMP_SECONDS` back (not before 0) or forward. None
    when forward would reach the end of a book of known `duration`: the press is ignored rather
    than ending the book (a seek to its end would finish it and stop).
    """
    if not chapters:
        if not forward:
            return max(0.0, elapsed - NO_CHAPTER_JUMP_SECONDS)
        target = elapsed + NO_CHAPTER_JUMP_SECONDS
        return None if duration and target >= duration else target
    starts = sorted(chapter.start for chapter in chapters)
    current = _chapter_at(elapsed, chapters)
    if forward:
        return starts[(current + 1) % len(starts)]
    if elapsed - starts[current] > RESTART_AFTER_SECONDS or current == 0:
        return starts[current]
    return starts[current - 1]


def _chapter_at(elapsed: float, chapters: "Sequence[MediaItemChapter]") -> int:
    """Index (0-based, by start) of the chapter `elapsed` is in; before the first: 0."""
    starts = sorted(chapter.start for chapter in chapters)
    return max(0, bisect.bisect_right(starts, elapsed) - 1)


def _chapters(item: "QueueItem") -> "list[MediaItemChapter]":
    """The current queue item's chapters from its media item's metadata; [] if it has none.

    The media item may be an `ItemMapping`, which carries no metadata.
    """
    metadata = getattr(item.media_item, "metadata", None)
    return list(getattr(metadata, "chapters", None) or [])


def _schema(client: MusicAssistantClient) -> int:
    info = client.server_info
    return 0 if info is None else info.schema_version


def _uris(queue: "PlayerQueue") -> set[str | None]:
    """What the queue is filled from: its sources, the current item and its album/playlist."""
    uris = {source.uri for source in queue.sources}
    if (item := queue.current_item) is not None:
        if item.media_item is not None:
            uris.add(item.media_item.uri)
        if item.origin is not None and item.origin.container is not None:
            uris.add(item.origin.container.uri)
    return uris


def _plays(queue: "PlayerQueue", uri: str) -> bool:
    """Whether the queue is (still) filled from `uri`."""
    return uri in _uris(queue)
