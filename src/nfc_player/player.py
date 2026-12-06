"""What a card on or off the reader does. Tracer version: no debounce, no resume yet."""

import logging
from typing import Protocol

from .cards import Card
from .reader import CardOff, CardOn, Event, ReaderStatus

log = logging.getLogger(__name__)


class Cards(Protocol):
    def get(self, uid: str) -> Card | None: ...


class Music(Protocol):
    async def play(self, uri: str) -> None: ...
    async def stop(self) -> None: ...


class Controller:
    def __init__(self, cards: Cards, music: Music) -> None:
        self._cards = cards
        self._music = music
        self.current: Card | None = None
        self.last_unknown_uid: str | None = None

    async def handle(self, event: Event) -> None:
        try:
            match event:
                case CardOn(uid):
                    await self._card_on(uid)
                case CardOff(uid):
                    await self._card_off(uid)
                case ReaderStatus(present):
                    log.info("reader %s", "ready" if present else "gone")
        except Exception as err:  # noqa: BLE001 - one failed command must not stop the box
            log.error("%s failed: %s", event, err)

    async def _card_on(self, uid: str) -> None:
        card = self._cards.get(uid)
        if card is None:
            self.current, self.last_unknown_uid = None, uid
            log.warning("unknown card %s", uid)
            return
        self.current, self.last_unknown_uid = card, None
        log.info("card %s on: playing %s (%s)", uid, card.name, card.uri)
        await self._music.play(card.uri)

    async def _card_off(self, uid: str) -> None:
        if self.last_unknown_uid == uid:
            self.last_unknown_uid = None
        if self.current is None or self.current.uid != uid:
            return
        log.info("card %s off: stopping %s", uid, self.current.name)
        self.current = None
        await self._music.stop()
