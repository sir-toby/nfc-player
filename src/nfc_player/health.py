"""GET /health: 200 while the loop answers and MA is connected or down < 2 min, else 503.

A missing reader or buttons and an expiring token show in the JSON, not in the status code: none
is a container failure (README.md#health).
"""

import base64
import json
import logging
import math
import time
from collections.abc import Callable

from aiohttp import web

log = logging.getLogger(__name__)

MA_GRACE_SECONDS = 120.0
TOKEN_WARN_DAYS = 30


def token_expiry(token: str) -> float | None:
    """The `exp` claim of a JWT as a Unix time, or None if the token has none.

    Read without the signing secret: the payload is plain base64. MA checks the signature, here
    only the date matters.
    """
    try:
        part = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        exp = payload["exp"]
    except (IndexError, ValueError, KeyError, TypeError):  # ValueError covers bad base64/JSON
        return None
    if isinstance(exp, bool) or not isinstance(exp, int | float):
        return None
    return float(exp)


class TokenExpiry:
    """Days until MA_TOKEN expires, from its `exp` claim; None when the token carries none."""

    def __init__(self, token: str, clock: Callable[[], float] = time.time) -> None:
        self._exp = token_expiry(token)
        self._clock = clock
        if self._exp is None:
            log.info("MA_TOKEN carries no expiry date; token_days_left stays null")

    def days_left(self) -> int | None:
        if self._exp is None:
            return None
        return math.floor((self._exp - self._clock()) / 86400)

    def warn_if_expiring(self) -> None:
        days = self.days_left()
        if days is not None and days < TOKEN_WARN_DAYS:
            log.warning(
                "MA_TOKEN expires in %d days: create a new long-lived token in MA "
                "(Settings > Profile) and replace it in .env",
                days,
            )


def create_app(
    ma_down_for: Callable[[], float],
    reader_present: Callable[[], bool],
    token_days_left: Callable[[], int | None],
    buttons_present: Callable[[], bool | None] = lambda: None,
) -> web.Application:
    async def health(_: web.Request) -> web.Response:
        down_for = ma_down_for()
        body = {
            "ma": down_for == 0.0,
            "reader": reader_present(),
            "buttons": buttons_present(),  # None: no buttons configured
            "token_days_left": token_days_left(),
        }
        status = 200 if down_for < MA_GRACE_SECONDS else 503
        return web.json_response(body, status=status)

    app = web.Application()
    app.router.add_get("/health", health)
    return app
