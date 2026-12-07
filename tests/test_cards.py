import os

import pytest

from nfc_player.cards import (
    Card,
    CardsError,
    CardStore,
    dump_cards,
    normalize_uid,
    parse_cards,
)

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


# Writes from the link page


def test_dump_round_trips_through_parse():
    cards = parse_cards(VALID)
    text = dump_cards(cards)
    assert text.startswith("# Written by nfc-player")
    assert parse_cards(text) == cards
    # Digit-only UIDs stay strings (YAML would read 12345678 as a number).
    odd = {"12345678": Card("12345678", "track", "library://track/1", "Lied: Teil 1")}
    assert parse_cards(dump_cards(odd)) == odd


def test_link_creates_the_file_and_the_store_sees_it_at_once(tmp_path):
    path = tmp_path / "cards.yaml"
    store = CardStore(path)
    assert store.get("04AA") is None
    card = store.link("04:aa", "album", "library://album/3", "Löwenzahn")
    assert card == Card("04AA", "album", "library://album/3", "Löwenzahn")
    assert store.get("04AA") == card
    assert parse_cards(path.read_text()) == {"04AA": card}
    assert [p.name for p in tmp_path.iterdir()] == ["cards.yaml"]  # no temp file left


def test_a_second_store_sees_a_write_within_the_same_mtime(tmp_path):
    path = tmp_path / "cards.yaml"
    path.write_text(VALID)
    reader, writer = CardStore(path), CardStore(path)
    assert reader.get("04B0B1B2B3B4B5").name == "Bayern 3"
    before = path.stat().st_mtime_ns
    writer.remove("04B0B1B2B3B4B5")
    os.utime(path, ns=(before, before))  # as if the write fell into the same mtime tick
    assert reader.get("04B0B1B2B3B4B5") is None  # the replace is a new inode


def test_replace_keeps_the_label_unless_given(tmp_path):
    path = tmp_path / "cards.yaml"
    path.write_text(VALID)
    store = CardStore(path)
    card = store.link("04A1B2C3D4E580", "album", "library://album/3", "Löwenzahn")
    assert (card.uri, card.label) == ("library://album/3", "Blue elephant")
    card = store.link("04A1B2C3D4E580", "album", "library://album/3", "Löwenzahn", label="Lion")
    assert card.label == "Lion"
    card = store.link("04A1B2C3D4E580", "album", "library://album/3", "Löwenzahn", label="")
    assert card.label is None
    assert parse_cards(path.read_text())["04A1B2C3D4E580"] == card


def test_rename_and_remove(tmp_path):
    path = tmp_path / "cards.yaml"
    path.write_text(VALID)
    store = CardStore(path)
    assert store.rename("04B0B1B2B3B4B5", "Red radio").label == "Red radio"
    assert store.rename("04A1B2C3D4E580", "").label is None
    store.remove("04B0B1B2B3B4B5")
    on_disk = parse_cards(path.read_text())
    assert list(on_disk) == ["04A1B2C3D4E580"] and on_disk["04A1B2C3D4E580"].label is None
    assert [c.uid for c in store.all()] == ["04A1B2C3D4E580"]
    with pytest.raises(KeyError):
        store.rename("04FF", "x")
    with pytest.raises(KeyError):
        store.remove("04FF")


def test_writes_start_from_the_file_and_refuse_an_invalid_one(tmp_path):
    path = tmp_path / "cards.yaml"
    store = CardStore(path)
    store.link("04AA", "track", "library://track/1", "Lied")
    path.write_text(VALID)  # a hand edit the cache has not seen yet
    store.link("04CC", "radio", "library://radio/1", "Klassik")
    assert set(parse_cards(path.read_text())) == {"04A1B2C3D4E580", "04B0B1B2B3B4B5", "04CC"}

    path.write_text("cards: [broken")
    with pytest.raises(CardsError):
        store.link("04DD", "track", "library://track/2", "Lied")
    assert path.read_text() == "cards: [broken"


def test_a_failed_write_leaves_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "cards.yaml"
    path.write_text(VALID)
    store = CardStore(path)

    def broken_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        store.remove("04B0B1B2B3B4B5")
    assert path.read_text() == VALID
    assert [p.name for p in tmp_path.iterdir()] == ["cards.yaml"]
    assert store.get("04B0B1B2B3B4B5").name == "Bayern 3"


def test_unquoted_uids_are_read_as_written():
    text = """
version: 1
cards:
  04123456: {type: track, uri: library://track/1, name: Octal}
  12345678: {type: track, uri: library://track/2, name: Int}
  1E5: {type: track, uri: library://track/3, name: Float}
  04:a1:b2: {type: track, uri: library://track/4, name: Sexagesimal}
  "0099": {type: track, uri: library://track/5, name: Quoted, label: 42}
"""
    cards = parse_cards(text)
    assert list(cards) == ["04123456", "12345678", "1E5", "04A1B2", "0099"]
    assert cards["0099"].label == "42"
    assert parse_cards(dump_cards(cards)) == cards


def test_missing_file_is_logged_once_per_disappearance(tmp_path, caplog):
    path = tmp_path / "cards.yaml"
    store = CardStore(path)
    for _ in range(3):
        assert store.get("04AA") is None
        assert store.all() == []
    assert caplog.text.count("not found") == 1

    path.write_text(VALID)
    assert store.all()
    path.unlink()
    store.all()
    store.all()
    assert caplog.text.count("not found") == 2


def test_invalid_file_is_logged_once_per_version(tmp_path, caplog):
    path = tmp_path / "cards.yaml"
    path.write_text("cards: [broken")
    store = CardStore(path)
    for _ in range(3):
        store.get("04AA")
        store.all()
    assert caplog.text.count("is invalid") == 1
