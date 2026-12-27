import asyncio
from collections.abc import Awaitable, Callable

import pytest

from nfc_player.music import NotConnectedError, QueueChanged
from nfc_player.player import Controller, call_later
from nfc_player.power import PowerChanged
from nfc_player.reader import ReaderStatus, TagOff, TagOn
from nfc_player.state import Position, TagPosition
from nfc_player.tags import Tag, normalize_uid

ELEPHANT = Tag("04AA", "playlist", "library://playlist/12", "Kinderlieder")
LION = Tag("04CC", "album", "library://album/3", "Löwenzahn")
BOOK = Tag("04BB", "audiobook", "abs://audiobook/7", "Grüffelo")
RADIO = Tag("04DD", "radio", "library://radio/1", "Klassik Radio")
SONG = Tag("04EE", "track", "library://track/5", "Schlaflied")
VOICE = Tag("04FF", "voice", "builtin://track/http://box:8080/voice/a.webm", "Gute Nacht")
FOREIGN = "library://album/99"  # started in the MA app

NOW = 1_800_000_000.0


class FakeTags:
    def __init__(self, *tags: Tag) -> None:
        self._tags = {tag.uid: tag for tag in tags}

    def get(self, uid: str) -> Tag | None:
        return self._tags.get(normalize_uid(uid))  # as TagStore does


class FakeMusic:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.fail = False
        # What the queue reports per uri; a uri missing here means "queue plays something else".
        self.positions: dict[str, Position] = {}
        self.now_playing: str | None = None  # uri MA plays without us having asked
        self.options: list[dict] = []  # repeat / from_start of each play, kept out of `calls`

    async def play(
        self,
        uri: str,
        start: Position | None = None,
        *,
        repeat: bool | None = None,
        from_start: bool = False,
    ) -> None:
        if self.fail:
            raise NotConnectedError("not connected")
        self.calls.append(("play", uri, start))
        self.options.append({"repeat": repeat, "from_start": from_start})

    async def stop(self) -> None:
        self.calls.append(("stop",))

    def position(self, uri: str) -> Position | None:
        return self.positions.get(uri)

    def playing(self, uri: str) -> bool:
        return uri == self.now_playing

    def playing_anything(self) -> bool:
        return self.now_playing is not None


class FakePositions:
    def __init__(self, **saved: TagPosition) -> None:
        self.saved = dict(saved)
        self.writes = 0

    def get(self, uid: str) -> TagPosition | None:
        return self.saved.get(uid)

    def put(self, uid: str, position: TagPosition) -> None:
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

    def __init__(
        self, *tags: Tag, repeat_types=frozenset({"playlist"}), on=True, **saved: TagPosition
    ) -> None:
        self.on = on
        self.music = FakeMusic()
        self.positions = FakePositions(**saved)
        self.scheduler = FakeScheduler()
        self.clock = FakeClock()
        self.controller = Controller(
            FakeTags(*tags),
            self.music,
            self.positions,
            debounce=2.0,
            resume_window=30 * 60.0,
            repeat_types=repeat_types,
            clock=self.clock,
            schedule=self.scheduler,
            is_on=lambda: self.on,
        )

    async def events(self, *events) -> None:
        for event in events:
            await self.controller.handle(event)

    async def switch(self, on: bool) -> None:
        self.on = on
        await self.events(PowerChanged(on))


# Removal debounce


async def test_tag_off_waits_for_the_debounce_before_saving_and_stopping():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), TagOff("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", None)]
    assert box.scheduler.timers[-1].delay == 2.0

    box.music.positions["library://playlist/12"] = Position(3, 61.5)
    box.clock.now += 2
    await box.scheduler.fire()
    assert box.music.calls[-1] == ("stop",)
    assert box.positions.saved["04AA"] == TagPosition("library://playlist/12", 3, 61.5, NOW + 2)
    assert box.controller.current is None and not box.controller.removal_pending


async def test_same_tag_back_within_the_debounce_changes_nothing():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), TagOff("04AA"), TagOn("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", None)]
    assert box.scheduler.timers[-1].cancelled
    assert box.controller.current == ELEPHANT and not box.controller.removal_pending
    assert box.positions.writes == 0


