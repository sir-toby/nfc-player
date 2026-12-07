import json

import pytest
from aiohttp.test_utils import TestClient, TestServer
from music_assistant_models.enums import MediaType, PlaybackState
from music_assistant_models.media_items import ItemMapping, Radio, Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem, QueueItemOrigin

from nfc_player.detect import SINGLE_TRACK
from nfc_player.health import create_app
from nfc_player.linkpage import PAGE, OnReader, add_link_page, scrub
from nfc_player.music import NotConnectedError
from nfc_player.reader import ReaderStatus, TagOff, TagOn
from nfc_player.tags import TagStore, parse_tags

TOKEN = "secret-ma-token-123"
PLAYLIST = ItemMapping(
    item_id="12", provider="library", name="Kinderlieder", media_type=MediaType.PLAYLIST
)
ALBUM = ItemMapping(item_id="3", provider="library", name="Löwenzahn", media_type=MediaType.ALBUM)
TAGS = """
version: 1
tags:
  04B0B1B2B3B4B5:
    type: radio
    uri: library://radio/3
    name: Bayern 3
    label: Red radio
"""


def ma_queue(**fields) -> PlayerQueue:
    defaults = {
        "queue_id": "pi4",
        "active": True,
        "display_name": "Box",
        "available": True,
        "items": 12,
        "current_index": 0,
        "state": PlaybackState.PLAYING,
        "sources": [PLAYLIST],
    }
    return PlayerQueue(**(defaults | fields))


def from_playlist() -> QueueItem:
    origin = QueueItemOrigin(container=PLAYLIST)
    return QueueItem(queue_id="pi4", queue_item_id="q", name="Lied", duration=1, origin=origin)


class FakeMusic:
    """The two read-only views the page uses; holds a token only to prove it never leaks."""

    def __init__(self, queue: PlayerQueue | None = None, items=()) -> None:
        self.token = TOKEN
        self.queue = queue
        self.items = list(items)
        self.connected = True

    def cached_queue(self):
        if not self.connected:
            raise NotConnectedError("down")
        return self.queue

    async def fetch_queue_items(self, limit: int):
        return self.items[:limit]


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "tags.yaml"
    path.write_text(TAGS)
    store = TagStore(path)
    music = FakeMusic(ma_queue(), [from_playlist()] * 12)
    on_reader = OnReader()
    app = create_app(lambda: 0.0, lambda: True, lambda: None)
    add_link_page(app, store, music, on_reader, lambda: True)
    return app, store, music, on_reader, path


@pytest.fixture
async def client(setup):
    async with TestClient(TestServer(setup[0])) as client:
        yield client


async def post(client, path, body, **headers):
    return await client.post(path, json=body, headers=headers)


async def test_page_is_served_with_a_strict_policy(client):
    response = await client.get("/")
    assert response.status == 200
    assert "Figur verknüpfen" in await response.text()
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]


def test_page_is_german_and_uses_html_dialogs():
    assert '<html lang="de">' in PAGE
    assert "Deine Figuren" in PAGE and "Radiosender" in PAGE
    # Native prompt()/confirm() fail in some in-app browsers.
    assert "prompt(" not in PAGE and "confirm(" not in PAGE
    assert PAGE.count("<dialog") == 2 and "showModal()" in PAGE
    # The strict policy allows no inline handlers.
    assert " onclick=" not in PAGE and " onsubmit=" not in PAGE


def test_page_layout_follows_the_link_flow():
    # Figure on the box, what MA plays, then the actions; the tag list as its own section.
    order = ["Figur verknüpfen", "Auf der Box", "Music Assistant spielt", 'id="notes"']
    order += ["Deine Figuren", "Technische Details", "Was Music Assistant meldet"]
    positions = [PAGE.index(text) for text in order]
    assert positions == sorted(positions)
    assert PAGE.count("<section") == 2 and PAGE.count('aria-labelledby="tagsHeading"') == 1
    # Only the technical details fold away; the tag ID is shown nowhere else.
    assert PAGE.count("<details") == 1
    assert 'placeholder="Name der Figur, z. B. „Rentier“"' in PAGE
    assert PAGE.count('maxlength="60"') == 2
    assert '<label for="renameInput">Name der Figur</label>' in PAGE


@pytest.mark.parametrize(
    "text",
    [
        "Keine Figur",
        "Lege die Figur auf, die du verknüpfen willst.",
        "Neue Figur",
        "Noch nicht verknüpft",
        "Erst eine Figur auflegen",
        "Noch nicht verknüpfbar",
        "“ mit dieser Figur verknüpfen",
        "Ersetzt die bisherige Verknüpfung: ",
        "✓ Diese Figur spielt das schon.",
        "✓ Verknüpft: ",
        " weitere",
        "liegt auf",
        "Noch keine Figuren.",
    ],
)
def test_page_has_the_flow_texts(text):
    assert text in PAGE


