"""Entry point: reader thread + MA queue updates -> event queue -> controller -> MA."""

import asyncio
import contextlib
import logging
import signal
import sys

import aiohttp
from aiohttp import web

from .buttons import Buttons
from .config import ConfigError, load_settings
from .health import TokenExpiry, create_app
from .linkpage import OnReader, add_link_page
from .music import MusicAssistant, QueueChanged
from .player import Controller
from .power import ActionsWhileOn, Power, PowerChanged
from .reader import Event, Reader
from .state import PositionStore
from .tags import TagStore
from .voice import VoiceFiles

log = logging.getLogger("nfc_player")


async def warn_token_daily(token: TokenExpiry) -> None:
    while True:
        token.warn_if_expiring()
        await asyncio.sleep(86400)


async def run() -> None:
    settings = load_settings()
    loop = asyncio.get_running_loop()
    # Tag events and MA queue updates share one queue, so the controller sees them in order.
    events: asyncio.Queue[Event | QueueChanged | PowerChanged] = asyncio.Queue()

    music = MusicAssistant(
        settings.ma_url,
        settings.ma_token,
        settings.ma_player_id,
        on_queue_change=events.put_nowait,
    )
    tags = TagStore(settings.tags_file)  # one instance: a link is seen by the next tag at once
    power = Power(settings.off_marker, events.put_nowait)
    controller = Controller(
        tags,
        music,
        PositionStore(settings.state_file),
        debounce=settings.tag_remove_debounce_seconds,
        resume_window=settings.resume_window_minutes * 60,
        repeat_types=settings.repeat_types,
        is_on=lambda: power.on,
    )
    on_reader = OnReader()

    def received(event: Event) -> None:
        # Fed here, not in the consumer: that one waits for MA, the link page must not.
        on_reader.handle(event)
        events.put_nowait(event)

    def from_reader_thread(event: Event) -> None:
        loop.call_soon_threadsafe(received, event)

    reader = Reader(from_reader_thread)
    buttons = (
        Buttons(settings.buttons, settings.button_codes, ActionsWhileOn(music, power))
        if settings.buttons
        else None
    )

    # No access log: the Docker healthcheck alone would write a line every 30 s to the SD card.
    token = TokenExpiry(settings.ma_token)
    app = create_app(
        music.down_for,
        lambda: reader.present,
        token.days_left,
        lambda: None if buttons is None else buttons.present,
    )
    voice = VoiceFiles(settings.data_dir, settings.voice_base_url)
    add_link_page(app, tags, music, on_reader, lambda: reader.present, power, voice)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", settings.http_port).start()

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    async with aiohttp.ClientSession() as session:
        ma_task = asyncio.create_task(music.run(session))
        warn_task = asyncio.create_task(warn_token_daily(token))
        tasks = [ma_task, warn_task]
        if buttons is not None:
            # Straight to MA, not through the event queue: a press needs no tag and no lock.
            tasks.append(asyncio.create_task(buttons.run()))
        reader.start()
        log.info("nfc-player running, target player %s", settings.ma_player_id)
        if not power.on:
            log.info("reader and buttons are switched off on the link page")
        if buttons is None:
            log.info("NFC_PLAYER_BUTTONS not set: no buttons")
        if not voice.enabled:
            log.info("VOICE_BASE_URL not set: voice messages are off")

        async def consume() -> None:
            # A tag already on the reader is reported at once, before MA is connected; held
            # back here, its event plays (or adopts) as soon as the connection is up.
            while True:
                event = await events.get()
                await music.wait_connected()
                await controller.handle(event)

        consumer = asyncio.create_task(consume())
        await stop.wait()
        log.info("shutting down")
        reader.stop()
        consumer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await consumer
        await controller.shutdown()  # needs MA, so before the connection goes
        for task in tasks:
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
