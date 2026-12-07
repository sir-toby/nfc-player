import asyncio
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer
from music_assistant_models.enums import EventType, MediaType, PlaybackState, RepeatMode
from music_assistant_models.errors import AuthenticationFailed
from music_assistant_models.media_items import ItemMapping, Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem, QueueItemOrigin

from nfc_player.health import create_app
from nfc_player.music import MusicAssistant, NotConnectedError, QueueChanged
from nfc_player.state import Position


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeClient:
    """Stands in for MusicAssistantClient: connects, then stays up until `close()`."""

    def __init__(
        self,
        error: Exception | None = None,
        players: tuple[str, ...] = ("pi4",),
        schema: int = 130,
    ):
        self.error = error
        self.server_info = SimpleNamespace(schema_version=schema)
        self.listeners: list[tuple] = []
        self.closed = asyncio.Event()
        self.disconnected = False
        self.calls: list[tuple] = []
        self.players = SimpleNamespace(get=lambda pid: object() if pid in players else None)
        self.queues: dict[str, PlayerQueue] = {}
        self.player_queues = SimpleNamespace(
            play_media=self._play_media,
            play_index=self._play_index,
            stop=self._stop,
            repeat=self._record("repeat"),
            autoplay=self._record("autoplay"),
            dont_stop_the_music=self._record("dont_stop_the_music"),
            get=self.queues.get,
        )

    def subscribe(self, callback, event_filter=None, id_filter=None):
        self.listeners.append((callback, event_filter, id_filter))
        return lambda: self.listeners.remove((callback, event_filter, id_filter))

    def emit(self, event_type: EventType, queue_id: str = "pi4") -> None:
        """Deliver an event the way the client does, to every matching listener."""
        for callback, event_filter, id_filter in list(self.listeners):
            if event_filter is not None and event_type not in event_filter:
                continue
            if id_filter is not None and queue_id not in id_filter:
                continue
            callback(SimpleNamespace(event=event_type, object_id=queue_id))

    def _record(self, name):
        async def command(queue_id, value):
            self.calls.append((name, queue_id, getattr(value, "value", value)))

        return command

    async def start_listening(self, ready: asyncio.Event) -> None:
        if self.error:
            raise self.error
        ready.set()
        await self.closed.wait()

    async def disconnect(self) -> None:
        self.disconnected = True

    async def _play_media(self, queue_id, media, option, start_position=None):
        call = ("play_media", queue_id, media, option.value)
        self.calls.append(call if start_position is None else (*call, start_position))

    async def _play_index(self, queue_id, index, seek_position=0):
        self.calls.append(("play_index", queue_id, index, seek_position))

    async def _stop(self, queue_id):
        self.calls.append(("stop", queue_id))


async def until_connected(ma: MusicAssistant) -> None:
    async with asyncio.timeout(1):
        while not ma.connected:  # noqa: ASYNC110 - polling a property is fine in a test
            await asyncio.sleep(0)


async def test_connected_client_plays_and_stops_on_the_player_queue():
    client = FakeClient()
    ma = MusicAssistant("ws://ma/ws", "token", "pi4", client_factory=lambda *a: client)
    task = asyncio.create_task(ma._connect_once(None))
    await until_connected(ma)
    assert ma.connected and ma.down_for() == 0.0

    await ma.play("library://playlist/12")
    await ma.stop()
    assert client.calls == [
        ("autoplay", "pi4", False),  # no cached queue: switched off to be sure
        ("play_media", "pi4", "library://playlist/12", "replace"),
        ("stop", "pi4"),
    ]

    client.closed.set()
    assert await task is True
    assert not ma.connected and client.disconnected


async def test_wait_connected_blocks_while_down_and_resolves_on_connect():
    client = FakeClient()
    ma = MusicAssistant("ws://ma/ws", "token", "pi4", client_factory=lambda *a: client)
    waiter = asyncio.create_task(ma.wait_connected())
    await asyncio.sleep(0)
    assert not waiter.done()

    task = asyncio.create_task(ma._connect_once(None))
    async with asyncio.timeout(1):
        await waiter
    await ma.wait_connected()  # returns at once while connected

    client.closed.set()
    await task
    waiter = asyncio.create_task(ma.wait_connected())
    await asyncio.sleep(0)
    assert not waiter.done()  # blocks again after the connection is lost
    waiter.cancel()


async def test_commands_without_connection_raise():
    ma = MusicAssistant("ws://ma/ws", "token", "pi4", client_factory=lambda *a: FakeClient())
    with pytest.raises(NotConnectedError):
        await ma.play("library://playlist/12")
    with pytest.raises(NotConnectedError):
        ma.position("library://playlist/12")
    with pytest.raises(NotConnectedError):
        ma.playing("library://playlist/12")


# Resume: the queue state the client caches, and the commands that land on a position

PLAYLIST = ItemMapping(item_id="12", provider="library", name="K", media_type=MediaType.PLAYLIST)
WALL = 1_800_000_000.0


