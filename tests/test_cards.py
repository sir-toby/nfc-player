import os

import pytest

from nfc_player.cards import CardsError, CardStore, normalize_uid, parse_cards

VALID = """
version: 1
cards:
  "04:a1:b2:c3:d4:e5:80":
    type: playlist
    uri: library://playlist/12
    name: Kinderlieder
    label: Blue elephant
  04B0B1B2B3B4B5:
    type: radio
    uri: library://radio/3
    name: Bayern 3
"""


def test_parse_valid_mapping():
    cards = parse_cards(VALID)
    card = cards["04A1B2C3D4E580"]
    assert (card.type, card.uri, card.name, card.label) == (
        "playlist",
        "library://playlist/12",
        "Kinderlieder",
        "Blue elephant",
    )
    assert cards["04B0B1B2B3B4B5"].label is None


def test_empty_file_means_no_cards():
    assert parse_cards("") == {}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("version: 2\ncards: {}", "version"),
        ("cards:\n  0411: {type: album, uri: x}", "missing name"),
        ("cards:\n  0411: {type: podcast, uri: x, name: y}", "unknown type"),
        (
            "cards:\n  '04:11': {type: album, uri: x, name: y}\n"
            "  '0411': {type: album, uri: x, name: y}",
            "twice",
        ),
        ("- a list", "mapping"),
    ],
)
def test_invalid_mappings_are_rejected(text, message):
    with pytest.raises(CardsError, match=message):
        parse_cards(text)


def test_normalize_uid():
    assert normalize_uid("04:a1-b2 c3") == "04A1B2C3"


def test_store_reloads_on_change_and_keeps_last_good_mapping(tmp_path):
    path = tmp_path / "cards.yaml"
    store = CardStore(path)
    assert store.get("04A1B2C3D4E580") is None  # no file yet

    path.write_text(VALID)
    assert store.get("04a1b2c3d4e580").name == "Kinderlieder"

    path.write_text("cards: [broken")
    os.utime(path, (1, 1))  # make sure the mtime differs even on coarse filesystems
    assert store.get("04A1B2C3D4E580").name == "Kinderlieder"

    path.write_text("cards:\n  04A1B2C3D4E580: {type: album, uri: library://album/1, name: Neu}")
    os.utime(path, (2, 2))
    assert store.get("04A1B2C3D4E580").name == "Neu"
