"""GET /health: 200 while the loop answers and MA is connected or down < 2 min, else 503.

A missing reader shows in the JSON, not in the status code: a pulled cable is not a container
failure (stack README, Health).
"""

from collections.abc import Callable

from aiohttp import web

MA_GRACE_SECONDS = 120.0


def create_app(
    ma_down_for: Callable[[], float], reader_present: Callable[[], bool]
) -> web.Application:
    async def health(_: web.Request) -> web.Response:
        down_for = ma_down_for()
        body = {"ma": down_for == 0.0, "reader": reader_present()}
        status = 200 if down_for < MA_GRACE_SECONDS else 503
        return web.json_response(body, status=status)

    app = web.Application()
    app.router.add_get("/health", health)
    return app
