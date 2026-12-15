import pytest
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.media_items import (
    Audiobook,
    ItemMapping,
    MediaItemChapter,
    MediaItemMetadata,
    Radio,
    Track,
)
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem, QueueItemOrigin

from nfc_player.detect import (
    DYNAMIC,
    EMPTY,
    NO_CURRENT,
    NOT_CONNECTED,
    SEVERAL,
    SINGLE_TRACK,
    UNSUPPORTED,
    Linkable,
    QueueSnapshot,
    Ref,
    Refused,
    detect,
    read_queue,
    snapshot,
)

PLAYLIST = Ref("playlist", "library://playlist/12", "Kinderlieder")
ALBUM = Ref("album", "spotify://album/1kT", "Sesamstraße")
TRACK = Ref("track", "library://track/311", "Aramsamsam")
BOOK = Ref("audiobook", "audiobookshelf://audiobook/li_8f2", "Das Sams")
RADIO = Ref("radio", "radiobrowser://radio/9617", "Radio Teddy")


def snap(sources=(), items=1, current=None, is_dynamic=False, origins=None) -> QueueSnapshot:
    return QueueSnapshot(tuple(sources), items, current, is_dynamic, origins)


@pytest.mark.parametrize(
    ("queue", "expected"),
    [
        # Exactly one playlist/album source: that container
        (
            snap([PLAYLIST], items=12, origins=(PLAYLIST.uri,) * 12),
            Linkable("playlist", PLAYLIST.uri, "Kinderlieder"),
        ),
        (snap([ALBUM], items=18), Linkable("album", ALBUM.uri, "Sesamstraße")),
        # Origins not reported at all: can't tell, no warning
        (
            snap([PLAYLIST], items=3, origins=(None,) * 3),
            Linkable("playlist", PLAYLIST.uri, "Kinderlieder"),
        ),
        # No source, one item: that track, audiobook or radio station
        (snap(current=TRACK), Linkable("track", TRACK.uri, "Aramsamsam")),
        (snap(current=BOOK), Linkable("audiobook", BOOK.uri, "Das Sams")),
        (snap(current=RADIO), Linkable("radio", RADIO.uri, "Radio Teddy")),
        # A single-item source (should MA report one) counts as that item
        (snap([BOOK]), Linkable("audiobook", BOOK.uri, "Das Sams")),
        # Dynamic, empty, no queue at all
        (snap([PLAYLIST], items=40, is_dynamic=True), Refused(DYNAMIC)),
        (snap([], items=0), Refused(EMPTY)),
        (None, Refused(EMPTY)),
        (snap(current=None), Refused(NO_CURRENT)),
    ],
)
def test_detection_table(queue, expected):
    assert detect(queue) == expected


@pytest.mark.parametrize(
    "queue",
    [
        snap([PLAYLIST, ALBUM], items=30),  # several sources
        snap([], items=3, current=BOOK),  # several loose items
        snap([BOOK], items=2, current=BOOK),  # a single-item source plus more
        snap([], items=2),  # nothing reported as current
    ],
)
def test_hand_built_queues_are_refused_with_the_playlist_hint(queue):
    result = detect(queue)
    assert isinstance(result, Refused)
    assert "Speichere sie in Music Assistant als Playlist" in result.reason
    assert f"({queue.items} Einträge)" in result.reason


@pytest.mark.parametrize(
    "queue",
    [
        snap([], items=17, current=TRACK),  # one track appended to an old queue
        snap([PLAYLIST, ALBUM], items=30, current=TRACK),
        snap([TRACK], items=2, current=TRACK),
    ],
)
def test_mixed_queue_while_a_track_plays_says_how_to_play_just_that_track(queue):
    assert detect(queue) == Refused(SINGLE_TRACK)
    assert "Jetzt spielen (Warteschlange ersetzen)" in SINGLE_TRACK


def test_the_track_hint_changes_only_the_text_not_the_rule():
    # Linkable stays linkable while a track plays: a playlist, or one track alone.
    assert detect(snap([PLAYLIST], items=12, current=TRACK)) == Linkable(
        "playlist", PLAYLIST.uri, "Kinderlieder"
    )
    assert detect(snap(current=TRACK)) == Linkable("track", TRACK.uri, "Aramsamsam")


def test_items_added_on_top_of_a_playlist_warn_but_link_the_playlist():
    queue = snap([PLAYLIST], items=14, origins=(PLAYLIST.uri,) * 12 + (None, "library://album/3"))
    result = detect(queue)
    assert isinstance(result, Linkable)
    assert (result.type, result.uri) == ("playlist", PLAYLIST.uri)
    assert (
        result.warning == "2 Einträge wurden zusätzlich zu dieser Playlist eingereiht. "
        "Verknüpft wird nur die Playlist."
    )


@pytest.mark.parametrize(
    "queue",
    [
        snap(current=Ref("podcast_episode", "library://podcast_episode/1", "Folge 1")),
        snap([Ref("artist", "library://artist/4", "Rolf Zuckowski")], items=80),
    ],
)
def test_other_media_types_are_refused(queue):
    result = detect(queue)
    assert isinstance(result, Refused) and "lässt sich nicht verknüpfen" in result.reason