async def test_expiry_after_the_tag_came_back_does_nothing():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), TagOff("04AA"), TagOn("04AA"))
    await box.scheduler.timers[0].callback()  # a cancelled timer that fires anyway
    assert box.music.calls == [("play", "library://playlist/12", None)]
    assert box.positions.writes == 0


async def test_different_tag_within_the_debounce_swaps_at_once_and_saves_the_old_one():
    box = Box(ELEPHANT, LION)
    await box.events(TagOn("04AA"), TagOff("04AA"))
    box.music.positions["library://playlist/12"] = Position(1, 12.0)
    await box.events(TagOn("04CC"))
    assert box.music.calls == [
        ("play", "library://playlist/12", None),
        ("play", "library://album/3", None),
    ]
    assert box.scheduler.timers[-1].cancelled
    assert box.positions.saved["04AA"].position == Position(1, 12.0)
    assert box.controller.current == LION

    await box.events(TagOff("04CC"))
    assert box.controller.removal_pending  # the new tag gets its own debounce


async def test_swap_without_a_removal_in_between_saves_and_ignores_the_late_removal():
    box = Box(ELEPHANT, BOOK)
    await box.events(TagOn("04AA"))
    box.music.positions["library://playlist/12"] = Position(2, 5.0)
    await box.events(TagOn("04BB"), TagOff("04AA"))
    assert box.music.calls[-1] == ("play", "abs://audiobook/7", None)
    assert box.positions.saved["04AA"].position == Position(2, 5.0)
    assert box.controller.current == BOOK and not box.controller.removal_pending


async def test_changed_queue_keeps_the_last_good_position():
    old = TagPosition("library://playlist/12", 4, 30.0, NOW - 3600)
    box = Box(ELEPHANT, **{"04AA": old})
    await box.events(TagOn("04AA"), TagOff("04AA"))
    # someone played something else in the MA app: the queue no longer plays the tag
    await box.scheduler.fire()
    assert box.music.calls[-1] == ("stop",)
    assert box.positions.saved["04AA"] == old and box.positions.writes == 0


async def test_unreadable_position_still_stops(caplog):
    box = Box(ELEPHANT)

    def broken(uri):
        raise NotConnectedError("not connected")

    box.music.position = broken
    await box.events(TagOn("04AA"), TagOff("04AA"))
    await box.scheduler.fire()
    assert box.music.calls[-1] == ("stop",)
    assert "could not read the position" in caplog.text


async def test_removal_uid_is_normalized_like_placement():
    box = Box(ELEPHANT)
    await box.events(TagOn("04aa"), TagOff("04:aa"))
    assert box.controller.removal_pending


async def test_shutdown_within_the_debounce_saves_and_stops_now():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), TagOff("04AA"))
    box.music.positions["library://playlist/12"] = Position(2, 7.0)
    await box.controller.shutdown()
    assert box.music.calls[-1] == ("stop",)
    assert box.positions.saved["04AA"].position == Position(2, 7.0)
    assert box.scheduler.timers[-1].cancelled and not box.controller.removal_pending
    await box.scheduler.timers[-1].callback()  # a late expiry does not stop twice
    assert box.music.calls.count(("stop",)) == 1


async def test_shutdown_with_the_tag_on_the_reader_leaves_playback_alone():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"))
    await box.controller.shutdown()
    assert box.music.calls == [("play", "library://playlist/12", None)]
    assert box.positions.writes == 0


# Restart: MA kept playing while the service was down


async def test_tag_on_while_ma_already_plays_it_is_adopted():
    saved = TagPosition("library://playlist/12", 3, 61.5, NOW - 60)
    box = Box(ELEPHANT, **{"04AA": saved})
    box.music.now_playing = "library://playlist/12"
    await box.events(TagOn("04AA"))
    assert box.music.calls == []
    assert box.controller.current == ELEPHANT
    await box.events(TagOff("04AA"))
    assert box.controller.removal_pending  # and from here on it behaves like any tag


