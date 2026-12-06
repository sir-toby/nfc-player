import asyncio
from collections.abc import Awaitable, Callable

from nfc_player.cards import Card, normalize_uid
from nfc_player.music import NotConnectedError
from nfc_player.player import Controller, call_later
from nfc_player.reader import CardOff, CardOn, ReaderStatus
from nfc_player.state import CardPosition, Position

ELEPHANT = Card("04AA", "playlist", "library://playlist/12", "Kinderlieder")
LION = Card("04CC", "album", "library://album/3", "Löwenzahn")
BOOK = Card("04BB", "audiobook", "abs://audiobook/7", "Grüffelo")
RADIO = Card("04DD", "radio", "library://radio/1", "Klassik Radio")

NOW = 1_800_000_000.0


class FakeCards:
    def __init__(self, *cards: Card) -> None:
        self._cards = {card.uid: card for card in cards}

    def get(self, uid: str) -> Card | None:
        return self._cards.get(normalize_uid(uid))  # as CardStore does


class FakeMusic:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.fail = False
        # What the queue reports per uri; a uri missing here means "queue plays something else".
        self.positions: dict[str, Position] = {}
        self.now_playing: str | None = None  # uri MA plays without us having asked

    async def play(self, uri: str, start: Position | None = None) -> None:
        if self.fail:
            raise NotConnectedError("not connected")
        self.calls.append(("play", uri, start))

    async def stop(self) -> None:
        self.calls.append(("stop",))

    def position(self, uri: str) -> Position | None:
        return self.positions.get(uri)

    def playing(self, uri: str) -> bool:
        return uri == self.now_playing


class FakePositions:
    def __init__(self, **saved: CardPosition) -> None:
        self.saved = dict(saved)
        self.writes = 0

    def get(self, uid: str) -> CardPosition | None:
        return self.saved.get(uid)

    def put(self, uid: str, position: CardPosition) -> None:
        self.saved[uid] = position
        self.writes += 1


class FakeTimer:
    def __init__(self, delay: float, callback: Callable[[], Awaitable[None]]) -> None:
        self.delay = delay
        self.callback = callback
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class FakeScheduler:
    def __init__(self) -> None:
        self.timers: list[FakeTimer] = []

    def __call__(self, delay: float, callback: Callable[[], Awaitable[None]]) -> FakeTimer:
        self.timers.append(FakeTimer(delay, callback))
        return self.timers[-1]

    async def fire(self) -> None:
        """Let the last debounce run out, as the event loop would."""
        await self.timers[-1].callback()


class FakeClock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


class Box:
    """A controller wired to fakes."""

    def __init__(self, *cards: Card, **saved: CardPosition) -> None:
        self.music = FakeMusic()
        self.positions = FakePositions(**saved)
        self.scheduler = FakeScheduler()
        self.clock = FakeClock()
        self.controller = Controller(
            FakeCards(*cards),
            self.music,
            self.positions,
            debounce=2.0,
            resume_window=30 * 60.0,
            clock=self.clock,
            schedule=self.scheduler,
        )

    async def events(self, *events) -> None:
        for event in events:
            await self.controller.handle(event)


# Removal debounce


async def test_card_off_waits_for_the_debounce_before_saving_and_stopping():
    box = Box(ELEPHANT)
    await box.events(CardOn("04AA"), CardOff("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", None)]
    assert box.scheduler.timers[-1].delay == 2.0

    box.music.positions["library://playlist/12"] = Position(3, 61.5)
    box.clock.now += 2
    await box.scheduler.fire()
    assert box.music.calls[-1] == ("stop",)
    assert box.positions.saved["04AA"] == CardPosition("library://playlist/12", 3, 61.5, NOW + 2)
    assert box.controller.current is None and not box.controller.removal_pending


async def test_same_card_back_within_the_debounce_changes_nothing():
    box = Box(ELEPHANT)
    await box.events(CardOn("04AA"), CardOff("04AA"), CardOn("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", None)]
    assert box.scheduler.timers[-1].cancelled
    assert box.controller.current == ELEPHANT and not box.controller.removal_pending
    assert box.positions.writes == 0


