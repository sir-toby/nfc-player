import base64
import json
import logging

import pytest
from aiohttp.test_utils import TestClient, TestServer

from nfc_player.health import TokenExpiry, create_app, token_expiry

DAY = 86400
NOW = 1_800_000_000.0


class FakeClock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt(payload: object) -> str:
    """JWT-shaped string with a fake signature: only the payload is read."""
    header = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    return f"{header}.{b64(json.dumps(payload).encode())}.not-a-signature"


@pytest.mark.parametrize(
    ("down_for", "reader", "buttons", "days", "status", "ma"),
    [
        (0.0, True, True, 300, 200, True),
        (60.0, False, False, None, 200, False),  # buttons configured, device missing
        (121.0, True, None, 3, 503, False),  # no buttons configured
    ],
)
async def test_health(down_for, reader, buttons, days, status, ma):
    app = create_app(lambda: down_for, lambda: reader, lambda: days, lambda: buttons)
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/health")
        assert response.status == status
        assert await response.json() == {
            "ma": ma,
            "reader": reader,
            "buttons": buttons,
            "token_days_left": days,
        }


def test_expiry_is_read_from_the_payload():
    # Three name lengths: JWTs drop the base64 padding, every remainder must decode.
    for name in ("a", "ab", "abc"):
        assert token_expiry(jwt({"sub": name, "exp": int(NOW)})) == NOW


@pytest.mark.parametrize(
    "token",
    [
        "",
        "opaque-legacy-token",
        "a.b.c",  # payload is not base64 JSON
        "a.%%%.c",
        f"x.{b64(b'[1, 2]')}.y",  # JSON, but not an object
        jwt({"sub": "u"}),  # no exp
        jwt({"exp": "2027-01-01"}),
        jwt({"exp": True}),
    ],
)
def test_token_without_a_readable_expiry_gives_none(token):
    assert token_expiry(token) is None
    assert TokenExpiry(token, FakeClock()).days_left() is None


@pytest.mark.parametrize(
    ("exp", "days"),
    [
        (NOW + 365 * DAY, 365),
        (NOW + 30 * DAY - 1, 29),  # rounds down: 29 days and 23:59:59 left
        (NOW + 1, 0),
        (NOW - 1, -1),  # expired: stays negative, so a monitor keeps alerting
    ],
)
def test_days_left(exp, days):
    assert TokenExpiry(jwt({"exp": exp}), FakeClock()).days_left() == days


def test_days_left_follows_the_clock():
    clock = FakeClock()
    token = TokenExpiry(jwt({"exp": NOW + 40 * DAY}), clock)
    clock.now += 11 * DAY
    assert token.days_left() == 29


def test_warning_below_30_days_without_the_token(caplog):
    secret = jwt({"exp": NOW + 29 * DAY, "sub": "user"})
    with caplog.at_level(logging.WARNING):
        TokenExpiry(secret, FakeClock()).warn_if_expiring()
    assert "MA_TOKEN expires in 29 days" in caplog.text
    assert secret not in caplog.text
    assert secret.split(".")[1] not in caplog.text


@pytest.mark.parametrize("token", [jwt({"exp": NOW + 30 * DAY}), "opaque"])
def test_no_warning_from_30_days_or_unknown(caplog, token):
    with caplog.at_level(logging.WARNING):
        TokenExpiry(token, FakeClock()).warn_if_expiring()
    assert caplog.text == ""
