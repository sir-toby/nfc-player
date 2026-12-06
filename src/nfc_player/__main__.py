"""Entry point: reader thread -> event queue -> controller -> Music Assistant."""

import asyncio
import contextlib
import logging
import signal
import sys

import aiohttp
from aiohttp import web

from .cards import CardStore
from .config import ConfigError, load_settings
from .health import create_app
from .music import MusicAssistant
from .player import Controller
from .reader import Event, Reader
from .state import PositionStore

log = logging.getLogger("nfc_player")


async def run() -> None:
    settings = load_settings()
    loop = asyncio.get_running_loop()
    events: asyncio.Queue[Event] = asyncio.Queue()

    music = MusicAssistant(settings.ma_url, settings.ma_token, settings.ma_player_id)
    controller = Controller(
        CardStore(settings.cards_file),
        music,
        PositionStore(settings.state_file),
        debounce=settings.card_remove_debounce_seconds,
        resume_window=settings.resume_window_minutes * 60,
    )
    reader = Reader(lambda event: loop.call_soon_threadsafe(events.put_nowait, event))

    # No access log: the Docker healthcheck alone would write a line every 30 s to the SD card.
    runner = web.AppRunner(create_app(music.down_for, lambda: reader.present), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", settings.http_port).start()

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async with aiohttp.ClientSession() as session:
        ma_task = asyncio.create_task(music.run(session))
        reader.start()
        log.info("nfc-player running, target player %s", settings.ma_player_id)

        async def consume() -> None:
            while True:
                await controller.handle(await events.get())

        consumer = asyncio.create_task(consume())
        await stop.wait()
        log.info("shutting down")
        reader.stop()
        for task in (consumer, ma_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    await runner.cleanup()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        settings = load_settings()
    except ConfigError as err:
        log.error("configuration: %s", err)
        sys.exit(2)
    logging.getLogger().setLevel(settings.log_level)
    asyncio.run(run())


if __name__ == "__main__":
    main()