async def test_expiry_after_the_card_came_back_does_nothing():
    box = Box(ELEPHANT)
    await box.events(CardOn("04AA"), CardOff("04AA"), CardOn("04AA"))
    await box.scheduler.timers[0].callback()  # a cancelled timer that fires anyway
    assert box.music.calls == [("play", "library://playlist/12", None)]
    assert box.positions.writes == 0


async def test_different_card_within_the_debounce_swaps_at_once_and_saves_the_old_one():
    box = Box(ELEPHANT, LION)
    await box.events(CardOn("04AA"), CardOff("04AA"))
    box.music.positions["library://playlist/12"] = Position(1, 12.0)
    await box.events(CardOn("04CC"))
    assert box.music.calls == [
        ("play", "library://playlist/12", None),
        ("play", "library://album/3", None),
    ]
    assert box.scheduler.timers[-1].cancelled
    assert box.positions.saved["04AA"].position == Position(1, 12.0)
    assert box.controller.current == LION

    await box.events(CardOff("04CC"))
    assert box.controller.removal_pending  # the new card gets its own debounce


async def test_swap_without_a_removal_in_between_saves_and_ignores_the_late_removal():
    box = Box(ELEPHANT, BOOK)
    await box.events(CardOn("04AA"))
    box.music.positions["library://playlist/12"] = Position(2, 5.0)
    await box.events(CardOn("04BB"), CardOff("04AA"))
    assert box.music.calls[-1] == ("play", "abs://audiobook/7", None)
    assert box.positions.saved["04AA"].position == Position(2, 5.0)
    assert box.controller.current == BOOK and not box.controller.removal_pending


async def test_changed_queue_keeps_the_last_good_position():
    old = CardPosition("library://playlist/12", 4, 30.0, NOW - 3600)
    box = Box(ELEPHANT, **{"04AA": old})
    await box.events(CardOn("04AA"), CardOff("04AA"))
    # someone played something else in the MA app: the queue no longer plays the card
    await box.scheduler.fire()
    assert box.music.calls[-1] == ("stop",)
    assert box.positions.saved["04AA"] == old and box.positions.writes == 0


async def test_unreadable_position_still_stops(caplog):
    box = Box(ELEPHANT)

    def broken(uri):
        raise NotConnectedError("not connected")

    box.music.position = broken
    await box.events(CardOn("04AA"), CardOff("04AA"))
    await box.scheduler.fire()
    assert box.music.calls[-1] == ("stop",)
    assert "could not read the position" in caplog.text


async def test_removal_uid_is_normalized_like_placement():
    box = Box(ELEPHANT)
    await box.events(CardOn("04aa"), CardOff("04:aa"))
    assert box.controller.removal_pending


async def test_shutdown_within_the_debounce_saves_and_stops_now():
    box = Box(ELEPHANT)
    await box.events(CardOn("04AA"), CardOff("04AA"))
    box.music.positions["library://playlist/12"] = Position(2, 7.0)
    await box.controller.shutdown()
    assert box.music.calls[-1] == ("stop",)
    assert box.positions.saved["04AA"].position == Position(2, 7.0)
    assert box.scheduler.timers[-1].cancelled and not box.controller.removal_pending
    await box.scheduler.timers[-1].callback()  # a late expiry does not stop twice
    assert box.music.calls.count(("stop",)) == 1


async def test_shutdown_with_the_card_on_the_reader_leaves_playback_alone():
    box = Box(ELEPHANT)
    await box.events(CardOn("04AA"))
    await box.controller.shutdown()
    assert box.music.calls == [("play", "library://playlist/12", None)]
    assert box.positions.writes == 0


# Restart: MA kept playing while the service was down


async def test_card_on_while_ma_already_plays_it_is_adopted():
    saved = CardPosition("library://playlist/12", 3, 61.5, NOW - 60)
    box = Box(ELEPHANT, **{"04AA": saved})
    box.music.now_playing = "library://playlist/12"
    await box.events(CardOn("04AA"))
    assert box.music.calls == []
    assert box.controller.current == ELEPHANT
    await box.events(CardOff("04AA"))
    assert box.controller.removal_pending  # and from here on it behaves like any card


async def test_card_on_while_ma_plays_something_else_plays_the_card():
    saved = CardPosition("library://playlist/12", 3, 61.5, NOW - 60)
    box = Box(ELEPHANT, **{"04AA": saved})
    box.music.now_playing = "library://album/3"
    await box.events(CardOn("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", Position(3, 61.5))]


