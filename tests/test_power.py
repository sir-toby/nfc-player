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


def test_an_unwritable_data_directory_still_switches(tmp_path, caplog):
    power = Power(tmp_path / "missing" / "switched-off", lambda _: None)
    power.switch(False)
    assert not power.on
    assert "a restart forgets the switch" in caplog.text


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
