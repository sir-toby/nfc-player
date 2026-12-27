"""The link page on the HTTP port: link the tag on the reader to what the MA queue holds.

- `GET /`: the page; it polls `GET /api/state` about once a second.
- `GET /api/state`: the tag on the reader, what would be linked, a raw view of the queue fields
  the rule reads (to check it against a running MA), and the linked tags.
- `POST /api/link`, `/api/rename`, `/api/remove`: JSON in, JSON out.
- `POST /api/voice`: a voice message (multipart) for a tag; `GET /voice/<file>` serves it to MA
  and to the page's preview. Only with `VOICE_BASE_URL` set.

No login and no playback control. The link is decided again on the server at submit time from
the reader and the queue; the client only names the UID it saw, which must still be on the box.
"""

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any, Protocol
from urllib.parse import urlsplit

from aiohttp import BodyPartReader, web

from .detect import (
    NOT_CONNECTED,
    Detection,
    Linkable,
    QueueSnapshot,
    QueueSource,
    Refused,
    detect,
    read_queue,
)
from .music import NotConnectedError
from .power import Power
from .reader import Event, ReaderStatus, TagOff, TagOn
from .tags import Tag, TagsError, TagStore, normalize_uid
from .voice import MAX_BYTES, MEDIA_TYPES, NotAudio, TooLarge, Upload, VoiceFiles, file_of

log = logging.getLogger(__name__)

UID_PATTERN = re.compile(r"[0-9A-F]{2,32}")
LABEL_MAX = 60
VOICE_NAME = "Sprachnachricht"  # the message name when the form gives none
FIELD_MAX = 1024  # bytes of a text field in the voice form
VOICE_OFF = "Sprachnachrichten sind nicht eingerichtet (VOICE_BASE_URL fehlt)."
TOO_LARGE = f"Die Datei ist zu groß (höchstens {MAX_BYTES // 2**20} MB)."
POWER_WRITE_FAILED = "Der Schalter konnte nicht gespeichert werden, es bleibt wie es war."
VOICE_WRITE_FAILED = "Die Sprachnachricht konnte nicht gespeichert werden."


class OnReader:
    """The tag on the reader now, fed the same events as the controller.

    Separate from the controller on purpose: the controller tracks what plays (a lifted tag
    stays current through the debounce), the page needs what lies on the box.
    """

    def __init__(self) -> None:
        self.uid: str | None = None

    def handle(self, event: Event) -> None:
        match event:
            case TagOn(uid):
                self.uid = normalize_uid(uid)
            case TagOff(uid) if self.uid == normalize_uid(uid):
                self.uid = None
            case ReaderStatus(False):
                self.uid = None


class LinkMusic(QueueSource, Protocol):
    @property
    def connected(self) -> bool: ...


