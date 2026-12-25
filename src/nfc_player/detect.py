"""What "Figur verknüpfen" would link: the target queue's state -> one tag's content, or a refusal.

The rule (README.md#link-page), read from MA server 2.10.5, where `PlayerQueue.sources` carries
only container items (album, playlist, ...), never a single track or audiobook:

- dynamic queue (dynamic playlist, provider station): refused, there is no fixed content
- empty queue: refused
- exactly one playlist/album source: that, with a warning if items were added on top
- no source and one item: that track, audiobook or radio station
- anything else (several sources, several loose items): refused, save it as a playlist first;
  while a track plays, the reason says how to play just that track

Verified 8/8 against a running MA (2.10.15) on 2026-12-07; `raw()` is what that check reads,
and `detect` is a pure function on a snapshot, so the rule can change without touching the MA
or HTTP code.
"""

import logging
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from music_assistant_models.media_items import ItemMapping
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

log = logging.getLogger(__name__)

CONTAINER_TYPES = frozenset({"playlist", "album"})
SINGLE_TYPES = frozenset({"track", "audiobook", "radio"})
# Items fetched to tell a container's own items from ones added on top. The client caches
# only the item count, so this is one extra request per poll while a container plays.
ORIGIN_SAMPLE = 500


@dataclass(frozen=True)
class Ref:
    """A media item or mapping as far as the rule needs it."""

    media_type: str
    uri: str | None
    name: str


@dataclass(frozen=True)
class QueueSnapshot:
    sources: tuple[Ref, ...]
    items: int
    current: Ref | None
    is_dynamic: bool
    # Container uri each fetched item came from (None: no origin reported); None: not fetched.
    origins: tuple[str | None, ...] | None = None
    # Only shown in the raw view, to help check the rule.
    state: str = ""
    current_index: int | None = None
    current_origin: Ref | None = None
    # Chapters in the current item's metadata (audiobook skips, #8); None: it reports none.
    current_chapters: int | None = None
    autoplay_enabled: bool = False
    smart_shuffle_active: bool = False

    def raw(self) -> dict[str, Any]:
        raw = asdict(self)
        origins = raw.pop("origins")
        if origins is not None:
            counts: dict[str, int] = {}
            for uri in origins:
                key = uri or "(none)"
                counts[key] = counts.get(key, 0) + 1
            raw["items_fetched"] = len(origins)
            raw["item_origins"] = counts
        return raw


@dataclass(frozen=True)
class Linkable:
    type: str
    uri: str
    name: str
    warning: str | None = None


@dataclass(frozen=True)
class Refused:
    reason: str


Detection = Linkable | Refused

# User-facing texts (German: the link page shows them as they are).
_PLAY_INSTEAD = "eine Playlist, ein Album, einen Titel, ein Hörbuch oder einen Radiosender"
NOT_CONNECTED = "Gerade keine Verbindung zu Music Assistant. Versuche es gleich noch einmal."
EMPTY = f"Auf dem Player der Box läuft nichts. Starte in der Music-Assistant-App {_PLAY_INSTEAD}."
DYNAMIC = (
    "Das ist ein endloser Mix (dynamische Playlist oder Sender) ohne festen Inhalt für eine "
    f"Figur. Spiele stattdessen {_PLAY_INSTEAD}."
)
SEVERAL = (
    "Diese Warteschlange ist aus mehreren Quellen oder einzelnen Titeln zusammengestellt "
    "({items} Einträge). Speichere sie in Music Assistant als Playlist und spiele dann diese "
    "Playlist."
)
# SEVERAL while a track plays: most often one track started with "play" (MA appends it to the
# old queue) instead of "play now, replace the queue".
SINGLE_TRACK = (
    "Nur dieser Titel? Tippe in Music Assistant beim Titel auf ⋮ → „Jetzt spielen (Warteschlange "
    "ersetzen)“. Eine ganze Sammlung speicherst du vorher als Playlist."
)
UNSUPPORTED = "„{media_type}“ lässt sich nicht verknüpfen. Spiele " + _PLAY_INSTEAD + "."
NO_CURRENT = "Music Assistant hat noch nicht gemeldet, was läuft. Versuche es gleich noch einmal."
# Container type -> (dative "this ...", nominative "the ...") for the added-on-top warning.
_CONTAINER_WORDS = {
    "playlist": ("dieser Playlist", "die Playlist"),
    "album": ("diesem Album", "das Album"),
}


