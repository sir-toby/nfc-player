import os

import pytest

from nfc_player.power import ActionsWhileOn, Power, PowerChanged


class RecordingActions:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    async def volume_step(self, up: bool) -> None:
        self.calls.append(("volume", up))

    async def skip(self, forward: bool) -> None:
        self.calls.append(("skip", forward))


@pytest.fixture
def marker(tmp_path):
    return tmp_path / "switched-off"


def test_a_new_box_is_on(marker):
    assert Power(marker, lambda _: None).on


def test_the_switch_survives_a_restart(marker):
    Power(marker, lambda _: None).switch(False)
    restarted = Power(marker, lambda _: None)
    assert not restarted.on
    restarted.switch(True)
    assert Power(marker, lambda _: None).on


def test_only_a_change_is_reported(marker):
    events = []
    power = Power(marker, events.append)
    for on in (True, False, False, True):
        power.switch(on)
    assert events == [PowerChanged(False), PowerChanged(True)]


def test_a_switch_that_cannot_be_stored_changes_nothing(tmp_path):
    events = []
    power = Power(tmp_path / "missing" / "switched-off", events.append)
    with pytest.raises(OSError):
        power.switch(False)
    assert power.on and events == []


async def test_presses_reach_the_music_only_while_on(marker):
    actions = RecordingActions()
    power = Power(marker, lambda _: None)
    buttons = ActionsWhileOn(actions, power)
    power.switch(False)
    await buttons.volume_step(True)
    await buttons.skip(True)
    assert actions.calls == []
    power.switch(True)
    await buttons.volume_step(True)
    await buttons.skip(False)
    assert actions.calls == [("volume", True), ("skip", False)]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("on", [True, False])
def test_a_marker_that_cannot_be_synced_is_undone(tmp_path, on):
    marker = tmp_path / "data" / "switched-off"
    marker.parent.mkdir()
    power = Power(marker, lambda _: None)
    if on:
        power.switch(False)
    marker.parent.chmod(0o300)
    try:
        with pytest.raises(PermissionError):
            power.switch(on)
    finally:
        marker.parent.chmod(0o700)
    assert power.on is not on
    assert Power(marker, lambda _: None).on is not on