async def test_tag_on_while_ma_plays_something_else_plays_the_tag():
    saved = TagPosition("library://playlist/12", 3, 61.5, NOW - 60)
    box = Box(ELEPHANT, **{"04AA": saved})
    box.music.now_playing = "library://album/3"
    await box.events(TagOn("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", Position(3, 61.5))]


async def test_swap_never_adopts():
    box = Box(ELEPHANT, LION)
    await box.events(TagOn("04AA"))
    box.music.now_playing = "library://album/3"  # whatever MA reports, a swap replaces
    await box.events(TagOn("04CC"))
    assert box.music.calls[-1] == ("play", "library://album/3", None)


# Resume per content type


async def test_music_resumes_within_the_window():
    saved = TagPosition("library://playlist/12", 3, 61.5, NOW - 29 * 60)
    box = Box(ELEPHANT, **{"04AA": saved})
    await box.events(TagOn("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", Position(3, 61.5))]


async def test_music_starts_over_after_the_window():
    saved = TagPosition("library://playlist/12", 3, 61.5, NOW - 31 * 60)
    box = Box(ELEPHANT, **{"04AA": saved})
    await box.events(TagOn("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", None)]


async def test_position_of_a_relinked_tag_is_ignored():
    saved = TagPosition("library://playlist/99", 3, 61.5, NOW - 60)
    box = Box(ELEPHANT, **{"04AA": saved})
    await box.events(TagOn("04AA"))
    assert box.music.calls == [("play", "library://playlist/12", None)]


async def test_full_round_trip_resumes_after_lift_and_replace():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), TagOff("04AA"))
    box.music.positions["library://playlist/12"] = Position(5, 100.0)
    await box.scheduler.fire()
    box.clock.now += 10 * 60
    await box.events(TagOn("04AA"))
    assert box.music.calls[-1] == ("play", "library://playlist/12", Position(5, 100.0))


async def test_audiobook_always_plays_again_and_saves_nothing():
    stale = TagPosition("abs://audiobook/7", 2, 10.0, NOW - 60)
    box = Box(BOOK, **{"04BB": stale})
    await box.events(TagOn("04BB"), TagOff("04BB"))
    box.music.positions["abs://audiobook/7"] = Position(9, 999.0)
    await box.scheduler.fire()
    await box.events(TagOn("04BB"))
    assert box.music.calls == [
        ("play", "abs://audiobook/7", None),
        ("stop",),
        ("play", "abs://audiobook/7", None),
    ]
    assert box.positions.writes == 0


async def test_radio_is_always_live():
    box = Box(RADIO)
    await box.events(TagOn("04DD"), TagOff("04DD"))
    box.music.positions["library://radio/1"] = Position(0, 3600.0)
    await box.scheduler.fire()
    await box.events(TagOn("04DD"))
    assert box.music.calls == [
        ("play", "library://radio/1", None),
        ("stop",),
        ("play", "library://radio/1", None),
    ]
    assert box.positions.writes == 0


# End of content (#9)


def plays(uri: str, index: int = 0, elapsed: float = 0.0, **state) -> QueueChanged:
    """A queue update: MA's queue filled from `uri`, playing unless told otherwise."""
    fields = {"playing": True, "ended": False} | state
    position = Position(0, 0.0) if fields["ended"] else Position(index, elapsed)
    return QueueChanged(frozenset({uri}), fields["playing"], fields["ended"], position)


def ended(uri: str) -> QueueChanged:
    return plays(uri, playing=False, ended=True)


TAKEOVER = plays(FOREIGN, 0, 5.0)


@pytest.mark.parametrize(
    ("tag", "repeat"),
    [(ELEPHANT, True), (LION, False), (SONG, False), (BOOK, False), (RADIO, None), (VOICE, False)],
)
async def test_start_sets_the_repeat_mode_of_the_tags_type(tag, repeat):
    box = Box(tag)
    await box.events(TagOn(tag.uid))
    assert box.music.options == [{"repeat": repeat, "from_start": False}]


