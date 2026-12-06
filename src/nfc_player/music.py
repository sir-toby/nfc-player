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
from music_assistant_models.enums import QueueOption
from music_assistant_models.errors import AuthenticationFailed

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
    ) -> None:
        self._url = url
        self._token = token
        self.player_id = player_id
        self._client_factory = client_factory
        self._clock = clock
        self._client: Any = None
        self._down_since: float | None = clock()

    @property
    def connected(self) -> bool:
        return self._client is not None

    def down_for(self) -> float:
        """Seconds since the connection was lost (or since start); 0 while connected."""
        return 0.0 if self._down_since is None else self._clock() - self._down_since

    async def play(self, uri: str) -> None:
        client = self._require_client()
        await client.player_queues.play_media(
            queue_id=self.player_id, media=uri, option=QueueOption.REPLACE
        )

    async def stop(self) -> None:
        client = self._require_client()
        await client.player_queues.stop(self.player_id)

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
            with contextlib.suppress(Exception):
                await client.disconnect()
        return got_connected