class BadRequest(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


Handler = Callable[[web.Request, dict[str, Any]], Awaitable[dict[str, Any]]]


def add_link_page(
    app: web.Application,
    tags: TagStore,
    music: LinkMusic,
    on_reader: OnReader,
    reader_present: Callable[[], bool],
    power: Power,
    voice: VoiceFiles | None = None,
) -> None:
    """`voice=None` (or no base URL) leaves voice messages out; files already there are kept."""
    # One process, one loop: this lock is enough to serialize check-then-write.
    lock = asyncio.Lock()
    voice_on = voice is not None and voice.enabled

    async def current() -> tuple[QueueSnapshot | None, Detection]:
        if not music.connected:
            return None, Refused(NOT_CONNECTED)
        try:
            queue = await read_queue(music)
        except NotConnectedError:
            return None, Refused(NOT_CONNECTED)
        return queue, detect(queue)

    async def page(_: web.Request) -> web.Response:
        return web.Response(text=PAGE, content_type="text/html", headers=PAGE_HEADERS)

    async def state(_: web.Request) -> web.Response:
        queue, detection = await current()
        uid = on_reader.uid
        tag = tags.get(uid) if uid else None
        body = {
            "on": power.on,
            "ma_connected": music.connected,
            "voice": voice_on,
            "reader_present": reader_present(),
            "on_reader": None if uid is None else {"uid": uid, "tag": _tag(tag)},
            "detection": _detection(detection),
            "queue": None if queue is None else queue.raw(),
            "tags": [_tag(t) for t in tags.all()],
        }
        return web.json_response(scrub(body), headers=NO_STORE)

    async def link(_: web.Request, body: dict[str, Any]) -> dict[str, Any]:
        uid = _uid(body)
        label = _label(body, required=False)
        if on_reader.uid != uid:
            raise BadRequest(
                409, f"Figur {uid} liegt nicht (mehr) auf der Box. Lege sie noch einmal auf."
            )
        _queue, detection = await current()
        if isinstance(detection, Refused):
            raise BadRequest(409, detection.reason)
        tag = tags.link(uid, detection.type, detection.uri, detection.name, label)
        log.info("linked tag %s to %s (%s)", uid, tag.name, tag.uri)
        delete_orphans()  # it may have held a voice message
        return {"tag": _tag(tag), "warning": detection.warning}

    async def rename(_: web.Request, body: dict[str, Any]) -> dict[str, Any]:
        uid = _uid(body)
        try:
            tag = tags.rename(uid, _label(body, required=True) or "")
        except KeyError:
            raise BadRequest(404, f"Figur {uid} ist nicht verknüpft.") from None
        log.info("renamed tag %s to %r", uid, tag.label)
        return {"tag": _tag(tag)}

    async def remove(_: web.Request, body: dict[str, Any]) -> dict[str, Any]:
        uid = _uid(body)
        try:
            tags.remove(uid)
        except KeyError:
            raise BadRequest(404, f"Figur {uid} ist nicht verknüpft.") from None
        log.info("removed tag %s", uid)
        delete_orphans()
        return {"removed": uid}

    async def switch_power(_: web.Request, body: dict[str, Any]) -> dict[str, Any]:
        on = body.get("on")
        if not isinstance(on, bool):
            raise BadRequest(400, "„on“ muss true oder false sein.")
        try:
            power.switch(on)
        except OSError as err:
            log.error("could not store the on/off switch: %s", err)
            raise BadRequest(500, POWER_WRITE_FAILED) from None
        return {"on": power.on}

    def save_voice(fields: dict[str, str], upload: Upload) -> dict[str, Any]:
        """Flow 1: the tag is on the box, whatever it was. Flow 2: it already is a voice tag."""
        assert voice is not None
        uid = _uid(fields)
        name = _label(fields, required=False, key="name") or VOICE_NAME
        label = _label(fields, required=False)
        old = tags.read().get(uid)
        if on_reader.uid != uid and (old is None or old.type != "voice"):
            raise BadRequest(
                409,
                f"Figur {uid} liegt nicht (mehr) auf der Box. Lege sie auf, um ihr eine "
                "Sprachnachricht zu geben.",
            )
        try:
            file = upload.commit()
        except OSError as err:
            log.error("could not store a voice message: %s", err)
            raise BadRequest(500, VOICE_WRITE_FAILED) from None
        try:
            tag = tags.link(uid, "voice", voice.uri(file), name, label)
        except BaseException:
            voice.delete(file)
            raise
        log.info("linked tag %s to voice message %s (%d bytes)", uid, file, upload.size)
        delete_orphans()  # the message it replaces
        return {"tag": _tag(tag)}

    def delete_orphans(*, temp_files: bool = False) -> None:
        if voice is None:
            return
        try:
            uris = [tag.uri for tag in tags.read().values()]
        except (TagsError, OSError, ValueError) as err:
            log.warning("tags.yaml unreadable, keeping every voice file: %s", err)
            return
        voice.delete_orphans(uris, temp_files=temp_files)

    async def upload_voice(request: web.Request) -> web.Response:
        async def run() -> dict[str, Any]:
            _check_same_origin(request, "multipart/form-data")
            if not voice_on:
                raise BadRequest(409, VOICE_OFF)
            assert voice is not None
            if (request.content_length or 0) > MAX_BYTES + 64 * FIELD_MAX:
                raise BadRequest(413, TOO_LARGE)
            fields, upload = await _read_voice_form(request, voice)
            try:
                async with lock:
                    return save_voice(fields, upload)
            finally:
                upload.discard()  # nothing left after a commit

        return await answer(run)

    async def voice_file(request: web.Request) -> web.StreamResponse:
        path = voice.path(request.match_info["file"]) if voice is not None else None
        if path is None:
            raise web.HTTPNotFound()
        headers = {
            "Content-Type": MEDIA_TYPES[path.suffix[1:]],
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "public, max-age=31536000, immutable",  # a new message, a new name
        }
        return web.FileResponse(path, headers=headers)

    async def answer(run: Callable[[], Awaitable[dict[str, Any]]]) -> web.Response:
        try:
            result = await run()
        except BadRequest as err:
            return web.json_response({"error": str(err)}, status=err.status)
        except TagsError as err:
            message = f"tags.yaml ist ungültig. Korrigiere oder lösche die Datei zuerst: {err}"
            return web.json_response({"error": message}, status=409)
        except OSError as err:
            log.error("could not write tags.yaml: %s", err)
            return web.json_response(
                {"error": "tags.yaml konnte nicht geschrieben werden."}, status=500
            )
        return web.json_response(scrub(result))

    def post(
        handler: Handler, *, locked: bool = True
    ) -> Callable[[web.Request], Awaitable[web.Response]]:
        async def wrapped(request: web.Request) -> web.Response:
            async def run() -> dict[str, Any]:
                _check_same_origin(request, "application/json")
                body = await _json_body(request)
                async with lock if locked else contextlib.nullcontext():
                    return await handler(request, body)

            return await answer(run)

        return wrapped

    app.router.add_get("/", page)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/link", post(link))
    app.router.add_post("/api/rename", post(rename))
    app.router.add_post("/api/remove", post(remove))
    app.router.add_post("/api/power", post(switch_power, locked=False))
    app.router.add_post("/api/voice", upload_voice)
    app.router.add_get("/voice/{file}", voice_file)
    delete_orphans(temp_files=True)  # leftovers of a crash or a hand edit


def _check_same_origin(request: web.Request, content_type: str) -> None:
    """CSRF hygiene for a page without login on the LAN.

    A cross-site form can only send form or text bodies; `application/json` needs a CORS
    preflight, which this server never answers. On top, browsers that send `Sec-Fetch-Site` or
    `Origin` must say same-origin. Non-browser clients (curl) send neither and are allowed:
    anyone on the LAN can reach the port anyway, so a token would protect nothing more.
    The voice upload is multipart, which a cross-site form can send: there only the two headers
    protect, and every current browser sends them on a cross-site POST.
    """
    if request.content_type != content_type:
        raise BadRequest(415, f"Bitte {content_type} senden (Content-Type).")
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None and site not in ("same-origin", "none"):
        raise BadRequest(403, "Anfrage von einer fremden Seite abgelehnt.")
    origin = request.headers.get("Origin")
    if origin is not None and urlsplit(origin).netloc != request.host:
        raise BadRequest(403, "Anfrage von einer fremden Seite abgelehnt.")


async def _json_body(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise BadRequest(400, "Die Anfrage ist kein gültiges JSON.") from None
    if not isinstance(body, dict):
        raise BadRequest(400, "Die Anfrage muss ein JSON-Objekt sein.")
    return body


async def _read_voice_form(
    request: web.Request, voice: VoiceFiles
) -> tuple[dict[str, str], Upload]:
    """The text fields and the file, streamed to a temp file and cut off at MAX_BYTES.

    Read part by part from the stream: aiohttp's `client_max_size` applies only to bodies read
    whole (`read()`, `json()`, `post()`), so it keeps guarding the JSON endpoints.
    """
    try:
        return await _read_parts(request, voice)
    except TooLarge:
        raise BadRequest(413, TOO_LARGE) from None
    except NotAudio:
        message = "Das ist keine Audiodatei (erkannt werden Ogg, WebM, M4A, MP3, WAV, FLAC)."
        raise BadRequest(400, message) from None
    except ValueError:  # a broken multipart body, or a text field that is not UTF-8
        raise BadRequest(400, "Das Formular ist ungültig.") from None
    except OSError as err:
        log.error("could not store a voice message: %s", err)
        raise BadRequest(500, VOICE_WRITE_FAILED) from None


async def _read_parts(request: web.Request, voice: VoiceFiles) -> tuple[dict[str, str], Upload]:
    fields: dict[str, str] = {}
    upload: Upload | None = None
    try:
        reader = await request.multipart()
        while (part := await reader.next()) is not None:
            if not isinstance(part, BodyPartReader):
                raise BadRequest(400, "Verschachtelte Formulare werden nicht angenommen.")
            if part.name == "file" and upload is None:
                upload = voice.upload()
                while chunk := await part.read_chunk():
                    upload.write(chunk)
                await asyncio.to_thread(upload.finish)
            elif part.name in ("uid", "name", "label") and part.name not in fields:
                fields[part.name] = await _field(part)
            else:
                raise BadRequest(400, f"Unerwartetes Feld {part.name!r} im Formular.")
        if upload is None:
            raise BadRequest(400, "Die Datei fehlt.")
    except BaseException:
        if upload is not None:
            upload.discard()
        raise
    return fields, upload


async def _field(part: BodyPartReader) -> str:
    data = b""
    while chunk := await part.read_chunk(FIELD_MAX):
        data += chunk
        if len(data) > FIELD_MAX:
            raise BadRequest(400, f"Das Feld {part.name!r} ist zu lang.")
    return data.decode("utf-8")


def _uid(body: dict[str, Any]) -> str:
    raw = body.get("uid")
    uid = normalize_uid(raw) if isinstance(raw, str) else ""
    if not UID_PATTERN.fullmatch(uid):
        raise BadRequest(400, "Die UID der Figur fehlt oder ist ungültig (erwartet: Hex).")
    return uid


def _label(body: dict[str, Any], *, required: bool, key: str = "label") -> str | None:
    """The stripped label; "" removes it, None (absent, link only) keeps the old one."""
    raw = body.get(key)
    if raw is None and not required:
        return None
    if not isinstance(raw, str):
        raise BadRequest(400, "Der Name muss Text sein.")
    label = raw.strip()
    if len(label) > LABEL_MAX:
        raise BadRequest(400, f"Der Name darf höchstens {LABEL_MAX} Zeichen lang sein.")
    if not label.isprintable():
        raise BadRequest(400, "Der Name darf keine Steuerzeichen enthalten.")
    return label


def _tag(tag: Tag | None) -> dict[str, Any] | None:
    """A tag for the page; a voice tag also has its file for the preview, relative to the page."""
    if tag is None:
        return None
    body = asdict(tag)
    if tag.type == "voice" and (name := file_of(tag.uri)):
        body["voice_file"] = f"voice/{name}"
    return body


def _detection(detection: Detection) -> dict[str, Any]:
    if isinstance(detection, Linkable):
        return {"linkable": True, **asdict(detection)}
    return {"linkable": False, "reason": detection.reason}


_USERINFO = re.compile(r"(://)[^/@\s]+@")


def scrub(value: object) -> object:
    """Drop `user:password@` from any URL-like string: a radio stream URL may carry one.

    The MA token never gets here (the page reads only the queue and tags.yaml); this guards
    against credentials inside media URIs.
    """
    if isinstance(value, str):
        return _USERINFO.sub(r"\1***@", value)
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [scrub(item) for item in value]
    return value


NO_STORE = {"Cache-Control": "no-store"}
PAGE_HEADERS = {
    **NO_STORE,
    "X-Content-Type-Options": "nosniff",
    # Everything is inline and rendered with textContent; no framing (clickjacking), no forms.
    # Audio: the stored messages (/voice/) and the preview of a new one (blob:).
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'none'"
    ),
}

TYPE_NAMES = {
    "playlist": "Playlist",
    "album": "Album",
    "track": "Titel",
    "audiobook": "Hörbuch",
    "radio": "Radiosender",
    "voice": "Sprachnachricht",
}

# User-facing texts are German; code, API and JSON keys stay English ("tag" = "Figur").
PAGE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>nfc-player: Figuren verknüpfen</title>
<style>
:root{--bg:#f6f5f2;--fg:#1d1d1b;--muted:#5f5e5a;--surface:#fff;--line:#dedcd6;--accent:#2f6fde;
--ok:#1f8a4c;--warn:#b86e00;--bad:#c0392b;--off:#e9e7e2;--on-color:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe7;--muted:#a3a29c;
--surface:#22211f;--line:#383733;--accent:#6c9cff;--ok:#4cc27e;--warn:#e0a040;--bad:#ff6b5b;
--off:#2e2d2a;--on-color:#161615}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.4 system-ui,sans-serif}
main{max-width:640px;margin:auto;padding:16px 12px 24px}
.panel{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:14px;
margin-bottom:12px}
h1,.title{font-size:21px;margin:0 0 2px}
.title:focus{outline:none}
.title:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.top{display:flex;gap:12px;align-items:center;justify-content:space-between;margin-bottom:12px}
#offPanel p{margin:0 0 12px}
#switchError:empty{display:none}
.lbl{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);
font-weight:600;margin:0 0 8px}
.muted{color:var(--muted);font-size:14px}
.figures{margin-top:36px;padding-top:24px;border-top:1px solid var(--line)}
.figures .title{margin-bottom:12px}
button{font:inherit;border:1px solid var(--line);background:var(--surface);color:var(--fg);
border-radius:8px;padding:8px 12px;min-height:44px;cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:var(--on-color);
font-weight:600;padding:12px 18px;width:100%}
button.danger{background:var(--bad);border-color:var(--bad);color:var(--on-color);font-weight:600}
button:disabled,button.primary:disabled,button.danger:disabled{background:var(--off);
border-color:var(--line);color:var(--muted);cursor:default}
input{font:inherit;width:100%;padding:10px;border:1px solid var(--line);border-radius:8px;
background:var(--bg);color:var(--fg)}
.boxrow{display:flex;flex-wrap:wrap;gap:12px;align-items:center}
.boxrow .who{flex:1 1 200px;min-width:0;overflow-wrap:anywhere}
#boxRename{margin-left:56px}
.big{font-size:17px;font-weight:700;line-height:1.25}
.fig{flex:0 0 44px;height:44px;border-radius:50%;display:grid;place-items:center;font-size:20px;
font-weight:700;background:color-mix(in srgb,var(--accent) 15%,transparent);color:var(--accent)}
.fig.empty{background:none;border:2px dashed var(--line);color:var(--muted)}
.fig.new{background:color-mix(in srgb,var(--warn) 18%,transparent);color:var(--warn)}
#boxRename{margin-left:auto}
#nameField{margin-top:12px}
.content{display:flex;flex-wrap:wrap;gap:4px 8px;align-items:baseline;overflow-wrap:anywhere}
.content b{font-size:17px}
.actions{margin:0 0 12px}
.note{border-radius:8px;padding:8px 10px;margin:0 0 8px;font-size:14px;overflow-wrap:anywhere}
.ok{background:color-mix(in srgb,var(--ok) 14%,transparent)}
.warn{background:color-mix(in srgb,var(--warn) 18%,transparent)}
.bad{background:color-mix(in srgb,var(--bad) 14%,transparent)}
.strike{text-decoration:line-through;color:var(--muted)}
.pill{font-size:12px;padding:1px 6px;border-radius:99px;border:1px solid var(--line);
color:var(--muted);white-space:nowrap}
.onmark{color:var(--accent);font-weight:600;font-size:13px;white-space:nowrap}
.list{list-style:none;margin:0;padding:0}
.list li{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;
padding:10px 0;border-top:1px solid var(--line)}
.list li:first-child{border-top:0;padding-top:0}
.list .info{flex:1 1 160px;min-width:0;overflow-wrap:anywhere}
.row{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:6px;margin-left:auto}
audio{display:block;width:100%;margin-top:8px}
audio[hidden]{display:none}
#boxAudio{margin-top:12px}
#voice{width:100%;margin-top:8px}
.tech{padding:0 14px}
.tech[open]{padding-bottom:14px}
.tech h3{font-size:14px;margin:12px 0 4px}
.tech p{margin:0}
.tech ul{margin:0;padding-left:18px;font-size:14px;overflow-wrap:anywhere}
pre{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px;
font-size:12px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
summary{cursor:pointer;min-height:44px;padding:12px 0}
dialog{width:min(440px,calc(100% - 32px));border:1px solid var(--line);border-radius:12px;
padding:16px;background:var(--surface);color:var(--fg)}
dialog::backdrop{background:rgb(0 0 0 / .5)}
dialog h2{font-size:18px;margin:0 0 8px}
dialog p{margin:0 0 12px}
dialog label{display:block;font-weight:600;margin-bottom:6px}
dialog input{margin-bottom:8px}
dialog .note:empty{display:none}
dialog .actions{display:flex;gap:8px;margin:12px 0 0}
dialog .actions button{flex:1}
dialog .pick{display:flex;gap:8px;margin:0 0 12px}
dialog .pick button{flex:1}
dialog .audiobox{margin:0 0 12px}
dialog .audiobox p{margin:0}
#recTime:empty{display:none}
</style>
</head>
<body>
<main>
<section aria-labelledby="linkHeading">
  <div class="top">
    <div>
      <h1 id="linkHeading">Figur verknüpfen</h1>
      <div class="muted" id="status">Wird geladen …</div>
    </div>
    <button type="button" id="switchOff" hidden>Ausschalten</button>
  </div>
  <div id="switchError" role="alert"></div>
  <div class="panel" id="offPanel" role="group" aria-labelledby="offTitle" hidden>
    <div class="big" id="offTitle">Der Player ist aus</div>
    <p class="muted">Figuren und Tasten bewirken nichts. Laufende Musik spielt weiter.</p>
    <button type="button" class="primary" id="switchOn">Einschalten</button>
  </div>
  <div class="panel" role="group" aria-labelledby="boxLbl">
    <h2 class="lbl" id="boxLbl">Auf der Box</h2>
    <div class="boxrow">
      <div class="fig empty" id="fig" aria-hidden="true">?</div>
      <div class="who"><div class="big" id="boxTitle">Keine Figur</div>
        <div class="muted" id="boxText"></div></div>
      <button type="button" id="boxRename" hidden>Umbenennen</button>
    </div>
    <div id="nameField" hidden>
      <input id="label" maxlength="LABEL_MAX" autocomplete="off" enterkeyhint="go"
        aria-label="Name der Figur (optional)" placeholder="Name der Figur, z. B. „Rentier“">
    </div>
    <audio id="boxAudio" controls preload="none" aria-label="Nachricht der Figur anhören" hidden>
    </audio>
  </div>
  <div class="panel" role="group" aria-labelledby="playLbl">
    <h2 class="lbl" id="playLbl">Music Assistant spielt</h2>
    <div class="content" id="playing"></div>
  </div>
  <div class="actions">
    <div id="notes" role="status"></div>
    <button type="button" class="primary" id="link" disabled>Erst eine Figur auflegen</button>
    <button type="button" id="voice" hidden>Sprachnachricht</button>
  </div>
</section>
<section class="figures" aria-labelledby="tagsHeading">
  <h2 class="title" id="tagsHeading" tabindex="-1">Deine Figuren</h2>
  <div class="panel">
    <div class="muted" id="empty">Noch keine Figuren.</div>
    <ul class="list" id="tags"></ul>
  </div>
</section>
<details class="panel tech">
  <summary class="muted">Technische Details</summary>
  <h3>Tag-ID der Figur auf der Box</h3>
  <p class="muted" id="techUid">–</p>
  <h3>Tag-IDs der Figuren</h3>
  <ul class="muted" id="techTags"></ul>
  <h3>Was Music Assistant meldet</h3>
  <pre id="raw"></pre>
</details>
</main>
<dialog id="renameDialog" aria-labelledby="renameTitle">
  <form id="renameForm" novalidate>
    <h2 id="renameTitle">Figur umbenennen</h2>
    <label for="renameInput">Name der Figur</label>
    <input id="renameInput" maxlength="LABEL_MAX" autocomplete="off" enterkeyhint="done">
    <div class="note" id="renameError" role="alert"></div>
    <div class="actions">
      <button type="button" class="cancel">Abbrechen</button>
      <button type="submit" class="primary">Speichern</button>
    </div>
  </form>
</dialog>
<dialog id="removeDialog" aria-labelledby="removeTitle" aria-describedby="removeText">
  <h2 id="removeTitle">Figur entfernen</h2>
  <p id="removeText"></p>
  <div class="note" id="removeError" role="alert"></div>
  <div class="actions">
    <button type="button" class="cancel">Abbrechen</button>
    <button type="button" class="danger" id="removeConfirm">Entfernen</button>
  </div>
</dialog>
<dialog id="voiceDialog" aria-labelledby="voiceTitle" aria-describedby="voiceFor">
  <form id="voiceForm" novalidate>
    <h2 id="voiceTitle">Sprachnachricht</h2>
    <p id="voiceFor"></p>
    <div class="note warn" id="voiceReplace"></div>
    <div class="audiobox" id="voiceCurrentBox" hidden>
      <p class="muted">Aktuelle Nachricht</p>
      <audio id="voiceCurrent" controls preload="none" aria-label="Aktuelle Nachricht"></audio>
    </div>
    <div class="pick">
      <button type="button" id="recButton">Aufnehmen</button>
      <button type="button" id="fileButton">Datei hochladen</button>
    </div>
    <input type="file" id="voiceFile" accept="audio/*" hidden>
    <p class="muted" id="recHint" hidden></p>
    <p class="muted" id="recTime"></p>
    <div class="audiobox" id="voicePreviewBox" hidden>
      <p class="muted">Das wird gespeichert:</p>
      <audio id="voicePreview" controls aria-label="Neue Nachricht anhören"></audio>
    </div>
    <label for="voiceName">Name der Nachricht</label>
    <input id="voiceName" maxlength="LABEL_MAX" autocomplete="off" enterkeyhint="done"
      placeholder="Sprachnachricht">
    <div class="note" id="voiceError" role="alert"></div>
    <div class="actions">
      <button type="button" class="cancel">Abbrechen</button>
      <button type="submit" class="primary">Speichern</button>
    </div>
  </form>
</dialog>
<script>
const TYPES = TYPE_NAMES_JSON;
const MAX_BYTES = VOICE_MAX_BYTES;
const $ = id => document.getElementById(id);
const NO_ANSWER = 'Die Box antwortet nicht.';
let state = null, busy = false, failedSwitch = null;
let requestedState = 0, shownState = 0;
const NO_ANSWER_SHOWN_MS = 5000;
// The tag, action and button a dialog was opened for: {uid, action, opener}.
let dialogFor = null;
// The last link answer {uid, uri, cls, text}: shown until the figure on the box or the
// detected content changes.
let result = null;
// The last figure seen on the box: a typed name belongs to it, not to the next one.
let lastUid = null;

function el(name, text, cls) {
  const e = document.createElement(name);
  if (text !== undefined) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}
function show(id, text, cls) {
  const e = $(id);
  e.textContent = text || '';
  e.className = 'note ' + (cls || '');
}
function title(tag) { return tag.label || tag.name; }
function typeName(type) { return TYPES[type] || type; }
function initial(text) { return ([...text.trim()][0] || '?').toUpperCase(); }
// Rebuild a polled part only when its content changed: keeps focus, selection and live regions
// quiet between polls.
function update(node, data, build) {
  const key = JSON.stringify(data);
  if (node.dataset.key === key) return;
  node.dataset.key = key;
  node.replaceChildren(...build());
}

async function send(path, init) {
  let r;
  try {
    r = await fetch(path, {method: 'POST', ...init});
  } catch (e) { throw new Error(NO_ANSWER); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || 'Fehler ' + r.status + '.');
  return j;
}
function post(path, body) {
  return send(path, {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
}
// Set an <audio> source only when it changed: a poll must not restart what is playing.
function setAudio(audio, src) {
  audio.hidden = !src;
  if (src && audio.getAttribute('src') !== src) audio.setAttribute('src', src);
  if (!src && audio.hasAttribute('src')) {
    audio.pause();
    audio.removeAttribute('src');
    audio.load();
  }
}

function render() {
  const s = state, on = s.on_reader, d = s.detection, tag = on && on.tag;
  const onUid = on ? on.uid : null, detUri = d.linkable ? d.uri : null;
  $('status').textContent = 'Music Assistant ' + (s.ma_connected ? 'verbunden' : 'nicht verbunden')
    + ' · ' + (s.reader_present ? 'Leser bereit' : 'kein Leser');
  if (on && on.uid !== lastUid) {
    if (lastUid !== null) $('label').value = '';
    lastUid = on.uid;
  }
  if (failedSwitch && (failedSwitch.on === s.on || (failedSwitch.text === NO_ANSWER
      && Date.now() - failedSwitch.at > NO_ANSWER_SHOWN_MS))) showFailedSwitch(null);
  $('switchOff').hidden = !s.on;
  $('offPanel').hidden = s.on;
  renderBox(on, tag);
  renderPlaying(s, d);
  if (result && (result.uid !== onUid || result.uri !== detUri)) result = null;
  renderActions(on, tag, d);
  renderTags(s.tags, onUid);
  $('techUid').textContent = onUid || '–';
  $('raw').textContent = JSON.stringify(s.queue, null, 2);
}

function renderBox(on, tag) {
  const fig = $('fig');
  fig.className = 'fig' + (!on ? ' empty' : tag ? '' : ' new');
  fig.textContent = !on ? '?' : tag ? initial(title(tag)) : '+';
  $('boxTitle').textContent = !on ? 'Keine Figur' : tag ? title(tag) : 'Neue Figur';
  $('boxText').textContent = !on ? 'Lege die Figur auf, die du verknüpfen willst.'
    : tag ? 'spielt ' + tag.name + ' (' + typeName(tag.type) + ')' : 'Noch nicht verknüpft';
  $('boxRename').hidden = !tag;
  $('nameField').hidden = !on || !!tag;
  setAudio($('boxAudio'), tag && tag.voice_file);
}

function renderPlaying(s, d) {
  const q = s.queue, cur = q && q.current;
  let what = null;
  if (d.linkable) what = [d.name, d.type, 0];
  else if (s.ma_connected && cur && cur.name) what = [cur.name, cur.media_type, q.items - 1];
  update($('playing'), [what, s.ma_connected], () => {
    if (!what) {
      return [el('span', s.ma_connected ? 'Music Assistant meldet gerade nichts.'
        : 'Keine Verbindung zu Music Assistant.', 'muted')];
    }
    const parts = [el('b', what[0]), el('span', typeName(what[1]), 'pill')];
    if (what[2] > 0) parts.push(el('span', '+ ' + what[2] + ' weitere', 'muted'));
    return parts;
  });
}

function renderActions(on, tag, d) {
  // A note is [class, ...parts]; a part is text or [class, text].
  const notes = [];
  let label = null, enabled = false;
  if (result) notes.push([result.cls, result.text]);
  if (!d.linkable) {
    notes.push(['warn', d.reason]);
    label = on ? 'Noch nicht verknüpfbar' : 'Erst eine Figur auflegen';
  } else if (!on) {
    label = 'Erst eine Figur auflegen';
  } else if (tag && tag.uri === d.uri) {
    if (!result || result.cls !== 'ok') {
      notes.push(['ok', '✓ Diese Figur spielt das schon. Starte etwas anderes in '
        + 'Music Assistant, um sie neu zu verknüpfen.']);
    }
  } else {
    if (tag) {
      notes.push(['warn', 'Ersetzt die bisherige Verknüpfung: ', ['strike', tag.name], ' → ',
        ['b', d.name]]);
    }
    label = '„' + d.name + '“ mit dieser Figur verknüpfen';
    enabled = true;
  }
  if (d.linkable && d.warning) notes.push(['warn', d.warning]);
  update($('notes'), notes, () => notes.map(([cls, ...parts]) => {
    const note = el('div', undefined, 'note ' + cls);
    note.append(...parts.map(p => typeof p === 'string' ? p
      : p[0] === 'b' ? el('b', p[1]) : el('span', p[1], p[0])));
    return note;
  }));
  const button = $('link');
  button.hidden = label === null;
  if (label !== null) button.textContent = label;
  button.disabled = busy || !enabled;
  const voice = $('voice');
  voice.hidden = !state.voice || !on;
  voice.textContent = tag && tag.type === 'voice' ? 'Nachricht ersetzen'
    : 'Sprachnachricht aufnehmen oder hochladen';
  voice.disabled = busy;
}

function renderTags(tags, onUid) {
  // Players are moved into the new list, not rebuilt: one playing keeps playing.
  const players = new Map([...$('tags').querySelectorAll('audio')].map(
    a => [a.getAttribute('src'), a]));
  update($('tags'), [tags, onUid, state.voice], () => tags.map(tag => {
    const li = el('li'), info = el('div', undefined, 'info');
    info.append(el('b', title(tag)));
    if (tag.uid === onUid) info.append(' ', el('span', 'liegt auf', 'onmark'));
    info.append(el('div', typeName(tag.type) + ' · ' + tag.name, 'muted'));
    if (tag.voice_file) {
      let audio = players.get(tag.voice_file);
      if (!audio) {
        audio = el('audio');
        audio.controls = true;
        audio.preload = 'none';
        audio.setAttribute('src', tag.voice_file);
      }
      audio.setAttribute('aria-label', 'Nachricht von „' + title(tag) + '“ anhören');
      info.append(audio);
    }
    const buttons = [];
    if (state.voice && tag.type === 'voice') {
      const replace = el('button', 'Nachricht ersetzen');
      replace.type = 'button';
      replace.dataset.uid = tag.uid;
      replace.dataset.action = 'voice';
      replace.onclick = () => openVoice(tag.uid, tag, replace);
      buttons.push(replace);
    }
    const rename = el('button', 'Umbenennen'), remove = el('button', 'Entfernen');
    rename.type = remove.type = 'button';
    rename.dataset.uid = remove.dataset.uid = tag.uid;
    rename.dataset.action = 'rename';
    remove.dataset.action = 'remove';
    rename.onclick = () => openRename(tag, rename);
    remove.onclick = () => openRemove(tag, remove);
    const row = el('div', undefined, 'row');
    row.append(...buttons, rename, remove);
    li.append(info, row);
    return li;
  }));
  $('empty').hidden = tags.length > 0;
  update($('techTags'), tags, () => tags.length
    ? tags.map(tag => el('li', title(tag) + ': ' + tag.uid)) : [el('li', '–')]);
}

// Dialogs: static elements outside the polled parts, so a re-render never touches them.
const renameDialog = $('renameDialog'), removeDialog = $('removeDialog');

function openRename(tag, opener) {
  dialogFor = {uid: tag.uid, action: 'rename', opener};
  show('renameError', '');
  $('renameInput').value = tag.label || '';
  renameDialog.showModal();
  $('renameInput').focus();
  $('renameInput').select();
}

function openRemove(tag, opener) {
  dialogFor = {uid: tag.uid, action: 'remove', opener};
  show('removeError', '');
  $('removeText').textContent = '„' + title(tag) + '“ entfernen? Die Figur spielt '
    + 'danach nichts mehr, bis sie neu verknüpft wird.';
  removeDialog.showModal();
  removeDialog.querySelector('.cancel').focus();
}

$('boxRename').onclick = () => {
  const on = state && state.on_reader;
  if (on && on.tag) openRename(on.tag, $('boxRename'));
};
$('voice').onclick = () => {
  const on = state && state.on_reader;
  if (on && state.voice) openVoice(on.uid, on.tag, $('voice'));
};

async function submitDialog(dialog, errorId, path, body) {
  const buttons = dialog.querySelectorAll('button');
  buttons.forEach(b => { b.disabled = true; });
  try {
    await post(path, body);
    dialog.close();
  } catch (e) {
    show(errorId, e.message, 'bad');
  } finally {
    buttons.forEach(b => { b.disabled = false; });
  }
  // Disabling the pressed button dropped focus: put it back into the open dialog.
  if (dialog.open) (dialog.querySelector('input') || dialog.querySelector('.cancel')).focus();
}

$('renameForm').addEventListener('submit', ev => {
  ev.preventDefault();  // never a real form submission (form-action 'none')
  if (!dialogFor) return;
  const label = $('renameInput').value.trim();
  if (!label) {
    show('renameError', 'Bitte gib einen Namen ein.', 'bad');
    $('renameInput').focus();
    return;
  }
  submitDialog(renameDialog, 'renameError', 'api/rename', {uid: dialogFor.uid, label});
});
// Voice message dialog: record (secure context only) or pick a file, listen, save.
const voiceDialog = $('voiceDialog');
const CAN_RECORD = window.isSecureContext && 'MediaRecorder' in window
  && !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia);
const RECORD_TYPES = ['audio/webm;codecs=opus', 'audio/mp4'];
const RECORD_MAX_SECONDS = 600;  // a forgotten recording stops itself
// The message to save {blob, filename}, its preview URL, the running recording.
let pending = null, previewUrl = null, recording = null;

$('recButton').hidden = !CAN_RECORD;
$('recHint').hidden = CAN_RECORD;
$('recHint').textContent = !window.isSecureContext
  ? 'Aufnehmen geht nur, wenn die Seite über ihre HTTPS-Adresse geöffnet ist. Hochladen geht immer.'
  : 'Dieser Browser kann hier nicht aufnehmen. Hochladen geht immer.';

function clock(seconds) {
  const s = Math.floor(seconds);
  return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
}

function setPending(blob, filename) {
  const preview = $('voicePreview');
  if (previewUrl) {
    preview.pause();
    preview.removeAttribute('src');
    preview.load();
    URL.revokeObjectURL(previewUrl);
    previewUrl = null;
  }
  pending = blob ? {blob, filename} : null;
  $('voicePreviewBox').hidden = !blob;
  if (blob) {
    previewUrl = URL.createObjectURL(blob);
    preview.src = previewUrl;
  }
}

function openVoice(uid, tag, opener) {
  // A new figure takes the name typed on the page with its first message.
  const label = !tag ? $('label').value.trim() : '';
  dialogFor = {uid, action: 'voice', opener, label};
  const isVoice = tag && tag.type === 'voice';
  $('voiceTitle').textContent = isVoice ? 'Nachricht ersetzen' : 'Sprachnachricht';
  $('voiceFor').textContent = 'Für ' + (tag ? '„' + title(tag) + '“' : label ? '„' + label + '“'
    : 'die neue Figur') + '. Die Box spielt die Nachricht, wenn die Figur aufliegt.';
  const replace = $('voiceReplace');
  replace.replaceChildren();
  if (tag && !isVoice) {
    replace.append('Ersetzt die bisherige Verknüpfung: ', el('span', tag.name, 'strike'),
      ' → Sprachnachricht');
  }
  $('voiceCurrentBox').hidden = !isVoice;
  setAudio($('voiceCurrent'), isVoice ? tag.voice_file : null);
  $('voiceName').value = '';
  $('recTime').textContent = '';
  show('voiceError', '');
  setPending(null);
  voiceDialog.showModal();
  ($('recButton').hidden ? $('fileButton') : $('recButton')).focus();
}

function recordingDone(rec) {
  rec.stream.getTracks().forEach(t => t.stop());  // the browser's mic indicator goes off
  clearInterval(rec.timer);
  if (recording === rec) recording = null;
  $('recButton').textContent = 'Aufnehmen';
  $('fileButton').disabled = false;
}

$('recButton').onclick = async () => {
  if (recording) {
    recording.recorder.stop();
    return;
  }
  show('voiceError', '');
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({audio: true});
  } catch (e) {
    show('voiceError', e.name === 'NotAllowedError'
      ? 'Kein Zugriff auf das Mikrofon. Erlaube es in den Einstellungen des Browsers.'
      : 'Das Mikrofon lässt sich nicht öffnen.', 'bad');
    return;
  }
  const type = RECORD_TYPES.find(t => MediaRecorder.isTypeSupported(t));
  let recorder;
  try {
    recorder = new MediaRecorder(stream, type ? {mimeType: type} : undefined);
  } catch (e) {
    recorder = null;
  }
  if (!recorder || !voiceDialog.open) {  // or closed while the browser asked for the mic
    stream.getTracks().forEach(t => t.stop());
    if (!recorder) show('voiceError', 'Dieser Browser kann hier nicht aufnehmen.', 'bad');
    return;
  }
  const rec = {recorder, stream, chunks: [], started: Date.now(), discard: false, timer: null};
  recorder.ondataavailable = ev => { if (ev.data.size) rec.chunks.push(ev.data); };
  recorder.onstop = () => {
    recordingDone(rec);
    if (rec.discard) return;
    const blob = new Blob(rec.chunks, {type: recorder.mimeType || type || 'audio/webm'});
    if (!blob.size) {
      show('voiceError', 'Die Aufnahme ist leer. Versuche es noch einmal.', 'bad');
      return;
    }
    const ext = blob.type.includes('mp4') ? 'm4a' : blob.type.includes('ogg') ? 'ogg' : 'webm';
    setPending(blob, 'aufnahme.' + ext);
    $('recTime').textContent = 'Aufnahme, ' + clock((Date.now() - rec.started) / 1000)
      + '. Hör sie dir an, dann Speichern.';
  };
  recorder.onerror = () => {
    rec.discard = true;
    show('voiceError', 'Die Aufnahme ist abgebrochen.', 'bad');
  };
  setPending(null);
  recording = rec;
  recorder.start();
  $('recButton').textContent = 'Stopp';
  $('fileButton').disabled = true;
  const tick = () => {
    const seconds = (Date.now() - rec.started) / 1000;
    $('recTime').textContent = 'Aufnahme läuft: ' + clock(seconds);
    if (seconds >= RECORD_MAX_SECONDS && recorder.state === 'recording') recorder.stop();
  };
  tick();
  rec.timer = setInterval(tick, 500);
};

$('fileButton').onclick = () => $('voiceFile').click();
$('voiceFile').onchange = () => {
  const file = $('voiceFile').files[0];
  $('voiceFile').value = '';  // the same file picked again fires change again
  if (!file) return;
  show('voiceError', '');
  if (file.size > MAX_BYTES) {
    setPending(null);
    show('voiceError', 'Die Datei ist zu groß (höchstens ' + Math.round(MAX_BYTES / 1048576)
      + ' MB).', 'bad');
    return;
  }
  setPending(file, file.name);
  $('recTime').textContent = 'Datei: ' + file.name;
};

$('voiceForm').addEventListener('submit', async ev => {
  ev.preventDefault();  // never a real form submission (form-action 'none')
  if (!dialogFor || recording) return;
  if (!pending) {
    show('voiceError', 'Nimm erst eine Nachricht auf oder wähle eine Datei.', 'bad');
    return;
  }
  const body = new FormData(), name = $('voiceName').value.trim();
  body.append('uid', dialogFor.uid);
  if (name) body.append('name', name);
  if (dialogFor.label) body.append('label', dialogFor.label);
  body.append('file', pending.blob, pending.filename);  // last: the server streams it
  const buttons = voiceDialog.querySelectorAll('button');
  buttons.forEach(b => { b.disabled = true; });
  show('voiceError', 'Wird hochgeladen …');
  try {
    const r = await send('api/voice', {body});
    const s = state, d = s && s.detection;
    result = {uid: s && s.on_reader ? s.on_reader.uid : null, uri: d && d.linkable ? d.uri : null,
              cls: 'ok', text: '✓ Gespeichert: ' + title(r.tag) + ' spielt jetzt die Nachricht „'
                + r.tag.name + '“.'};
    if (dialogFor.label) $('label').value = '';
    voiceDialog.close();
  } catch (e) {
    show('voiceError', e.message, 'bad');
  } finally {
    buttons.forEach(b => { b.disabled = false; });
  }
  if (voiceDialog.open) $('voiceName').focus();
});

voiceDialog.addEventListener('close', () => {
  if (recording) {
    recording.discard = true;
    recording.recorder.stop();  // onstop releases the mic
  }
  setPending(null);
  $('voiceCurrent').pause();
});

$('removeConfirm').onclick = () => {
  if (dialogFor) submitDialog(removeDialog, 'removeError', 'api/remove', {uid: dialogFor.uid});
};
for (const dialog of [renameDialog, removeDialog, voiceDialog]) {
  dialog.querySelector('.cancel').onclick = () => dialog.close();
  // Esc closes the dialog natively (cancel event); both ways end here.
  dialog.addEventListener('close', async () => {
    const from = dialogFor;
    dialogFor = null;
    await refresh();
    if (!from || document.querySelector('dialog[open]')) return;
    // The opener may have been rebuilt (list) or hidden (figure lifted): find its successor.
    const button = from.opener.isConnected && !from.opener.hidden ? from.opener
      : [...document.querySelectorAll('#tags button')].find(
        b => b.dataset.uid === from.uid && b.dataset.action === from.action);
    (button || $('tagsHeading')).focus();
  });
}

function showFailedSwitch(failed) {
  failedSwitch = failed;
  show('switchError', failed && failed.text, 'bad');
}
async function switchPower(on) {
  const pressed = $(on ? 'switchOn' : 'switchOff'), other = $(on ? 'switchOff' : 'switchOn');
  pressed.disabled = true;
  try {
    await post('api/power', {on});
    showFailedSwitch(null);
    await refresh();
  } catch (e) {
    showFailedSwitch({on, text: e.message, at: Date.now()});
  }
  pressed.disabled = false;
  if ([pressed, document.body].includes(document.activeElement)) {
    (pressed.offsetParent ? pressed : other).focus();
  }
}
$('switchOff').onclick = () => switchPower(false);
$('switchOn').onclick = () => switchPower(true);

$('link').onclick = async () => {
  const on = state && state.on_reader;
  if (!on || busy) return;
  busy = true;
  $('link').disabled = true;
  const body = {uid: on.uid}, label = $('label').value.trim();
  if (label && !on.tag) body.label = label;
  let next;
  try {
    const r = await post('api/link', body);
    next = {uid: on.uid, uri: r.tag.uri, cls: 'ok',
            text: '✓ Verknüpft: ' + title(r.tag) + ' spielt jetzt ' + r.tag.name + '.'};
    $('label').value = '';
  } catch (e) {
    next = {cls: 'bad', text: e.message};
  }
  busy = false;
  await refresh();
  if (next.cls === 'bad') {
    // An error stays until something changes from what the page shows now.
    const s = state, d = s.detection;
    next.uid = s.on_reader ? s.on_reader.uid : null;
    next.uri = d.linkable ? d.uri : null;
  }
  result = next;
  if (state) render();
};
$('label').addEventListener('keydown', ev => {
  if (ev.key === 'Enter' && !$('link').disabled && !$('link').hidden) $('link').click();
});

async function refresh() {
  const request = ++requestedState;
  try {
    const r = await fetch('api/state', {cache: 'no-store'});
    const received = await r.json();
    if (request < shownState) return;
    shownState = request;
    state = received;
    render();
  } catch (e) {
    if (request >= shownState) $('status').textContent = NO_ANSWER;
  }
}
(async function poll() { await refresh(); setTimeout(poll, 1000); })();
</script>
</body>
</html>
""".replace("TYPE_NAMES_JSON", json.dumps(TYPE_NAMES)).replace("LABEL_MAX", str(LABEL_MAX))
PAGE = PAGE.replace("VOICE_MAX_BYTES", str(MAX_BYTES))