async def test_repeat_per_type_is_configurable():
    box = Box(ELEPHANT, LION, repeat_types=frozenset({"album"}))
    await box.events(TagOn("04CC"), TagOn("04AA"))
    assert [o["repeat"] for o in box.music.options] == [True, False]


@pytest.mark.parametrize("tag", [LION, SONG, ELEPHANT])  # a playlist ends if the app set repeat off
async def test_ended_music_starts_at_the_top_next_time(tag):
    saved = TagPosition(tag.uri, 4, 30.0, NOW - 60)
    box = Box(tag, **{tag.uid: saved})
    await box.events(TagOn(tag.uid), plays(tag.uri, 9, 170.0), ended(tag.uri), ended(tag.uri))
    assert box.positions.saved[tag.uid] == TagPosition(tag.uri, 0, 0.0, NOW, ended=True)
    assert box.positions.writes == 1  # once, not on every update while ended
    assert box.controller.current == tag  # the end is not a detach

    await box.events(TagOff(tag.uid))
    await box.scheduler.fire()
    box.clock.now += 60
    await box.events(TagOn(tag.uid))
    assert box.music.calls[-1] == ("play", tag.uri, None)


@pytest.mark.parametrize("tag", [LION, SONG])
async def test_lifting_after_the_end_keeps_the_ended_mark(tag):
    # Seen on the Pi: after the end MA still reports the finished queue with a position, and
    # lifting the tag saved that over the "ended" mark (an album would resume on its last track).
    box = Box(tag)
    await box.events(TagOn(tag.uid), plays(tag.uri, 9, 170.0), ended(tag.uri))
    box.music.positions[tag.uri] = Position(9, 0.0)
    await box.events(TagOff(tag.uid))
    await box.scheduler.fire()
    assert box.positions.saved[tag.uid].ended

    box.clock.now += 60
    await box.events(TagOn(tag.uid))
    assert box.music.calls[-1] == ("play", tag.uri, None)


async def test_finished_audiobook_starts_from_the_beginning_once():
    box = Box(BOOK)
    await box.events(TagOn("04BB"), plays(BOOK.uri, 0, 3000.0), ended(BOOK.uri))
    assert box.positions.saved["04BB"].ended
    await box.events(TagOff("04BB"))
    await box.scheduler.fire()

    box.clock.now += 3 * 24 * 3600  # long after any resume window
    await box.events(TagOn("04BB"))
    assert box.music.calls[-1] == ("play", BOOK.uri, None)
    assert box.music.options[-1] == {"repeat": False, "from_start": True}
    assert not box.positions.saved["04BB"].ended

    await box.events(TagOff("04BB"))
    await box.scheduler.fire()
    await box.events(TagOn("04BB"))  # from here on Audiobookshelf resumes again
    assert box.music.options[-1]["from_start"] is False


async def test_voice_always_plays_from_the_start_and_saves_nothing():
    box = Box(VOICE)
    await box.events(TagOn("04FF"), plays(VOICE.uri, 0, 4.0), TagOff("04FF"))
    box.music.positions[VOICE.uri] = Position(0, 4.0)
    await box.scheduler.fire()
    await box.events(TagOn("04FF"), plays(VOICE.uri, 0, 1.0), ended(VOICE.uri))
    await box.events(TagOff("04FF"))
    await box.scheduler.fire()
    await box.events(TagOn("04FF"), plays(VOICE.uri, 0, 2.0), TAKEOVER)
    assert box.controller.current is None  # detached, without a position
    assert box.music.calls == [
        ("play", VOICE.uri, None),
        ("stop",),
        ("play", VOICE.uri, None),
        ("stop",),
        ("play", VOICE.uri, None),
    ]
    assert box.positions.writes == 0
    assert box.music.options[-1] == {"repeat": False, "from_start": False}


async def test_voice_repeats_when_tracks_do():
    box = Box(VOICE, repeat_types=frozenset({"track", "voice"}))
    await box.events(TagOn("04FF"))
    assert box.music.options == [{"repeat": True, "from_start": False}]


