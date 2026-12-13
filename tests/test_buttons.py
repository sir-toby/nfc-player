import asyncio
import errno
import logging
from dataclasses import dataclass

import pytest

from nfc_player.buttons import EV_KEY, REPEAT_SECONDS, RETRY_SECONDS, Buttons

EV_SYN, EV_ABS, EV_MSC = 0, 3, 4
ABS_Z, MSC_SCAN = 2, 4
PREV, NEXT, VOL_DOWN, VOL_UP = 288, 289, 290, 291
CODES = {PREV: "prev", NEXT: "next", VOL_DOWN: "vol_down", VOL_UP: "vol_up"}
PATH = "/dev/input/by-id/usb-Encoder-event-joystick"


@dataclass(frozen=True)
class Ev:
    type: int
    code: int
    value: int


def key(code: int, value: int) -> list[Ev]:
    """A key event as the encoder sends it: scan code first, then the key, then a SYN."""
    return [Ev(EV_MSC, MSC_SCAN, 0x90001), Ev(EV_KEY, code, value), Ev(EV_SYN, 0, 0)]


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


class FakeTime:
    """`sleep` for the code under test: it returns only when the test advances the clock."""

    def __init__(self) -> None:
        self.now = 0.0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    async def sleep(self, delay: float) -> None:
        future = asyncio.get_running_loop().create_future()
        self._sleepers.append((self.now + delay, future))
        await future

    async def advance(self, seconds: float) -> None:
        end = self.now + seconds
        while True:
            due = [s for s in self._sleepers if s[0] <= end + 1e-9 and not s[1].done()]
            if not due:
                break
            wake, future = min(due, key=lambda s: s[0])
            self._sleepers.remove((wake, future))
            self.now = wake
            future.set_result(None)
            await settle()
        self.now = end
        await settle()


class FakeMusic:
    def __init__(self, time: FakeTime) -> None:
        self.time = time
        self.calls: list[tuple] = []
        self.fail = False

    async def volume_step(self, up: bool) -> None:
        if self.fail:
            raise OSError("not connected")
        self.calls.append(("volume", up, round(self.time.now, 3)))

    async def skip(self, forward: bool) -> None:
        if self.fail:
            raise OSError("not connected")
        self.calls.append(("skip", forward))


class FakeDevice:
    """Events are fed by the test; `unplug()` ends the read loop the way ENODEV does."""

    def __init__(self) -> None:
        self._events: asyncio.Queue[Ev | OSError] = asyncio.Queue()
        self.closed = False

    def feed(self, *events: Ev) -> None:
        for event in events:
            self._events.put_nowait(event)

    def unplug(self) -> None:
        self._events.put_nowait(OSError(errno.ENODEV, "No such device"))

    async def async_read_loop(self):
        while True:
            event = await self._events.get()
            if isinstance(event, OSError):
                raise event
            yield event

    def close(self) -> None:
        self.closed = True


class FakeOpener:
    """Opens the next device in `devices`; a missing device raises like a missing node."""

    def __init__(self) -> None:
        self.plugged: FakeDevice | None = None
        self.opened: list[FakeDevice] = []

    def __call__(self, path: str) -> FakeDevice:
        assert path == PATH
        if self.plugged is None:
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)
        device, self.plugged = self.plugged, None
        self.opened.append(device)
        return device


@pytest.fixture
def time() -> FakeTime:
    return FakeTime()


@pytest.fixture
def music(time: FakeTime) -> FakeMusic:
    return FakeMusic(time)


def buttons_for(music: FakeMusic, time: FakeTime, opener: FakeOpener | None = None) -> Buttons:
    return Buttons(PATH, CODES, music, open_device=opener or FakeOpener(), sleep=time.sleep)


async def press(buttons: Buttons, code: int, value: int) -> None:
    for event in key(code, value):
        await buttons.handle(event)
    await settle()


# Events


async def test_next_and_previous_act_on_press_only(music, time):
    buttons = buttons_for(music, time)
    await press(buttons, NEXT, 1)
    await press(buttons, NEXT, 0)
    await press(buttons, PREV, 1)
    await press(buttons, PREV, 0)
    assert music.calls == [("skip", True), ("skip", False)]


async def test_noise_and_scan_codes_are_dropped_without_a_log(music, time, caplog):
    buttons = buttons_for(music, time)
    with caplog.at_level(logging.DEBUG):
        for value in (124, 131, 137) * 20:
            await buttons.handle(Ev(EV_ABS, ABS_Z, value))
        await buttons.handle(Ev(EV_MSC, MSC_SCAN, 0x90001))
        await buttons.handle(Ev(EV_SYN, 0, 0))
    assert music.calls == []
    assert caplog.text == ""


async def test_unmapped_button_is_logged_on_press(music, time, caplog):
    buttons = buttons_for(music, time)
    with caplog.at_level(logging.INFO):
        await press(buttons, 292, 1)
        await press(buttons, 292, 0)
    assert music.calls == []
    assert caplog.text.count("unmapped button 292") == 1


