import asyncio
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer
from music_assistant_models.errors import AuthenticationFailed

from nfc_player.health import create_app
from nfc_player.music import MusicAssistant, NotConnectedError


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeClient:
    """Stands in for MusicAssistantClient: connects, then stays up until `close()`."""

    def __init__(self, error: Exception | None = None, players: tuple[str, ...] = ("pi4",)):
        self.error = error
        self.closed = asyncio.Event()
        self.disconnected = False
        self.calls: list[tuple] = []
        self.players = SimpleNamespace(get=lambda pid: object() if pid in players else None)
        self.player_queues = SimpleNamespace(play_media=self._play_media, stop=self._stop)

    async def start_listening(self, ready: asyncio.Event) -> None:
        if self.error:
            raise self.error
        ready.set()
        await self.closed.wait()

    async def disconnect(self) -> None:
        self.disconnected = True

    async def _play_media(self, queue_id, media, option):
        self.calls.append(("play_media", queue_id, media, option.value))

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
        ("play_media", "pi4", "library://playlist/12", "replace"),
        ("stop", "pi4"),
    ]

    client.closed.set()
    assert await task is True
    assert not ma.connected and client.disconnected


async def test_commands_without_connection_raise():
    ma = MusicAssistant("ws://ma/ws", "token", "pi4", client_factory=lambda *a: FakeClient())
    with pytest.raises(NotConnectedError):
        await ma.play("library://playlist/12")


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