async def test_radio_never_ends():
    box = Box(RADIO)
    await box.events(TagOn("04DD"), plays(RADIO.uri), ended(RADIO.uri))
    assert box.positions.writes == 0


async def test_ended_state_from_before_our_own_command_does_not_count():
    box = Box(BOOK)
    # The book ended earlier; updates on their way while it loads again still show that.
    await box.events(TagOn("04BB"), ended(BOOK.uri))
    assert box.positions.writes == 0


# The MA app takes over (#10)


async def test_takeover_detaches_and_saves_the_last_position_seen():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), plays(ELEPHANT.uri, 2, 30.0), plays(ELEPHANT.uri, 2, 41.0))
    assert box.positions.writes == 0  # updates alone never write state.json
    box.clock.now += 5
    await box.events(TAKEOVER)
    assert box.controller.current is None
    assert box.positions.saved["04AA"] == TagPosition(ELEPHANT.uri, 2, 41.0, NOW + 5)

    await box.events(TagOff("04AA"))
    assert not box.controller.removal_pending and box.scheduler.timers == []
    assert box.music.calls == [("play", ELEPHANT.uri, None)]  # no stop


async def test_detached_tag_placed_again_resumes():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), plays(ELEPHANT.uri, 2, 41.0), TAKEOVER, TagOff("04AA"))
    box.clock.now += 10 * 60
    await box.events(TagOn("04AA"))
    assert box.music.calls[-1] == ("play", ELEPHANT.uri, Position(2, 41.0))
    assert box.controller.current == ELEPHANT


async def test_pause_and_skip_from_the_app_are_adopted():
    box = Box(ELEPHANT)
    await box.events(
        TagOn("04AA"),
        plays(ELEPHANT.uri, 2, 41.0),
        plays(ELEPHANT.uri, 2, 45.0, playing=False),  # paused
        plays(ELEPHANT.uri, 3, 0.0),  # skipped
        plays(ELEPHANT.uri, 3, 12.0),
    )
    assert box.music.calls == [("play", ELEPHANT.uri, None)]
    assert box.positions.writes == 0
    assert box.controller.current == ELEPHANT

    await box.events(TAKEOVER)
    assert box.positions.saved["04AA"].position == Position(3, 12.0)


async def test_no_detach_while_our_own_command_loads():
    box = Box(ELEPHANT, LION)
    await box.events(
        TagOn("04CC"),
        plays(LION.uri, 4, 20.0),
        TagOn("04AA"),  # swap: the queue still shows the album for a moment
        plays(LION.uri, 4, 22.0),
        QueueChanged(frozenset(), False, False, None),  # emptied
        plays(ELEPHANT.uri, 0, 0.0, playing=False),  # filled, not yet playing
    )
    assert box.controller.current == ELEPHANT and box.positions.writes == 0

    await box.events(plays(ELEPHANT.uri, 0, 1.0), TAKEOVER)  # seen playing: guard lifted
    assert box.controller.current is None
    assert box.positions.saved["04AA"].position == Position(0, 1.0)


async def test_queue_that_never_shows_the_tag_never_detaches():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), TAKEOVER, TAKEOVER)
    assert box.controller.current == ELEPHANT
    await box.events(TagOff("04AA"))
    await box.scheduler.fire()
    assert box.music.calls[-1] == ("stop",)  # lifting stops, as before


async def test_takeover_within_the_debounce_cancels_the_removal():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), plays(ELEPHANT.uri, 1, 9.0), TagOff("04AA"), TAKEOVER)
    assert box.scheduler.timers[-1].cancelled and not box.controller.removal_pending
    await box.scheduler.timers[-1].callback()  # a late expiry stops nothing
    assert ("stop",) not in box.music.calls
    assert box.positions.saved["04AA"].position == Position(1, 9.0)


async def test_adopted_tag_detaches_with_the_position_at_adoption():
    box = Box(ELEPHANT)
    box.music.now_playing = ELEPHANT.uri
    box.music.positions[ELEPHANT.uri] = Position(6, 80.0)
    await box.events(TagOn("04AA"), TAKEOVER)
    assert box.controller.current is None
    assert box.positions.saved["04AA"].position == Position(6, 80.0)


