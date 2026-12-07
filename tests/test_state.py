import json
import os

import pytest

from nfc_player.state import CardPosition, PositionStore, write_atomically

POSITION = CardPosition("library://playlist/12", 3, 61.5, 1_800_000_000.0)


def test_round_trip_survives_a_restart(tmp_path):
    path = tmp_path / "state.json"
    PositionStore(path).put("04AA", POSITION)
    assert PositionStore(path).get("04AA") == POSITION
    data = json.loads(path.read_text())
    assert data == {
        "version": 1,
        "positions": {
            "04AA": {
                "uri": "library://playlist/12",
                "index": 3,
                "elapsed": 61.5,
                "played_at": 1_800_000_000.0,
            }
        },
    }


def test_put_keeps_the_other_cards(tmp_path):
    path = tmp_path / "state.json"
    store = PositionStore(path)
    store.put("04AA", POSITION)
    store.put("04CC", CardPosition("library://album/3", 0, 1.0, 1.0))
    assert set(json.loads(path.read_text())["positions"]) == {"04AA", "04CC"}


def test_missing_file_means_no_positions(tmp_path):
    assert PositionStore(tmp_path / "state.json").get("04AA") is None


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[]",
        '{"version": 2, "positions": {}}',
        '{"version": 1, "positions": []}',
        '{"version": 1, "positions": {"04AA": {"uri": "x"}}}',
        '{"version": 1, "positions": {"04AA": {"uri": "x", "index": "a", '
        '"elapsed": 1, "played_at": 1}}}',
    ],
)
def test_corrupt_file_means_no_positions_and_is_logged(tmp_path, caplog, text):
    path = tmp_path / "state.json"
    path.write_text(text)
    store = PositionStore(path)
    assert store.get("04AA") is None
    assert "invalid" in caplog.text
    store.put("04AA", POSITION)  # the next save replaces the broken file
    assert PositionStore(path).get("04AA") == POSITION


def test_atomic_write_replaces_and_leaves_no_temp_file(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("old")
    write_atomically(path, "new")
    assert path.read_text() == "new"
    assert os.listdir(tmp_path) == ["state.json"]


def test_failed_write_keeps_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    path.write_text("old")

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr("nfc_player.state.os.replace", fail)
    with pytest.raises(OSError):
        write_atomically(path, "new")
    assert path.read_text() == "old"
    assert os.listdir(tmp_path) == ["state.json"]


def test_unwritable_store_keeps_the_position_in_memory(tmp_path, caplog):
    store = PositionStore(tmp_path / "missing-dir" / "state.json")
    store.put("04AA", POSITION)
    assert store.get("04AA") == POSITION
    assert "could not write" in caplog.text


def test_ended_flag_round_trips_and_is_only_written_when_set(tmp_path):
    path = tmp_path / "state.json"
    store = PositionStore(path)
    store.put("04AA", POSITION)
    store.put("04BB", CardPosition("abs://audiobook/7", 0, 0.0, 1.0, ended=True))
    entries = json.loads(path.read_text())["positions"]
    assert "ended" not in entries["04AA"] and entries["04BB"]["ended"] is True
    assert PositionStore(path).get("04BB").ended
    assert not PositionStore(path).get("04AA").ended


def test_version_1_file_without_ended_still_loads(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(
        '{"version": 1, "positions": {"04AA": {"uri": "library://playlist/12", '
        '"index": 3, "elapsed": 61.5, "played_at": 1800000000.0}}}'
    )
    assert PositionStore(path).get("04AA") == POSITION