def queue(**fields) -> PlayerQueue:
    defaults = {
        "queue_id": "pi4",
        "active": True,
        "display_name": "Box",
        "available": True,
        "items": 12,
        "current_index": 3,
        "elapsed_time": 60.0,
        "elapsed_time_last_updated": WALL,
        "state": PlaybackState.PAUSED,
        "sources": [PLAYLIST],
        "current_item": QueueItem(queue_id="pi4", queue_item_id="q3", name="Lied", duration=200),
    }
    return PlayerQueue(**(defaults | fields))


def connected_ma(client: FakeClient, wall: float = WALL) -> MusicAssistant:
    ma = MusicAssistant("ws://ma/ws", "t", "pi4", client_factory=lambda *a: client)
    ma._client, ma._down_since, ma._wall_clock = client, None, lambda: wall
    return ma


async def test_resume_replaces_the_queue_then_jumps_to_index_and_second():
    client = FakeClient()
    client.queues["pi4"] = queue()
    ma = connected_ma(client)
    await ma.play("library://playlist/12", Position(3, 61.7))
    assert client.calls == [
        ("play_media", "pi4", "library://playlist/12", "replace"),
        ("play_index", "pi4", 3, 61),
    ]


@pytest.mark.parametrize("start", [None, Position(0, 0.4)])
async def test_play_from_the_start_is_one_command(start):
    client = FakeClient()
    client.queues["pi4"] = queue()
    await connected_ma(client).play("library://album/3", start)
    assert client.calls == [("play_media", "pi4", "library://album/3", "replace")]


def test_position_of_a_paused_queue_is_the_cached_one():
    client = FakeClient()
    client.queues["pi4"] = queue()
    assert connected_ma(client, WALL + 500).position("library://playlist/12") == Position(3, 60.0)


def test_position_while_playing_adds_the_time_since_the_last_update():
    client = FakeClient()
    client.queues["pi4"] = queue(state=PlaybackState.PLAYING)
    assert connected_ma(client, WALL + 4.5).position("library://playlist/12") == Position(3, 64.5)


def test_position_never_runs_past_the_item():
    client = FakeClient()
    client.queues["pi4"] = queue(state=PlaybackState.PLAYING)
    assert connected_ma(client, WALL + 900).position("library://playlist/12") == Position(3, 200)


def test_finished_queue_resumes_from_the_start():
    client = FakeClient()
    client.queues["pi4"] = queue(ended=True, state=PlaybackState.IDLE, current_index=11)
    assert connected_ma(client).position("library://playlist/12") == Position(0, 0.0)


def test_track_card_matches_the_current_item():
    track = Track(item_id="5", provider="library", name="T", provider_mappings=set())
    item = QueueItem(queue_id="pi4", queue_item_id="q0", name="T", duration=180, media_item=track)
    client = FakeClient()
    client.queues["pi4"] = queue(sources=[], current_index=0, current_item=item)
    assert connected_ma(client).position("library://track/5") == Position(0, 60.0)


def test_album_track_from_a_playlist_queue_matches_by_origin():
    origin = QueueItemOrigin(container=PLAYLIST)
    item = QueueItem(queue_id="pi4", queue_item_id="q3", name="L", duration=200, origin=origin)
    client = FakeClient()
    client.queues["pi4"] = queue(sources=[], current_item=item)
    assert connected_ma(client).position("library://playlist/12") == Position(3, 60.0)


@pytest.mark.parametrize(
    "state",
    [
        None,  # no queue for the player
        queue(sources=[]),  # someone started other content in the MA app
        queue(current_index=None),  # empty queue
    ],
)
def test_no_position_when_the_queue_does_not_play_the_card(state):
    client = FakeClient()
    if state is not None:
        client.queues["pi4"] = state
    assert connected_ma(client).position("library://playlist/12") is None


# Queue settings for card playback (#9)


@pytest.mark.parametrize(
    ("repeat", "cached", "expected"),
    [
        (True, RepeatMode.OFF, [("repeat", "pi4", "all")]),
        (False, RepeatMode.ALL, [("repeat", "pi4", "off")]),
        (True, RepeatMode.ALL, []),  # already set: no command
        (None, RepeatMode.ONE, []),  # radio: left as it is
    ],
)
async def test_repeat_mode_is_set_before_the_content(repeat, cached, expected):
    client = FakeClient()
    client.queues["pi4"] = queue(repeat_mode=cached)
    await connected_ma(client).play("library://album/3", repeat=repeat)
    assert client.calls == [*expected, ("play_media", "pi4", "library://album/3", "replace")]


@pytest.mark.parametrize(("schema", "command"), [(130, "autoplay"), (100, "dont_stop_the_music")])
async def test_autoplay_is_switched_off_for_card_playback(schema, command):
    client = FakeClient(schema=schema)
    client.queues["pi4"] = queue(autoplay_enabled=True)
    await connected_ma(client).play("library://track/5")
    assert client.calls[0] == (command, "pi4", False)