# From the MA client's models

PLAYLIST_MAPPING = ItemMapping(
    item_id="12", provider="library", name="Kinderlieder", media_type=MediaType.PLAYLIST
)


def ma_queue(**fields) -> PlayerQueue:
    defaults = {
        "queue_id": "pi4",
        "active": True,
        "display_name": "Box",
        "available": True,
        "items": 1,
        "current_index": 0,
        "state": PlaybackState.PLAYING,
        "sources": [],
    }
    return PlayerQueue(**(defaults | fields))


def item(media=None, origin=None, name="Lied") -> QueueItem:
    return QueueItem(
        queue_id="pi4", queue_item_id="q", name=name, duration=100, media_item=media, origin=origin
    )


@pytest.mark.parametrize(
    ("media", "expected"),
    [
        (
            Track(item_id="311", provider="library", name="Aramsamsam", provider_mappings=set()),
            Linkable("track", "library://track/311", "Aramsamsam"),
        ),
        (
            Audiobook(
                item_id="li_8f2",
                provider="audiobookshelf",
                name="Das Sams",
                provider_mappings=set(),
            ),
            Linkable("audiobook", "audiobookshelf://audiobook/li_8f2", "Das Sams"),
        ),
        (
            Radio(
                item_id="9617", provider="radiobrowser", name="Radio Teddy", provider_mappings=set()
            ),
            Linkable("radio", "radiobrowser://radio/9617", "Radio Teddy"),
        ),
    ],
)
def test_single_items_from_ma_models(media, expected):
    queue = ma_queue(current_item=item(media, name="Volker Rosin - " + media.name))
    assert detect(snapshot(queue)) == expected  # the item's own name, not "artist - title"


def test_raw_view_counts_the_current_items_chapters():
    chapters = [
        MediaItemChapter(position=i, name=f"Kapitel {i}", start=600.0 * (i - 1)) for i in (1, 2, 3)
    ]
    book = Audiobook(
        item_id="li_8f2",
        provider="audiobookshelf",
        name="Das Sams",
        provider_mappings=set(),
        metadata=MediaItemMetadata(chapters=chapters),
    )
    assert snapshot(ma_queue(current_item=item(book))).raw()["current_chapters"] == 3
    book.metadata.chapters = []
    assert snapshot(ma_queue(current_item=item(book))).raw()["current_chapters"] is None
    # A media item given only as a mapping has no metadata at all.
    assert snapshot(ma_queue(current_item=item(PLAYLIST_MAPPING))).current_chapters is None
    assert snapshot(ma_queue(current_item=None)).current_chapters is None


class FakeQueueSource:
    def __init__(self, queue, items=(), error=None) -> None:
        self.queue, self.items, self.error = queue, list(items), error
        self.fetches = 0

    def cached_queue(self):
        return self.queue

    async def fetch_queue_items(self, limit: int):
        self.fetches += 1
        if self.error:
            raise self.error
        return self.items[:limit]


async def test_read_queue_fetches_origins_only_for_a_single_container():
    origin = QueueItemOrigin(container=PLAYLIST_MAPPING)
    items = [item(origin=origin), item(origin=origin), item()]
    source = FakeQueueSource(ma_queue(items=3, sources=[PLAYLIST_MAPPING]), items)
    queue = await read_queue(source)
    assert queue.origins == ("library://playlist/12", "library://playlist/12", None)
    assert detect(queue).warning.startswith("1 Eintrag wurde zusätzlich")
    raw = queue.raw()
    assert raw["item_origins"] == {"library://playlist/12": 2, "(none)": 1}
    assert raw["sources"] == (
        {"media_type": "playlist", "uri": "library://playlist/12", "name": "Kinderlieder"},
    )
    assert (raw["items"], raw["is_dynamic"], raw["state"]) == (3, False, "playing")

    for queue in (ma_queue(), ma_queue(items=5, sources=[PLAYLIST_MAPPING], is_dynamic=True)):
        source = FakeQueueSource(queue)
        await read_queue(source)
        assert source.fetches == 0


async def test_read_queue_without_items_still_links_without_warning():
    source = FakeQueueSource(ma_queue(items=3, sources=[PLAYLIST_MAPPING]), error=RuntimeError("x"))
    queue = await read_queue(source)
    assert queue.origins is None and "item_origins" not in queue.raw()
    assert detect(queue) == Linkable("playlist", "library://playlist/12", "Kinderlieder")


async def test_no_queue_for_the_player():
    assert await read_queue(FakeQueueSource(None)) is None


@pytest.mark.parametrize(
    "text", [NOT_CONNECTED, EMPTY, DYNAMIC, SEVERAL, SINGLE_TRACK, UNSUPPORTED, NO_CURRENT]
)
def test_reasons_are_german(text):
    # Shown as they are on the (German) link page, which says "Figur", never "tag" or "card".
    english = (" the ", "Try ", "Play ", "queue", "tag", "card")
    assert not any(word in text for word in english)
    assert any(word in text for word in ("Spiele", "Starte", "Speichere", "Versuche", "Tippe"))