async def test_swap_never_adopts():
    box = Box(ELEPHANT, LION)
    await box.events(CardOn("04AA"))
    box.music.now_playing = "library://album/3"  # whatever MA reports, a swap replaces
    await box.events(CardOn("04CC"))
    assert box.music.calls[-1] == ("play", "library://album/3", None)


# Resume per content type


async def test_music_resumes_within_the_window():
    saved = CardPosition("library://playlist/12", 3, 61.5, NOW - 29 * 60)
    box = Box(ELEPHANT, **{"04AA": saved})
    await box.events(CardOn("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", Position(3, 61.5))]


async def test_music_starts_over_after_the_window():
    saved = CardPosition("library://playlist/12", 3, 61.5, NOW - 31 * 60)
    box = Box(ELEPHANT, **{"04AA": saved})
    await box.events(CardOn("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", None)]


async def test_position_of_a_relinked_card_is_ignored():
    saved = CardPosition("library://playlist/99", 3, 61.5, NOW - 60)
    box = Box(ELEPHANT, **{"04AA": saved})
    await box.events(CardOn("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", None)]


async def test_full_round_trip_resumes_after_lift_and_replace():
    box = Box(ELEPHANT)
    await box.events(CardOn("04AA"), CardOff("04AA"))
    box.music.positions["library://playlist/12"] = Position(5, 100.0)
    await box.scheduler.fire()
    box.clock.now += 10 * 60
    await box.events(CardOn("04AA"))
    assert box.music.calls[-1] == ("play", "library://playlist/12", Position(5, 100.0))


async def test_audiobook_always_plays_again_and_saves_nothing():
    stale = CardPosition("abs://audiobook/7", 2, 10.0, NOW - 60)
    box = Box(BOOK, **{"04BB": stale})
    await box.events(CardOn("04BB"), CardOff("04BB"))
    box.music.positions["abs://audiobook/7"] = Position(9, 999.0)
    await box.scheduler.fire()
    await box.events(CardOn("04BB"))
    assert box.music.calls == [
        ("play", "abs://audiobook/7", None),
        ("stop",),
        ("play", "abs://audiobook/7", None),
    ]
    assert box.positions.writes == 0


async def test_radio_is_always_live():
    box = Box(RADIO)
    await box.events(CardOn("04DD"), CardOff("04DD"))
    box.music.positions["library://radio/1"] = Position(0, 3600.0)
    await box.scheduler.fire()
    await box.events(CardOn("04DD"))
    assert box.music.calls == [
        ("play", "library://radio/1", None),
        ("stop",),
        ("play", "library://radio/1", None),
    ]
    assert box.positions.writes == 0


# Unknown cards and failures


async def test_unknown_card_starts_nothing_and_is_remembered():
    box = Box(ELEPHANT)
    await box.events(CardOn("04FF"))
    assert box.controller.last_unknown_uid == "04FF"
    await box.events(CardOff("04FF"))
    assert box.music.calls == []
    assert box.controller.last_unknown_uid is None


async def test_unknown_card_within_the_debounce_is_not_a_swap():
    box = Box(ELEPHANT)
    await box.events(CardOn("04AA"), CardOff("04AA"), CardOn("04FF"))
    assert box.controller.removal_pending and box.controller.current == ELEPHANT
    box.music.positions["library://playlist/12"] = Position(1, 1.0)
    await box.scheduler.fire()
    assert box.music.calls[-1] == ("stop",)
    assert "04AA" in box.positions.saved
    assert box.controller.last_unknown_uid == "04FF"


async def test_music_failure_is_logged_not_raised(caplog):
    box = Box(ELEPHANT)
    box.music.fail = True
    await box.events(CardOn("04AA"))
    assert "not connected" in caplog.text
    await box.events(ReaderStatus(False))  # still handling events afterwards


async def test_default_scheduler_runs_the_callback_after_the_delay():
    ran = asyncio.Event()

    async def callback() -> None:
        ran.set()

    await call_later(0, callback)
    assert ran.is_set()

    ran.clear()
    timer = call_later(0, callback)
    timer.cancel()
    await asyncio.sleep(0)
    assert not ran.is_set()