async def test_state_shows_reader_tag_detection_and_raw_queue(client, setup):
    _, _, _, on_reader, _ = setup
    on_reader.handle(TagOn("04b0b1b2b3b4b5"))
    body = await (await client.get("/api/state")).json()
    assert body["on_reader"]["uid"] == "04B0B1B2B3B4B5"
    assert body["on_reader"]["tag"]["label"] == "Red radio"
    assert body["detection"] == {
        "linkable": True,
        "type": "playlist",
        "uri": "library://playlist/12",
        "name": "Kinderlieder",
        "warning": None,
    }
    queue = body["queue"]
    assert queue["sources"] == [
        {"media_type": "playlist", "uri": "library://playlist/12", "name": "Kinderlieder"}
    ]
    assert (queue["items"], queue["is_dynamic"], queue["items_fetched"]) == (12, False, 12)
    assert [c["uid"] for c in body["tags"]] == ["04B0B1B2B3B4B5"]


async def test_state_never_contains_the_token_or_url_credentials(client, setup):
    _, _, music, on_reader, _ = setup
    radio = Radio(
        item_id="1",
        provider="builtin",
        name="Stream",
        uri="builtin://radio/https://user:pw@stream.example/live",
        provider_mappings=set(),
    )
    item = QueueItem(queue_id="pi4", queue_item_id="q", name="S", duration=None, media_item=radio)
    music.queue = ma_queue(items=1, sources=[], current_item=item)
    on_reader.handle(TagOn("04AA"))
    text = await (await client.get("/api/state")).text()
    assert TOKEN not in text
    assert "user:pw" not in text and "***@stream.example" in text


async def test_state_while_ma_is_down(client, setup):
    setup[2].connected = False
    body = await (await client.get("/api/state")).json()
    assert body["ma_connected"] is False and body["queue"] is None
    assert body["detection"]["linkable"] is False


async def test_link_the_tag_on_the_reader(client, setup):
    _, store, _, on_reader, path = setup
    on_reader.handle(TagOn("04AA"))
    response = await post(client, "/api/link", {"uid": "04aa", "label": " Blue elephant "})
    assert response.status == 200
    body = await response.json()
    assert body["tag"] == {
        "uid": "04AA",
        "type": "playlist",
        "uri": "library://playlist/12",
        "name": "Kinderlieder",
        "label": "Blue elephant",
    }
    assert parse_tags(path.read_text())["04AA"].uri == "library://playlist/12"
    assert store.get("04AA").label == "Blue elephant"


async def test_link_ignores_content_sent_by_the_client(client, setup):
    _, store, _, on_reader, _ = setup
    on_reader.handle(TagOn("04AA"))
    body = {"uid": "04AA", "type": "radio", "uri": "evil://x", "name": "<script>"}
    assert (await post(client, "/api/link", body)).status == 200
    assert store.get("04AA").uri == "library://playlist/12"


async def test_replace_keeps_the_label_and_reports_added_items(client, setup):
    _, store, music, on_reader, _ = setup
    music.queue = ma_queue(items=13, sources=[ALBUM])
    music.items = [from_playlist()] + [
        QueueItem(
            queue_id="pi4",
            queue_item_id=str(i),
            name="T",
            duration=1,
            origin=QueueItemOrigin(container=ALBUM),
        )
        for i in range(12)
    ]
    on_reader.handle(TagOn("04B0B1B2B3B4B5"))
    body = await (await post(client, "/api/link", {"uid": "04B0B1B2B3B4B5"})).json()
    assert body["tag"]["type"] == "album" and body["tag"]["label"] == "Red radio"
    assert (
        body["warning"]
        == "1 Eintrag wurde zusätzlich zu diesem Album eingereiht. Verknüpft wird nur das Album."
    )


@pytest.mark.parametrize(
    "queue",
    [
        ma_queue(sources=[PLAYLIST, ALBUM]),
        ma_queue(is_dynamic=True),
        ma_queue(items=0, sources=[]),
    ],
)
async def test_link_refused_queue(client, setup, queue):
    _, store, music, on_reader, path = setup
    music.queue = queue
    on_reader.handle(TagOn("04AA"))
    response = await post(client, "/api/link", {"uid": "04AA"})
    assert response.status == 409
    assert (await response.json())["error"]
    assert store.get("04AA") is None and path.read_text() == TAGS


