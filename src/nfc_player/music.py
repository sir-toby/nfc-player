"""The Music Assistant connection: one WebSocket, reconnected with backoff.

A `MusicAssistantClient` cannot be reused after it disconnects, so every attempt builds a new one.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from typing import Any

from aiohttp import ClientSession
from music_assistant_client import MusicAssistantClient
from music_assistant_models.enums import PlaybackState, QueueOption
from music_assistant_models.errors import AuthenticationFailed

from .state import Position

log = logging.getLogger(__name__)

READY_TIMEOUT = 30.0
BACKOFF_MAX = 30.0


class NotConnectedError(Exception):
    pass


ClientFactory = Callable[[str, ClientSession | None, str], Any]


class MusicAssistant:
    def __init__(
        self,
        url: str,
        token: str,
        player_id: str,
        client_factory: ClientFactory = MusicAssistantClient,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._url = url
        self._token = token
        self.player_id = player_id
        self._client_factory = client_factory
        self._clock = clock
        self._wall_clock = wall_clock
        self._client: Any = None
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

    async def play(self, uri: str, start: Position | None = None) -> None:
        """Replace the queue with `uri`; with `start`, continue at that item and second.

        Resume is `play_media(replace)` + `play_index(index, seek_position)`: two commands that
        work on every server schema. `play_media`'s own `start_position` needs schema 102 and is
        meant for audiobooks and episodes, and `start_item` wants a track id, not an index, so
        neither lands on index + position alone. `play_media` returns once the queue is filled,
        so the index exists when `play_index` follows; the first item may sound for a moment.
        """
        client = self._require_client()
        await client.player_queues.play_media(
            queue_id=self.player_id, media=uri, option=QueueOption.REPLACE
        )
        if start is not None and (start.index, int(start.elapsed)) != (0, 0):
            await client.player_queues.play_index(
                self.player_id, start.index, seek_position=int(start.elapsed)
            )

    async def stop(self) -> None:
        client = self._require_client()
        await client.player_queues.stop(self.player_id)

    def playing(self, uri: str) -> bool:
        """Whether the queue is playing `uri` right now, e.g. still from before a restart."""
        queue = self._require_client().player_queues.get(self.player_id)
        return queue is not None and queue.state == PlaybackState.PLAYING and _plays(queue, uri)

    def position(self, uri: str) -> Position | None:
        """Where the queue is in `uri`, from the client's cached queue state.

        None if the queue plays something else (changed in the MA app, say): then there is
        nothing to save for this card, and its last good position must stay. A queue that
        ran to its end resumes from the start.
        """
        queue = self._require_client().player_queues.get(self.player_id)
        if queue is None or queue.current_index is None or not _plays(queue, uri):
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

    def cached_queue(self) -> Any:
        """The target `PlayerQueue` from the client's cache (items only as a count), or None."""
        return self._require_client().player_queues.get(self.player_id)

    async def fetch_queue_items(self, limit: int) -> list[Any]:
        """The target queue's first `limit` `QueueItem`s, fetched from MA (not cached)."""
        client = self._require_client()
        return await client.player_queues.get_queue_items(self.player_id, limit=limit)

    def _require_client(self) -> Any:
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


def _plays(queue: Any, uri: str) -> bool:
    """Whether the queue is (still) filled from `uri`: a source, or the item's album/playlist."""
    uris = {source.uri for source in queue.sources}
    if (item := queue.current_item) is not None:
        if item.media_item is not None:
            uris.add(item.media_item.uri)
        if item.origin is not None and item.origin.container is not None:
            uris.add(item.origin.container.uri)
    return uri in uris
