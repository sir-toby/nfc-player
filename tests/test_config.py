from pathlib import Path

import pytest

from nfc_player.config import ConfigError, load_settings

REQUIRED = {"MA_URL": "ws://ma:8095/ws", "MA_TOKEN": "t", "MA_PLAYER_ID": "pi4"}


def test_defaults():
    settings = load_settings(REQUIRED)
    assert settings.resume_window_minutes == 30
    assert settings.tag_remove_debounce_seconds == 2
    assert settings.state_file == Path("/data/state.json")
    assert settings.on_end == {
        "playlist": "repeat",
        "album": "stop",
        "track": "stop",
        "audiobook": "stop",
    }
    assert settings.repeat_types == {"playlist"}


def test_resume_and_debounce_from_env():
    env = REQUIRED | {
        "RESUME_WINDOW_MINUTES": "45",
        "TAG_REMOVE_DEBOUNCE_SECONDS": "1.5",
        "NFC_PLAYER_DATA": "/srv",
    }
    settings = load_settings(env)
    assert settings.resume_window_minutes == 45
    assert settings.tag_remove_debounce_seconds == 1.5
    assert settings.state_file == Path("/srv/state.json")


@pytest.mark.parametrize("value", ["two", "-1"])
def test_bad_numbers_are_config_errors(value):
    with pytest.raises(ConfigError, match="TAG_REMOVE_DEBOUNCE_SECONDS"):
        load_settings(REQUIRED | {"TAG_REMOVE_DEBOUNCE_SECONDS": value})


def test_ma_url_is_required():
    env = {k: v for k, v in REQUIRED.items() if k != "MA_URL"}
    with pytest.raises(ConfigError, match="MA_URL"):
        load_settings(env)


def test_on_end_from_env():
    env = REQUIRED | {"ON_END_PLAYLIST": "stop", "ON_END_AUDIOBOOK": " Repeat "}
    assert load_settings(env).repeat_types == {"audiobook"}


def test_bad_on_end_is_a_config_error():
    with pytest.raises(ConfigError, match="ON_END_ALBUM"):
        load_settings(REQUIRED | {"ON_END_ALBUM": "loop"})


def test_voice_repeats_with_tracks():
    assert "voice" not in load_settings(REQUIRED).repeat_types
    assert load_settings(REQUIRED | {"ON_END_TRACK": "repeat"}).repeat_types >= {"track", "voice"}


def test_voice_base_url_is_optional_and_loses_its_trailing_slash():
    assert load_settings(REQUIRED).voice_base_url is None
    env = REQUIRED | {"VOICE_BASE_URL": " http://box.lan:8080/ "}
    assert load_settings(env).voice_base_url == "http://box.lan:8080"


@pytest.mark.parametrize("value", ["box:8080", "ftp://box", "http://", "http://box/?a=1"])
def test_bad_voice_base_url_is_a_config_error(value):
    with pytest.raises(ConfigError, match="VOICE_BASE_URL"):
        load_settings(REQUIRED | {"VOICE_BASE_URL": value})


def test_buttons_are_off_by_default_with_the_encoders_codes():
    settings = load_settings(REQUIRED)
    assert settings.buttons is None
    assert settings.button_codes == {288: "prev", 289: "next", 290: "vol_down", 291: "vol_up"}


def test_buttons_from_env():
    path = "/dev/input/by-id/usb-Encoder-event-joystick"
    env = REQUIRED | {
        "NFC_PLAYER_BUTTONS": f" {path} ",
        "BUTTON_VOL_UP": "288",
        "BUTTON_PREV": "291",
        "BUTTON_NEXT": " 300 ",
    }
    settings = load_settings(env)
    assert settings.buttons == path
    assert settings.button_codes == {291: "prev", 300: "next", 290: "vol_down", 288: "vol_up"}


@pytest.mark.parametrize("value", ["BTN_TOP", "28.5", "0", "-1", "768"])
def test_bad_button_code_is_a_config_error(value):
    with pytest.raises(ConfigError, match="BUTTON_NEXT"):
        load_settings(REQUIRED | {"BUTTON_NEXT": value})


def test_two_buttons_on_one_code_is_a_config_error():
    # BUTTON_VOL_UP keeps its default 291.
    with pytest.raises(ConfigError, match="BUTTON_VOL_UP and BUTTON_NEXT are both 291"):
        load_settings(REQUIRED | {"BUTTON_NEXT": "291"})