async def test_autorepeat_value_is_ignored(music, time):
    buttons = buttons_for(music, time)
    await press(buttons, NEXT, 2)
    assert music.calls == []


async def test_a_failed_skip_is_logged_and_the_next_press_works(music, time, caplog):
    buttons = buttons_for(music, time)
    music.fail = True
    await press(buttons, NEXT, 1)
    assert "next failed: not connected" in caplog.text
    music.fail = False
    await press(buttons, NEXT, 1)
    assert music.calls == [("skip", True)]


# Holding a volume button


async def test_holding_volume_repeats_every_300_ms_until_release(music, time):
    buttons = buttons_for(music, time)
    await press(buttons, VOL_UP, 1)
    assert music.calls == [("volume", True, 0.0)]  # first step on press

    await time.advance(REPEAT_SECONDS - 0.01)
    assert len(music.calls) == 1
    await time.advance(0.01)
    await time.advance(2 * REPEAT_SECONDS)
    assert music.calls == [("volume", True, t) for t in (0.0, 0.3, 0.6, 0.9)]

    await press(buttons, VOL_UP, 0)
    await time.advance(1.0)
    assert len(music.calls) == 4


async def test_short_press_is_one_step(music, time):
    buttons = buttons_for(music, time)
    await press(buttons, VOL_DOWN, 1)
    await time.advance(0.1)
    await press(buttons, VOL_DOWN, 0)
    await time.advance(1.0)
    assert music.calls == [("volume", False, 0.0)]


async def test_both_volume_buttons_held_repeat_independently(music, time):
    buttons = buttons_for(music, time)
    await press(buttons, VOL_UP, 1)
    await time.advance(0.1)
    await press(buttons, VOL_DOWN, 1)
    await time.advance(0.25)
    await press(buttons, VOL_UP, 0)
    await time.advance(0.3)
    await press(buttons, VOL_DOWN, 0)
    assert music.calls == [
        ("volume", True, 0.0),
        ("volume", False, 0.1),
        ("volume", True, 0.3),
        ("volume", False, 0.4),
    ]


async def test_a_second_press_without_release_does_not_start_a_second_repeat(music, time):
    buttons = buttons_for(music, time)
    await press(buttons, VOL_UP, 1)
    await press(buttons, VOL_UP, 1)
    await time.advance(0.3)
    await press(buttons, VOL_UP, 0)
    assert music.calls == [("volume", True, 0.0), ("volume", True, 0.3)]


async def test_a_failed_volume_step_stops_the_repeat_with_one_warning(music, time, caplog):
    buttons = buttons_for(music, time)
    music.fail = True
    await press(buttons, VOL_UP, 1)
    await time.advance(1.0)
    await press(buttons, VOL_UP, 0)
    assert caplog.text.count("volume up failed") == 1


# The device: missing, connected, unplugged, back


async def test_device_missing_at_start_is_logged_once_and_opened_when_it_appears(
    music, time, caplog
):
    opener = FakeOpener()
    buttons = buttons_for(music, time, opener)
    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(buttons.run())
        await settle()
        await time.advance(5 * RETRY_SECONDS)
        assert not buttons.present
        assert caplog.text.count("buttons not available") == 1

        device = FakeDevice()
        opener.plugged = device
        await time.advance(RETRY_SECONDS)
        assert buttons.present
        assert "buttons connected" in caplog.text

        device.feed(*key(NEXT, 1))
        await settle()
        assert music.calls == [("skip", True)]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert device.closed


async def test_unplugged_while_held_stops_the_repeat_and_reopens_after_a_replug(
    music, time, caplog
):
    opener = FakeOpener()
    first = opener.plugged = FakeDevice()
    buttons = buttons_for(music, time, opener)
    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(buttons.run())
        await settle()
        assert buttons.present

        first.feed(*key(VOL_UP, 1))
        await settle()
        first.unplug()  # no release will come
        await settle()
        assert not buttons.present and first.closed
        await time.advance(10 * RETRY_SECONDS)
        assert music.calls == [("volume", True, 0.0)]  # the repeat stopped with the device
        assert caplog.text.count("buttons lost") == 1
        assert "buttons not available" not in caplog.text  # the loss was logged already

        second = opener.plugged = FakeDevice()
        await time.advance(RETRY_SECONDS)
        assert buttons.present and opener.opened == [first, second]
        second.feed(*key(PREV, 1))
        await settle()
        assert music.calls[-1] == ("skip", False)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_permission_denied_is_retried_like_a_missing_device(music, time, caplog):
    def denied(path):
        raise PermissionError(errno.EACCES, "Permission denied", path)

    buttons = Buttons(PATH, CODES, music, open_device=denied, sleep=time.sleep)
    task = asyncio.create_task(buttons.run())
    await time.advance(3 * RETRY_SECONDS)
    assert not buttons.present
    assert caplog.text.count("Permission denied") == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