async def test_from_start_overrides_the_providers_resume_position():
    client = FakeClient(schema=130)
    client.queues["pi4"] = queue()
    await connected_ma(client).play("abs://audiobook/7", from_start=True)
    assert client.calls == [("play_media", "pi4", "abs://audiobook/7", "replace", 0.0)]


async def test_from_start_on_an_older_server_jumps_to_the_first_item():
    client = FakeClient(schema=101)
    client.queues["pi4"] = queue()
    await connected_ma(client).play("abs://audiobook/7", from_start=True)
    assert client.calls == [
        ("play_media", "pi4", "abs://audiobook/7", "replace"),
        ("play_index", "pi4", 0, 0),
    ]


# Queue updates for the controller (#10)


async def test_queue_updates_reach_the_callback_from_each_connection():
    updates: list[QueueChanged] = []
    clients = [FakeClient(), FakeClient()]
    factory = iter(clients)
    ma = MusicAssistant(
        "ws://ma/ws",
        "t",
        "pi4",
        client_factory=lambda *a: next(factory),
        wall_clock=lambda: WALL,
        on_queue_change=updates.append,
    )
    for client in clients:
        client.queues["pi4"] = queue()
        task = asyncio.create_task(ma._connect_once(None))
        await until_connected(ma)
        # One at connect: the queue may have changed while the box was disconnected.
        assert updates.pop() == QueueChanged(
            frozenset({"library://playlist/12"}), False, False, Position(3, 60.0)
        )
        client.queues["pi4"] = queue(sources=[], state=PlaybackState.PLAYING)
        client.emit(EventType.QUEUE_UPDATED)
        client.emit(EventType.QUEUE_TIME_UPDATED)
        client.emit(EventType.QUEUE_UPDATED, queue_id="kitchen")  # another player's queue
        assert updates == [QueueChanged(frozenset(), True, False, Position(3, 60.0))] * 2
        updates.clear()
        client.closed.set()
        await task

    clients[0].emit(EventType.QUEUE_UPDATED)  # a client from an old connection is ignored
    assert updates == []


async def test_queue_update_of_a_finished_queue_is_at_the_top():
    updates: list[QueueChanged] = []
    client = FakeClient()
    ma = connected_ma(client)
    ma._on_queue_change = updates.append
    client.queues["pi4"] = queue(ended=True, state=PlaybackState.IDLE, current_index=11)
    ma._queue_changed(client)
    assert updates == [
        QueueChanged(frozenset({"library://playlist/12"}), False, True, Position(0, 0.0))
    ]


async def test_down_time_counts_from_start_and_from_loss():
    clock = FakeClock()
    client = FakeClient()
    ma = MusicAssistant("ws://ma/ws", "t", "pi4", client_factory=lambda *a: client, clock=clock)
    clock.now += 50
    assert ma.down_for() == 50

    task = asyncio.create_task(ma._connect_once(None))
    await until_connected(ma)
    assert ma.down_for() == 0.0

    client.closed.set()
    await task
    clock.now += 7
    assert ma.down_for() == 7


@pytest.mark.parametrize("error", [AuthenticationFailed("expired"), OSError("refused")])
async def test_failed_attempt_returns_false_and_keeps_down_time(error):
    clock = FakeClock()
    ma = MusicAssistant(
        "ws://ma/ws", "t", "pi4", client_factory=lambda *a: FakeClient(error), clock=clock
    )
    clock.now += 10
    assert await ma._connect_once(None) is False
    assert ma.down_for() == 10  # still counted from start, not reset by the failed attempt


async def test_unknown_player_id_is_logged(caplog):
    client = FakeClient(players=())
    ma = MusicAssistant("ws://ma/ws", "t", "pi4", client_factory=lambda *a: client)
    task = asyncio.create_task(ma._connect_once(None))
    await until_connected(ma)
    client.closed.set()
    await task
    assert "MA_PLAYER_ID pi4 is not a player" in caplog.text


@pytest.mark.parametrize(
    ("down_for", "reader", "status", "body"),
    [
        (0.0, True, 200, {"ma": True, "reader": True}),
        (60.0, False, 200, {"ma": False, "reader": False}),
        (121.0, True, 503, {"ma": False, "reader": True}),
    ],
)
async def test_health(down_for, reader, status, body):
    app = create_app(lambda: down_for, lambda: reader)
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/health")
        assert response.status == status
        assert await response.json() == body


@pytest.mark.parametrize(
    ("state", "uri", "expected"),
    [
        (queue(state=PlaybackState.PLAYING), "library://playlist/12", True),
        (queue(state=PlaybackState.PAUSED), "library://playlist/12", False),
        (queue(state=PlaybackState.PLAYING, sources=[]), "library://playlist/12", False),
        (queue(state=PlaybackState.PLAYING), "library://album/3", False),
        (None, "library://playlist/12", False),
    ],
)
def test_playing_means_playing_the_cards_content(state, uri, expected):
    client = FakeClient()
    if state is not None:
        client.queues["pi4"] = state
    assert connected_ma(client).playing(uri) is expected
