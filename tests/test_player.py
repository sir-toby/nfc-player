from nfc_player.cards import Card
from nfc_player.music import NotConnectedError
from nfc_player.player import Controller
from nfc_player.reader import CardOff, CardOn, ReaderStatus

ELEPHANT = Card("04AA", "playlist", "library://playlist/12", "Kinderlieder")
BOOK = Card("04BB", "audiobook", "abs://audiobook/7", "Grüffelo")


class FakeCards:
    def __init__(self, *cards: Card) -> None:
        self._cards = {card.uid: card for card in cards}

    def get(self, uid: str) -> Card | None:
        return self._cards.get(uid)


class FakeMusic:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.fail = False

    async def play(self, uri: str) -> None:
        if self.fail:
            raise NotConnectedError("not connected")
        self.calls.append(("play", uri))

    async def stop(self) -> None:
        self.calls.append(("stop",))


async def test_card_on_plays_and_card_off_stops():
    music = FakeMusic()
    controller = Controller(FakeCards(ELEPHANT), music)
    await controller.handle(CardOn("04AA"))
    await controller.handle(CardOff("04AA"))
    assert music.calls == [("play", "library://playlist/12"), ("stop",)]
    assert controller.current is None


async def test_unknown_card_starts_nothing_and_is_remembered():
    music = FakeMusic()
    controller = Controller(FakeCards(ELEPHANT), music)
    await controller.handle(CardOn("04FF"))
    assert controller.last_unknown_uid == "04FF"
    await controller.handle(CardOff("04FF"))
    assert music.calls == []
    assert controller.last_unknown_uid is None


async def test_swap_plays_the_new_card_and_the_old_removal_does_not_stop_it():
    music = FakeMusic()
    controller = Controller(FakeCards(ELEPHANT, BOOK), music)
    await controller.handle(CardOn("04AA"))
    await controller.handle(CardOn("04BB"))
    await controller.handle(CardOff("04AA"))  # late removal of the first card
    assert music.calls == [("play", "library://playlist/12"), ("play", "abs://audiobook/7")]
    assert controller.current == BOOK


async def test_music_failure_is_logged_not_raised(caplog):
    music = FakeMusic()
    music.fail = True
    controller = Controller(FakeCards(ELEPHANT), music)
    await controller.handle(CardOn("04AA"))
    assert "not connected" in caplog.text
    await controller.handle(ReaderStatus(False))  # still handling events afterwards