async def test_state_for_a_track_added_to_an_old_queue(client, setup):
    # What the page shows in "Music Assistant spielt": the current item and the queue length.
    _, _, music, on_reader, _ = setup
    track = Track(item_id="7", provider="library", name="Jingle Bells", provider_mappings=set())
    item = QueueItem(queue_id="pi4", queue_item_id="q", name="J", duration=1, media_item=track)
    music.queue = ma_queue(items=17, sources=[], current_item=item)
    on_reader.handle(TagOn("04AA"))
    body = await (await client.get("/api/state")).json()
    assert body["detection"] == {"linkable": False, "reason": SINGLE_TRACK}
    assert body["queue"]["current"] == {
        "media_type": "track",
        "uri": "library://track/7",
        "name": "Jingle Bells",
    }
    assert body["queue"]["items"] == 17


async def test_link_needs_that_tag_on_the_reader(client, setup):
    _, store, _, on_reader, _ = setup
    response = await post(client, "/api/link", {"uid": "04AA"})
    assert response.status == 409  # nothing on the reader
    on_reader.handle(TagOn("04CC"))
    response = await post(client, "/api/link", {"uid": "04AA"})
    assert response.status == 409  # a different tag
    assert "nicht (mehr) auf der Box" in (await response.json())["error"]
    on_reader.handle(TagOff("04CC"))
    assert (await post(client, "/api/link", {"uid": "04CC"})).status == 409
    assert store.get("04AA") is None and store.get("04CC") is None


async def test_rename_and_remove(client, setup):
    _, store, _, _, path = setup
    response = await post(client, "/api/rename", {"uid": "04B0B1B2B3B4B5", "label": "Radio"})
    assert response.status == 200 and (await response.json())["tag"]["label"] == "Radio"
    assert parse_tags(path.read_text())["04B0B1B2B3B4B5"].label == "Radio"

    assert (await post(client, "/api/remove", {"uid": "04:b0:b1:b2:b3:b4:b5"})).status == 200
    assert parse_tags(path.read_text()) == {} and store.get("04B0B1B2B3B4B5") is None
    assert (await post(client, "/api/remove", {"uid": "04B0B1B2B3B4B5"})).status == 404
    assert (await post(client, "/api/rename", {"uid": "04B0", "label": "x"})).status == 404


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/remove", {"uid": "not-hex!"}),
        ("/api/remove", {"uid": 42}),
        ("/api/remove", ["04B0B1B2B3B4B5"]),
        ("/api/rename", {"uid": "04B0B1B2B3B4B5"}),
        ("/api/rename", {"uid": "04B0B1B2B3B4B5", "label": "x" * 61}),
        ("/api/rename", {"uid": "04B0B1B2B3B4B5", "label": "a\nb"}),
    ],
)
async def test_invalid_input_is_rejected(client, setup, path, body):
    response = await post(client, path, body)
    assert response.status == 400
    assert (await response.json())["error"].startswith(("Die ", "Der "))
    assert setup[4].read_text() == TAGS


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {
            "data": "uid=04B0B1B2B3B4B5",
            "headers": {"Content-Type": "application/x-www-form-urlencoded"},
        },
        {"data": json.dumps({"uid": "04B0B1B2B3B4B5"}), "headers": {"Content-Type": "text/plain"}},
        {"json": {"uid": "04B0B1B2B3B4B5"}, "headers": {"Sec-Fetch-Site": "cross-site"}},
        {"json": {"uid": "04B0B1B2B3B4B5"}, "headers": {"Origin": "http://evil.example"}},
    ],
)
async def test_cross_site_writes_are_refused(client, setup, request_kwargs):
    response = await client.post("/api/remove", **request_kwargs)
    assert response.status in (403, 415)
    assert setup[4].read_text() == TAGS


async def test_same_origin_browser_request_is_allowed(client):
    origin = f"http://{client.host}:{client.port}"
    headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin"}
    response = await post(client, "/api/remove", {"uid": "04B0B1B2B3B4B5"}, **headers)
    assert response.status == 200


async def test_invalid_tags_file_is_not_overwritten(client, setup):
    path = setup[4]
    path.write_text("tags: [broken")
    response = await post(client, "/api/remove", {"uid": "04B0B1B2B3B4B5"})
    assert response.status == 409 and "ungültig" in (await response.json())["error"]
    assert path.read_text() == "tags: [broken"


def test_on_reader_follows_the_reader_events():
    on_reader = OnReader()
    on_reader.handle(TagOn("04:aa"))
    assert on_reader.uid == "04AA"
    on_reader.handle(TagOff("04BB"))  # another tag's late removal changes nothing
    assert on_reader.uid == "04AA"
    on_reader.handle(TagOff("04AA"))
    assert on_reader.uid is None
    on_reader.handle(TagOn("04AA"))
    on_reader.handle(ReaderStatus(True))
    assert on_reader.uid == "04AA"
    on_reader.handle(ReaderStatus(False))
    assert on_reader.uid is None


def test_scrub_removes_userinfo_only():
    assert scrub({"a": ["http://u:p@h/x", "library://playlist/1"]}) == {
        "a": ["http://***@h/x", "library://playlist/1"]
    }
