import os

import pytest

from nfc_player.tags import (
    Tag,
    TagsError,
    TagStore,
    dump_tags,
    normalize_uid,
    parse_tags,
)

VALID = """
version: 1
tags:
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
    tags = parse_tags(VALID)
    tag = tags["04A1B2C3D4E580"]
    assert (tag.type, tag.uri, tag.name, tag.label) == (
        "playlist",
        "library://playlist/12",
        "Kinderlieder",
        "Blue elephant",
    )
    assert tags["04B0B1B2B3B4B5"].label is None


def test_empty_file_means_no_tags():
    assert parse_tags("") == {}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("version: 2\ntags: {}", "version"),
        ("tags:\n  0411: {type: album, uri: x}", "missing name"),
        ("tags:\n  0411: {type: podcast, uri: x, name: y}", "unknown type"),
        (
            "tags:\n  '04:11': {type: album, uri: x, name: y}\n"
            "  '0411': {type: album, uri: x, name: y}",
            "twice",
        ),
        ("- a list", "mapping"),
    ],
)
def test_invalid_mappings_are_rejected(text, message):
    with pytest.raises(TagsError, match=message):
        parse_tags(text)


def test_normalize_uid():
    assert normalize_uid("04:a1-b2 c3") == "04A1B2C3"


def test_store_reloads_on_change_and_keeps_last_good_mapping(tmp_path):
    path = tmp_path / "tags.yaml"
    store = TagStore(path)
    assert store.get("04A1B2C3D4E580") is None  # no file yet

    path.write_text(VALID)
    assert store.get("04a1b2c3d4e580").name == "Kinderlieder"

    path.write_text("tags: [broken")
    os.utime(path, (1, 1))  # make sure the mtime differs even on coarse filesystems
    assert store.get("04A1B2C3D4E580").name == "Kinderlieder"

    path.write_text("tags:\n  04A1B2C3D4E580: {type: album, uri: library://album/1, name: Neu}")
    os.utime(path, (2, 2))
    assert store.get("04A1B2C3D4E580").name == "Neu"


# Writes from the link page


def test_dump_round_trips_through_parse():
    tags = parse_tags(VALID)
    text = dump_tags(tags)
    assert text.startswith("# Written by nfc-player")
    assert parse_tags(text) == tags
    # Digit-only UIDs stay strings (YAML would read 12345678 as a number).
    odd = {"12345678": Tag("12345678", "track", "library://track/1", "Lied: Teil 1")}
    assert parse_tags(dump_tags(odd)) == odd


def test_link_creates_the_file_and_the_store_sees_it_at_once(tmp_path):
    path = tmp_path / "tags.yaml"
    store = TagStore(path)
    assert store.get("04AA") is None
    tag = store.link("04:aa", "album", "library://album/3", "Löwenzahn")
    assert tag == Tag("04AA", "album", "library://album/3", "Löwenzahn")
    assert store.get("04AA") == tag
    assert parse_tags(path.read_text()) == {"04AA": tag}
    assert [p.name for p in tmp_path.iterdir()] == ["tags.yaml"]  # no temp file left


def test_a_second_store_sees_a_write_within_the_same_mtime(tmp_path):
    path = tmp_path / "tags.yaml"
    path.write_text(VALID)
    reader, writer = TagStore(path), TagStore(path)
    assert reader.get("04B0B1B2B3B4B5").name == "Bayern 3"
    before = path.stat().st_mtime_ns
    writer.remove("04B0B1B2B3B4B5")
    os.utime(path, ns=(before, before))  # as if the write fell into the same mtime tick
    assert reader.get("04B0B1B2B3B4B5") is None  # the replace is a new inode


def test_replace_keeps_the_label_unless_given(tmp_path):
    path = tmp_path / "tags.yaml"
    path.write_text(VALID)
    store = TagStore(path)
    tag = store.link("04A1B2C3D4E580", "album", "library://album/3", "Löwenzahn")
    assert (tag.uri, tag.label) == ("library://album/3", "Blue elephant")
    tag = store.link("04A1B2C3D4E580", "album", "library://album/3", "Löwenzahn", label="Lion")
    assert tag.label == "Lion"
    tag = store.link("04A1B2C3D4E580", "album", "library://album/3", "Löwenzahn", label="")
    assert tag.label is None
    assert parse_tags(path.read_text())["04A1B2C3D4E580"] == tag


def test_rename_and_remove(tmp_path):
    path = tmp_path / "tags.yaml"
    path.write_text(VALID)
    store = TagStore(path)
    assert store.rename("04B0B1B2B3B4B5", "Red radio").label == "Red radio"
    assert store.rename("04A1B2C3D4E580", "").label is None
    store.remove("04B0B1B2B3B4B5")
    on_disk = parse_tags(path.read_text())
    assert list(on_disk) == ["04A1B2C3D4E580"] and on_disk["04A1B2C3D4E580"].label is None
    assert [t.uid for t in store.all()] == ["04A1B2C3D4E580"]
    with pytest.raises(KeyError):
        store.rename("04FF", "x")
    with pytest.raises(KeyError):
        store.remove("04FF")


def test_writes_start_from_the_file_and_refuse_an_invalid_one(tmp_path):
    path = tmp_path / "tags.yaml"
    store = TagStore(path)
    store.link("04AA", "track", "library://track/1", "Lied")
    path.write_text(VALID)  # a hand edit the cache has not seen yet
    store.link("04CC", "radio", "library://radio/1", "Klassik")
    assert set(parse_tags(path.read_text())) == {"04A1B2C3D4E580", "04B0B1B2B3B4B5", "04CC"}

    path.write_text("tags: [broken")
    with pytest.raises(TagsError):
        store.link("04DD", "track", "library://track/2", "Lied")
    assert path.read_text() == "tags: [broken"


def test_a_failed_write_leaves_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "tags.yaml"
    path.write_text(VALID)
    store = TagStore(path)

    def broken_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        store.remove("04B0B1B2B3B4B5")
    assert path.read_text() == VALID
    assert [p.name for p in tmp_path.iterdir()] == ["tags.yaml"]
    assert store.get("04B0B1B2B3B4B5").name == "Bayern 3"


def test_unquoted_uids_are_read_as_written():
    text = """
