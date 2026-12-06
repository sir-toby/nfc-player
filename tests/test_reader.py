from dataclasses import dataclass

import pytest

from nfc_player.reader import (
    READ_PICC_BEHAVIOUR,
    WRITE_PICC_BEHAVIOUR,
    CardOff,
    CardOn,
    CardTracker,
    ReaderError,
    ReaderStatus,
    ReaderTracker,
    switch_buzzer_off,
    uid_from_response,
)


@dataclass(frozen=True)
class FakeCard:
    reader: str
    uid: str


def test_uid_from_response():
    data = [0x04, 0xA1, 0xB2, 0xC3, 0xD4, 0xE5, 0x80]
    assert uid_from_response(data, 0x90, 0x00) == "04A1B2C3D4E580"


def test_uid_from_failed_response():
    with pytest.raises(ReaderError, match="6300"):
        uid_from_response([], 0x63, 0x00)


def test_card_on_and_off_carry_the_uid():
    events = []
    tracker = CardTracker(lambda card: card.uid, events.append)
    card = FakeCard("ACR1252 PICC", "04AA")
    tracker.update([card], [])
    tracker.update([], [card])
    assert events == [CardOn("04AA"), CardOff("04AA")]


def test_swap_in_one_poll_is_off_then_on():
    events = []
    tracker = CardTracker(lambda card: card.uid, events.append)
    first, second = FakeCard("PICC", "04AA"), FakeCard("PICC", "04BB")
    tracker.update([first], [])
    # pyscard compares (reader, ATR); both NTAGs look alike, the tracker must use the stored UID.
    tracker.update([second], [first])
    assert events == [CardOn("04AA"), CardOff("04AA"), CardOn("04BB")]


def test_unreadable_card_is_skipped_and_its_removal_ignored():
    events = []

    def read_uid(card):
        raise ReaderError("card left too early")

    tracker = CardTracker(read_uid, events.append)
    card = FakeCard("PICC", "04AA")
    tracker.update([card], [])
    tracker.update([], [card])
    assert events == []


def test_reader_tracker_reports_presence_and_switches_buzzer_off():
    events, buzzer_off = [], []
    tracker = ReaderTracker(buzzer_off.append, events.append)

    tracker.update(["ACR1252 PICC", "ACR1252 SAM"], [])
    assert tracker.present
    assert buzzer_off == ["ACR1252 PICC", "ACR1252 SAM"]

    tracker.update([], ["ACR1252 PICC", "ACR1252 SAM"])
    tracker.update(["ACR1252 PICC"], [])  # replug: buzzer off again
    assert buzzer_off[-1] == "ACR1252 PICC"
    assert events == [ReaderStatus(True), ReaderStatus(False), ReaderStatus(True)]


def test_buzzer_failure_does_not_break_the_tracker():
    def fail(reader):
        raise ReaderError("SAM slot refuses escape commands")

    events = []
    tracker = ReaderTracker(fail, events.append)
    tracker.update(["ACR1252 SAM"], [])
    assert events == [ReaderStatus(True)]


def test_switch_buzzer_off_clears_only_the_buzzer_bit():
    sent = []

    def control(command):
        sent.append(command)
        return [0xE1, 0x00, 0x00, 0x00, 0x01, 0x8F] if command == READ_PICC_BEHAVIOUR else []

    assert switch_buzzer_off(control) is True
    assert sent == [READ_PICC_BEHAVIOUR, [*WRITE_PICC_BEHAVIOUR, 0x87]]


def test_switch_buzzer_off_skips_the_write_when_already_off():
    sent = []

    def control(command):
        sent.append(command)
        return [0xE1, 0x00, 0x00, 0x00, 0x01, 0x87]

    assert switch_buzzer_off(control) is False
    assert sent == [READ_PICC_BEHAVIOUR]


def test_switch_buzzer_off_rejects_unexpected_answer():
    with pytest.raises(ReaderError):
        switch_buzzer_off(lambda command: [0x63, 0x00])