async def test_takeover_after_the_end_keeps_the_top():
    box = Box(LION)
    await box.events(TagOn("04CC"), plays(LION.uri, 9, 170.0), ended(LION.uri), TAKEOVER)
    assert box.controller.current is None
    assert box.positions.saved["04CC"] == TagPosition(LION.uri, 0, 0.0, NOW, ended=True)


async def test_audiobook_and_radio_detach_without_saving():
    box = Box(BOOK, RADIO)
    await box.events(TagOn("04BB"), plays(BOOK.uri, 0, 500.0), TAKEOVER)
    assert box.controller.current is None
    await box.events(TagOn("04DD"), plays(RADIO.uri), TAKEOVER)
    assert box.controller.current is None
    assert box.positions.writes == 0


async def test_queue_updates_without_a_tag_change_nothing():
    box = Box(ELEPHANT)
    await box.events(TAKEOVER, plays(ELEPHANT.uri))
    assert box.music.calls == [] and box.positions.writes == 0


# Unknown tags and failures


async def test_unknown_tag_starts_nothing_and_is_remembered():
    box = Box(ELEPHANT)
    await box.events(TagOn("04FF"))
    assert box.controller.last_unknown_uid == "04FF"
    await box.events(TagOff("04FF"))
    assert box.music.calls == []
    assert box.controller.last_unknown_uid is None


async def test_unknown_tag_within_the_debounce_is_not_a_swap():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), TagOff("04AA"), TagOn("04FF"))
    assert box.controller.removal_pending and box.controller.current == ELEPHANT
    box.music.positions["library://playlist/12"] = Position(1, 1.0)
    await box.scheduler.fire()
    assert box.music.calls[-1] == ("stop",)
    assert "04AA" in box.positions.saved
    assert box.controller.last_unknown_uid == "04FF"


async def test_music_failure_is_logged_not_raised(caplog):
    box = Box(ELEPHANT)
    box.music.fail = True
    await box.events(TagOn("04AA"))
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


PLAY_ELEPHANT = ("play", ELEPHANT.uri, None)


async def test_music_plays_on_when_switched_off_and_on_with_the_figure_in_place():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"))
    await box.switch(False)
    await box.switch(True)
    assert box.music.calls == [PLAY_ELEPHANT]
    await box.events(TagOff("04AA"))
    assert box.controller.removal_pending


async def test_switching_off_within_the_debounce_keeps_the_music_playing():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), TagOff("04AA"))
    await box.switch(False)
    await box.scheduler.fire()
    assert box.music.calls == [PLAY_ELEPHANT]


@pytest.mark.parametrize("end", ["debounce", "shutdown"])
async def test_a_lift_ending_before_the_queued_switch_off_keeps_the_music_playing(end):
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), TagOff("04AA"))
    box.on = False
    await (box.scheduler.fire() if end == "debounce" else box.controller.shutdown())
    assert box.music.calls == [PLAY_ELEPHANT]


async def test_figures_do_nothing_while_off():
    box = Box(ELEPHANT, LION)
    await box.events(TagOn("04AA"))
    await box.switch(False)
    await box.events(TagOff("04AA"), TagOn("04CC"))
    assert box.music.calls == [PLAY_ELEPHANT] and not box.controller.removal_pending


async def test_a_figure_queued_before_the_switch_off_does_not_play():
    box = Box(ELEPHANT, on=False)
    await box.events(TagOn("04AA"), PowerChanged(False))
    assert box.music.calls == []


async def test_a_figure_lifted_while_off_keeps_its_position_from_then():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"))
    await box.switch(False)
    box.music.positions[ELEPHANT.uri] = Position(2, 7.0)
    await box.events(TagOff("04AA"))
    box.clock.now += 10 * 3600
    await box.switch(True)
    assert box.music.calls == [PLAY_ELEPHANT]
    assert box.positions.saved["04AA"] == TagPosition(ELEPHANT.uri, 2, 7.0, NOW)
    await box.events(TagOn("04AA"))
    assert box.music.calls == [PLAY_ELEPHANT, PLAY_ELEPHANT]