version: 1
tags:
  04123456: {type: track, uri: library://track/1, name: Octal}
  12345678: {type: track, uri: library://track/2, name: Int}
  1E5: {type: track, uri: library://track/3, name: Float}
  04:a1:b2: {type: track, uri: library://track/4, name: Sexagesimal}
  "0099": {type: track, uri: library://track/5, name: Quoted, label: 42}
"""
    tags = parse_tags(text)
    assert list(tags) == ["04123456", "12345678", "1E5", "04A1B2", "0099"]
    assert tags["0099"].label == "42"
    assert parse_tags(dump_tags(tags)) == tags


def test_missing_file_is_logged_once_per_disappearance(tmp_path, caplog):
    path = tmp_path / "tags.yaml"
    store = TagStore(path)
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
    path = tmp_path / "tags.yaml"
    path.write_text("tags: [broken")
    store = TagStore(path)
    for _ in range(3):
        store.get("04AA")
        store.all()
    assert caplog.text.count("is invalid") == 1


def test_voice_tag_round_trips_through_the_file(tmp_path):
    store = TagStore(tmp_path / "tags.yaml")
    uri = "builtin://track/http://box:8080/voice/AAAAAAAAAAAAAAAAAAAAAA.webm"
    store.link("04FF", "voice", uri, "Gute Nacht", "Oma")
    text = (tmp_path / "tags.yaml").read_text()
    assert "type: voice" in text
    assert parse_tags(text)["04FF"] == Tag("04FF", "voice", uri, "Gute Nacht", "Oma")
    assert store.read() == {"04FF": Tag("04FF", "voice", uri, "Gute Nacht", "Oma")}
