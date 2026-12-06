from pathlib import Path

import pytest

from nfc_player.config import ConfigError, load_settings

REQUIRED = {"MA_TOKEN": "t", "MA_PLAYER_ID": "pi4"}


def test_defaults():
    settings = load_settings(REQUIRED)
    assert settings.resume_window_minutes == 30
    assert settings.card_remove_debounce_seconds == 2
    assert settings.state_file == Path("/data/state.json")


def test_resume_and_debounce_from_env():
    env = REQUIRED | {
        "RESUME_WINDOW_MINUTES": "45",
        "CARD_REMOVE_DEBOUNCE_SECONDS": "1.5",
        "NFC_PLAYER_DATA": "/srv",
    }
    settings = load_settings(env)
    assert settings.resume_window_minutes == 45
    assert settings.card_remove_debounce_seconds == 1.5
    assert settings.state_file == Path("/srv/state.json")


@pytest.mark.parametrize("value", ["two", "-1"])
def test_bad_numbers_are_config_errors(value):
    with pytest.raises(ConfigError, match="CARD_REMOVE_DEBOUNCE_SECONDS"):
        load_settings(REQUIRED | {"CARD_REMOVE_DEBOUNCE_SECONDS": value})