async def test_a_figure_put_back_while_off_is_adopted_if_its_music_still_plays():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"))
    await box.switch(False)
    await box.events(TagOff("04AA"), TagOn("04AA"))
    box.music.now_playing = ELEPHANT.uri
    await box.switch(True)
    assert box.music.calls == [PLAY_ELEPHANT] and box.controller.current == ELEPHANT


async def test_a_figure_put_back_while_off_plays_again_if_its_music_was_stopped():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"))
    await box.switch(False)
    await box.events(TagOff("04AA"), TagOn("04AA"))
    await box.switch(True)
    assert box.music.calls == [PLAY_ELEPHANT, PLAY_ELEPHANT]


@pytest.mark.parametrize("takeover_while_off", [False, True])
async def test_switching_on_leaves_music_from_the_ma_app_alone(takeover_while_off):
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"), plays(ELEPHANT.uri))
    if takeover_while_off:
        await box.switch(False)
        await box.events(plays(FOREIGN))
    else:
        await box.events(plays(FOREIGN))
        await box.switch(False)
    await box.switch(True)
    assert box.music.calls == [PLAY_ELEPHANT] and box.controller.current is None


async def test_switching_on_plays_another_figure_placed_while_off():
    box = Box(ELEPHANT, LION)
    await box.events(TagOn("04AA"))
    await box.switch(False)
    await box.events(TagOff("04AA"), TagOn("04CC"))
    await box.switch(True)
    assert box.music.calls == [PLAY_ELEPHANT, ("play", LION.uri, None)]


async def test_a_figure_gone_with_the_unplugged_reader_does_not_play_on_switching_on():
    box = Box(ELEPHANT, on=False)
    await box.events(TagOn("04AA"), ReaderStatus(False))
    await box.switch(True)
    assert box.music.calls == []


async def test_a_box_restarted_while_off_ignores_figures_until_switched_on():
    box = Box(ELEPHANT, on=False)
    await box.events(TagOn("04AA"))
    assert box.music.calls == []
    await box.switch(True)
    assert box.music.calls == [PLAY_ELEPHANT]


async def test_a_lift_while_off_handled_after_switching_on_again_keeps_the_music_playing():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"))
    await box.switch(False)
    box.on = True
    await box.events(TagOff("04AA"), PowerChanged(True))
    assert box.music.calls == [PLAY_ELEPHANT] and not box.controller.removal_pending


async def test_a_figure_gone_before_the_queued_switch_does_not_play():
    box = Box(ELEPHANT)
    box.on = False
    await box.events(TagOn("04AA"))
    box.on = True
    await box.events(TagOff("04AA"), PowerChanged(False), PowerChanged(True))
    assert box.music.calls == []


async def test_a_restart_while_off_does_not_let_the_figure_replace_other_music():
    box = Box(ELEPHANT, on=False)
    box.music.now_playing = FOREIGN
    await box.events(TagOn("04AA"))
    await box.switch(True)
    assert box.music.calls == []
    await box.events(TagOff("04AA"), TagOn("04AA"))
    assert box.music.calls == [PLAY_ELEPHANT]


async def test_a_reader_reconnected_while_off_does_not_let_the_figure_replace_other_music():
    box = Box(ELEPHANT)
    await box.events(TagOn("04AA"))
    await box.switch(False)
    box.music.now_playing = FOREIGN
    await box.events(ReaderStatus(False), ReaderStatus(True), TagOn("04AA"))
    await box.switch(True)
    assert box.music.calls == [PLAY_ELEPHANT]


async def test_a_queued_switch_on_does_not_play_once_switched_off_again():
    box = Box(ELEPHANT, on=False)
    await box.events(TagOn("04AA"), PowerChanged(True), PowerChanged(False))
    assert box.music.calls == []
    await box.switch(True)
    assert box.music.calls == [PLAY_ELEPHANT]