def detect(queue: QueueSnapshot | None) -> Detection:
    if queue is None:
        return Refused(EMPTY)
    if queue.is_dynamic:
        return Refused(DYNAMIC)
    if queue.items == 0:
        return Refused(EMPTY)
    if len(queue.sources) > 1:
        return _several(queue)
    if queue.sources:
        source = queue.sources[0]
        if source.media_type in CONTAINER_TYPES and source.uri:
            return Linkable(
                source.media_type, source.uri, source.name, _added_on_top(queue, source)
            )
        if source.media_type not in SINGLE_TYPES:
            return Refused(UNSUPPORTED.format(media_type=source.media_type))
        if queue.items > 1:
            return _several(queue)
        return _single(source)
    if queue.items > 1:
        return _several(queue)
    if queue.current is None:
        return Refused(NO_CURRENT)
    return _single(queue.current)


def _several(queue: QueueSnapshot) -> Refused:
    if queue.current is not None and queue.current.media_type == "track":
        return Refused(SINGLE_TRACK)
    return Refused(SEVERAL.format(items=queue.items))


def _single(item: Ref) -> Detection:
    if item.media_type not in SINGLE_TYPES:
        return Refused(UNSUPPORTED.format(media_type=item.media_type))
    if not item.uri:
        return Refused(NO_CURRENT)
    return Linkable(item.media_type, item.uri, item.name)


def _added_on_top(queue: QueueSnapshot, source: Ref) -> str | None:
    """Warn when items in the queue did not come from the source.

    Judged from the items' origins. If no item reports an origin (older servers), it can't be
    told, so no warning; the raw view shows that.
    """
    if not queue.origins or all(uri is None for uri in queue.origins):
        return None
    added = sum(1 for uri in queue.origins if uri != source.uri)
    if not added:
        return None
    this, the = _CONTAINER_WORDS.get(source.media_type, (source.media_type, source.media_type))
    entries = "1 Eintrag wurde" if added == 1 else f"{added} Einträge wurden"
    return f"{entries} zusätzlich zu {this} eingereiht. Verknüpft wird nur {the}."


# Reading the snapshot from the MA client's models (PlayerQueue, QueueItem, ItemMapping)


class QueueSource(Protocol):
    def cached_queue(self) -> "PlayerQueue | None": ...
    async def fetch_queue_items(self, limit: int) -> "list[QueueItem]": ...


async def read_queue(music: QueueSource) -> QueueSnapshot | None:
    """The target queue now; None if MA has no queue for the player.

    Raises NotConnectedError while MA is down.
    """
    queue = music.cached_queue()
    if queue is None:
        return None
    origins = None
    if not queue.is_dynamic and len(queue.sources) == 1 and queue.items > 1:
        try:
            items = await music.fetch_queue_items(ORIGIN_SAMPLE)
        except Exception as err:  # noqa: BLE001 - without origins there is just no warning
            log.debug("could not fetch the queue items: %s", err)  # polled every second
        else:
            origins = tuple(_origin_uri(item) for item in items)
    return snapshot(queue, origins)


def snapshot(queue: "PlayerQueue", origins: tuple[str | None, ...] | None = None) -> QueueSnapshot:
    item = queue.current_item
    current = current_origin = chapters = None
    if item is not None:
        media = item.media_item
        current = Ref(
            str(item.media_type),
            media.uri if media is not None else None,
            media.name if media is not None else item.name,
        )
        if item.origin is not None and item.origin.container is not None:
            current_origin = _ref(item.origin.container)
        # An `ItemMapping` media item carries no metadata.
        metadata = getattr(media, "metadata", None)
        chapters = len(getattr(metadata, "chapters", None) or []) or None
    return QueueSnapshot(
        sources=tuple(_ref(source) for source in queue.sources),
        items=queue.items,
        current=current,
        is_dynamic=queue.is_dynamic,
        origins=origins,
        state=str(queue.state),
        current_index=queue.current_index,
        current_origin=current_origin,
        current_chapters=chapters,
        autoplay_enabled=queue.autoplay_enabled,
        smart_shuffle_active=queue.smart_shuffle_active,
    )


def _ref(mapping: "ItemMapping") -> Ref:
    return Ref(str(mapping.media_type), mapping.uri, mapping.name)


def _origin_uri(item: "QueueItem") -> str | None:
    origin = item.origin
    if origin is None or origin.container is None:
        return None
    return origin.container.uri
