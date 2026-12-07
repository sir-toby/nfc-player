"""The link page on the HTTP port: link the tag on the reader to what the MA queue holds.

- `GET /`: the page; it polls `GET /api/state` about once a second.
- `GET /api/state`: the tag on the reader, what would be linked, a raw view of the queue fields
  the rule reads (to check it against a running MA), and the linked tags.
- `POST /api/link`, `/api/rename`, `/api/remove`: JSON in, JSON out.

No login and no playback control. The link is decided again on the server at submit time from
the reader and the queue; the client only names the UID it saw, which must still be on the box.
"""

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any, Protocol
from urllib.parse import urlsplit

from aiohttp import web

from .detect import NOT_CONNECTED, Detection, Linkable, QueueSource, Refused, detect, read_queue
from .music import NotConnectedError
from .reader import Event, ReaderStatus, TagOff, TagOn
from .tags import Tag, TagsError, TagStore, normalize_uid

log = logging.getLogger(__name__)

UID_PATTERN = re.compile(r"[0-9A-F]{2,32}")
LABEL_MAX = 60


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
) -> None:
    # One process, one loop: this lock is enough to serialize check-then-write.
    lock = asyncio.Lock()

    async def current() -> tuple[Any, Detection]:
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
            "ma_connected": music.connected,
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
        _, detection = await current()
        if isinstance(detection, Refused):
            raise BadRequest(409, detection.reason)
        tag = tags.link(uid, detection.type, detection.uri, detection.name, label)
        log.info("linked tag %s to %s (%s)", uid, tag.name, tag.uri)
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
        return {"removed": uid}

    def post(handler: Handler) -> Callable[[web.Request], Awaitable[web.Response]]:
        async def wrapped(request: web.Request) -> web.Response:
            try:
                _check_same_origin(request)
                body = await _json_body(request)
                async with lock:
                    result = await handler(request, body)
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

        return wrapped

    app.router.add_get("/", page)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/link", post(link))
    app.router.add_post("/api/rename", post(rename))
    app.router.add_post("/api/remove", post(remove))


def _check_same_origin(request: web.Request) -> None:
    """CSRF hygiene for a page without login on the LAN.

    A cross-site form can only send form or text bodies; `application/json` needs a CORS
    preflight, which this server never answers. On top, browsers that send `Sec-Fetch-Site` or
    `Origin` must say same-origin. Non-browser clients (curl) send neither and are allowed:
    anyone on the LAN can reach the port anyway, so a token would protect nothing more.
    """
    if request.content_type != "application/json":
        raise BadRequest(415, "Bitte JSON senden (Content-Type: application/json).")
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


def _uid(body: dict[str, Any]) -> str:
    raw = body.get("uid")
    uid = normalize_uid(raw) if isinstance(raw, str) else ""
    if not UID_PATTERN.fullmatch(uid):
        raise BadRequest(400, "Die UID der Figur fehlt oder ist ungültig (erwartet: Hex).")
    return uid


def _label(body: dict[str, Any], *, required: bool) -> str | None:
    """The stripped label; "" removes it, None (absent, link only) keeps the old one."""
    raw = body.get("label")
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
    return None if tag is None else asdict(tag)


def _detection(detection: Detection) -> dict[str, Any]:
    if isinstance(detection, Linkable):
        return {"linkable": True, **asdict(detection)}
    return {"linkable": False, "reason": detection.reason}


_USERINFO = re.compile(r"(://)[^/@\s]+@")


def scrub(value: Any) -> Any:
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
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
}

TYPE_NAMES = {
    "playlist": "Playlist",
    "album": "Album",
    "track": "Titel",
    "audiobook": "Hörbuch",
    "radio": "Radiosender",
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
#status{margin-bottom:12px}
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
.row{display:flex;gap:6px;margin-left:auto}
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
</style>
</head>
<body>
<main>
<section aria-labelledby="linkHeading">
  <h1 id="linkHeading">Figur verknüpfen</h1>
  <div class="muted" id="status">Wird geladen …</div>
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
  </div>
  <div class="panel" role="group" aria-labelledby="playLbl">
    <h2 class="lbl" id="playLbl">Music Assistant spielt</h2>
    <div class="content" id="playing"></div>
  </div>
  <div class="actions">
    <div id="notes" role="status"></div>
    <button type="button" class="primary" id="link" disabled>Erst eine Figur auflegen</button>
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
<script>
const TYPES = TYPE_NAMES_JSON;
const $ = id => document.getElementById(id);
const NO_ANSWER = 'Die Box antwortet nicht.';
let state = null, busy = false;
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

async function post(path, body) {
  let r;
  try {
    r = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
                           body: JSON.stringify(body)});
  } catch (e) { throw new Error(NO_ANSWER); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || 'Fehler ' + r.status + '.');
  return j;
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
}

function renderTags(tags, onUid) {
  update($('tags'), [tags, onUid], () => tags.map(tag => {
    const li = el('li'), info = el('div', undefined, 'info');
    info.append(el('b', title(tag)));
    if (tag.uid === onUid) info.append(' ', el('span', 'liegt auf', 'onmark'));
    info.append(el('div', typeName(tag.type) + ' · ' + tag.name, 'muted'));
    const rename = el('button', 'Umbenennen'), remove = el('button', 'Entfernen');
    rename.type = remove.type = 'button';
    rename.dataset.uid = remove.dataset.uid = tag.uid;
    rename.dataset.action = 'rename';
    remove.dataset.action = 'remove';
    rename.onclick = () => openRename(tag, rename);
    remove.onclick = () => openRemove(tag, remove);
    const row = el('div', undefined, 'row');
    row.append(rename, remove);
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
$('removeConfirm').onclick = () => {
  if (dialogFor) submitDialog(removeDialog, 'removeError', 'api/remove', {uid: dialogFor.uid});
};
for (const dialog of [renameDialog, removeDialog]) {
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
  try {
    const r = await fetch('api/state', {cache: 'no-store'});
    state = await r.json();
    render();
  } catch (e) {
    $('status').textContent = NO_ANSWER;
  }
}
(async function poll() { await refresh(); setTimeout(poll, 1000); })();
</script>
</body>
</html>
""".replace("TYPE_NAMES_JSON", json.dumps(TYPE_NAMES)).replace("LABEL_MAX", str(LABEL_MAX))
