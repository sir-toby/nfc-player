"""The link page on the HTTP port: link the card on the reader to what the MA queue holds.

- `GET /`: the page; it polls `GET /api/state` about once a second.
- `GET /api/state`: the card on the reader, what would be linked, a raw view of the queue fields
  the rule reads (to check it against a running MA), and the linked cards.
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

from .cards import Card, CardsError, CardStore, normalize_uid
from .detect import NOT_CONNECTED, Detection, Linkable, QueueSource, Refused, detect, read_queue
from .music import NotConnectedError
from .reader import CardOff, CardOn, Event, ReaderStatus

log = logging.getLogger(__name__)

UID_PATTERN = re.compile(r"[0-9A-F]{2,32}")
LABEL_MAX = 60


class OnReader:
    """The card on the reader now, fed the same events as the controller.

    Separate from the controller on purpose: the controller tracks what plays (a lifted card
    stays current through the debounce), the page needs what lies on the box.
    """

    def __init__(self) -> None:
        self.uid: str | None = None

    def handle(self, event: Event) -> None:
        match event:
            case CardOn(uid):
                self.uid = normalize_uid(uid)
            case CardOff(uid) if self.uid == normalize_uid(uid):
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
    cards: CardStore,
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
        card = cards.get(uid) if uid else None
        body = {
            "ma_connected": music.connected,
            "reader_present": reader_present(),
            "on_reader": None if uid is None else {"uid": uid, "card": _card(card)},
            "detection": _detection(detection),
            "queue": None if queue is None else queue.raw(),
            "cards": [_card(c) for c in cards.all()],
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
        card = cards.link(uid, detection.type, detection.uri, detection.name, label)
        log.info("linked card %s to %s (%s)", uid, card.name, card.uri)
        return {"card": _card(card), "warning": detection.warning}

    async def rename(_: web.Request, body: dict[str, Any]) -> dict[str, Any]:
        uid = _uid(body)
        try:
            card = cards.rename(uid, _label(body, required=True) or "")
        except KeyError:
            raise BadRequest(404, f"Figur {uid} ist nicht verknüpft.") from None
        log.info("renamed card %s to %r", uid, card.label)
        return {"card": _card(card)}

    async def remove(_: web.Request, body: dict[str, Any]) -> dict[str, Any]:
        uid = _uid(body)
        try:
            cards.remove(uid)
        except KeyError:
            raise BadRequest(404, f"Figur {uid} ist nicht verknüpft.") from None
        log.info("removed card %s", uid)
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
            except CardsError as err:
                message = f"cards.yaml ist ungültig. Korrigiere oder lösche die Datei zuerst: {err}"
                return web.json_response({"error": message}, status=409)
            except OSError as err:
                log.error("could not write cards.yaml: %s", err)
                return web.json_response(
                    {"error": "cards.yaml konnte nicht geschrieben werden."}, status=500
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


def _card(card: Card | None) -> dict[str, Any] | None:
    return None if card is None else asdict(card)


def _detection(detection: Detection) -> dict[str, Any]:
    if isinstance(detection, Linkable):
        return {"linkable": True, **asdict(detection)}
    return {"linkable": False, "reason": detection.reason}


_USERINFO = re.compile(r"(://)[^/@\s]+@")


def scrub(value: Any) -> Any:
    """Drop `user:password@` from any URL-like string: a radio stream URL may carry one.

    The MA token never gets here (the page reads only the queue and cards.yaml); this guards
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

# User-facing texts are German; code, API and JSON keys stay English ("card" = "Figur").
PAGE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>nfc-player: Figuren verknüpfen</title>
<style>
:root{--bg:#f6f5f2;--fg:#1d1d1b;--muted:#5f5e5a;--card:#fff;--line:#dedcd6;--accent:#2f6fde;
--ok:#1f8a4c;--warn:#b86e00;--bad:#c0392b;--off:#e9e7e2;--on-color:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe7;--muted:#a3a29c;
--card:#22211f;--line:#383733;--accent:#6c9cff;--ok:#4cc27e;--warn:#e0a040;--bad:#ff6b5b;
--off:#2e2d2a;--on-color:#161615}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.4 system-ui,sans-serif}
main{max-width:640px;margin:auto;padding:12px}
.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;
margin-bottom:12px}
h1{font-size:19px;margin:0 0 4px}h2{font-size:16px;margin:0 0 8px}
.muted{color:var(--muted);font-size:14px}
button{font:inherit;border:1px solid var(--line);background:var(--card);color:var(--fg);
border-radius:8px;padding:8px 12px;min-height:44px;cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:var(--on-color);
font-weight:600;padding:12px 18px;width:100%}
button.danger{background:var(--bad);border-color:var(--bad);color:var(--on-color);font-weight:600}
button:disabled,button.primary:disabled,button.danger:disabled{background:var(--off);
border-color:var(--line);color:var(--muted);cursor:default}
input{font:inherit;width:100%;padding:10px;border:1px solid var(--line);border-radius:8px;
background:var(--bg);color:var(--fg);margin-bottom:8px}
.steps{list-style:none;padding:0;margin:12px 0 0}
.steps li{display:flex;gap:12px;padding:12px;border:1px solid var(--line);border-radius:10px;
margin-bottom:8px}
.steps .n{flex:0 0 28px;height:28px;border-radius:50%;border:1px solid var(--line);
display:grid;place-items:center;font-weight:600}
.steps .body{flex:1;min-width:0}
.steps li.done .n{background:var(--ok);border-color:var(--ok);color:var(--on-color)}
.steps li.current{border-color:var(--accent)}
.steps li.todo{color:var(--muted);border-style:dashed}
.steps li.todo .n{border-style:dashed}
.verdict{border-radius:8px;padding:8px 10px;margin-top:6px;font-size:14px}
.verdict:empty{display:none}
.ok{background:color-mix(in srgb,var(--ok) 14%,transparent)}
.warn{background:color-mix(in srgb,var(--warn) 16%,transparent)}
.bad{background:color-mix(in srgb,var(--bad) 14%,transparent)}
.tag{font-size:12px;padding:1px 6px;border-radius:99px;border:1px solid var(--line);
color:var(--muted);white-space:nowrap}
.list{list-style:none;margin:0;padding:0}
.list li{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;
padding:10px 0;border-top:1px solid var(--line)}
.list .info{flex:1 1 200px;min-width:0;overflow-wrap:anywhere}
.row{display:flex;gap:6px;margin-left:auto}
pre{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px;
font-size:12px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
summary{cursor:pointer;min-height:44px;padding:12px 0}
dialog{width:min(440px,calc(100% - 32px));border:1px solid var(--line);border-radius:12px;
padding:16px;background:var(--card);color:var(--fg)}
dialog::backdrop{background:rgb(0 0 0 / .5)}
dialog h2{font-size:18px}
dialog p{margin:0 0 12px}
dialog label{display:block;font-weight:600;margin-bottom:6px}
dialog .actions{display:flex;gap:8px;margin-top:12px}
dialog .actions button{flex:1}
</style>
</head>
<body>
<main>
<div class="panel">
  <h1>Figur verknüpfen</h1>
  <div class="muted" id="status">Wird geladen …</div>
  <ol class="steps">
    <li id="s1"><span class="n">1</span><div class="body"><b>Lege die Figur auf die Box</b>
      <div class="muted" id="cardText"></div></div></li>
    <li id="s2"><span class="n">2</span><div class="body">
      <b>Starte den Inhalt in der Music-Assistant-App</b>
      <div class="muted">Auf dem Player der Box: eine Playlist, ein Album, einen einzelnen
      Titel, ein Hörbuch oder einen Radiosender.</div>
      <div id="pick"></div><div class="verdict" id="verdict"></div></div></li>
    <li id="s3"><span class="n">3</span><div class="body"><b>Verknüpfen</b>
      <div class="muted" style="margin:4px 0 8px">Die Figur spielt dann, was bei Schritt 2
      steht.</div>
      <input id="label" maxlength="LABEL_MAX" aria-label="Name der Figur (optional)"
        placeholder="Name der Figur (optional)">
      <button class="primary" id="link" disabled>Figur verknüpfen</button>
      <div class="verdict" id="result" role="status"></div></div></li>
  </ol>
</div>
<div class="panel">
  <h2 id="cardsHeading" tabindex="-1">Figuren</h2>
  <div class="muted" id="empty">Noch keine Figuren.</div>
  <ul class="list" id="cards"></ul>
</div>
<div class="panel">
  <details><summary class="muted">Was Music Assistant meldet</summary>
  <pre id="raw"></pre></details>
</div>
</main>
<dialog id="renameDialog" aria-labelledby="renameTitle">
  <form id="renameForm" novalidate>
    <h2 id="renameTitle">Figur umbenennen</h2>
    <label for="renameInput">Name</label>
    <input id="renameInput" maxlength="LABEL_MAX" autocomplete="off" enterkeyhint="done">
    <div class="verdict" id="renameError" role="alert"></div>
    <div class="actions">
      <button type="button" class="cancel">Abbrechen</button>
      <button type="submit" class="primary">Speichern</button>
    </div>
  </form>
</dialog>
<dialog id="removeDialog" aria-labelledby="removeTitle" aria-describedby="removeText">
  <h2 id="removeTitle">Figur entfernen</h2>
  <p id="removeText"></p>
  <div class="verdict" id="removeError" role="alert"></div>
  <div class="actions">
    <button type="button" class="cancel">Abbrechen</button>
    <button type="button" class="danger" id="removeConfirm">Entfernen</button>
  </div>
</dialog>
<script>
const TYPES = TYPE_NAMES_JSON;
const $ = id => document.getElementById(id);
const NO_ANSWER = 'Die Box antwortet nicht.';
let state = null, busy = false, cardsKey = '';
// The card and button a dialog was opened for: {uid, action}.
let dialogFor = null;

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}
function show(id, text, cls) {
  const e = $(id);
  e.textContent = text || '';
  e.className = 'verdict ' + (cls || '');
}
function title(card) { return card.label || card.name; }
function typeName(type) { return TYPES[type] || type; }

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
  const s = state, on = s.on_reader, d = s.detection;
  $('status').textContent = 'Music Assistant ' + (s.ma_connected ? 'verbunden' : 'nicht verbunden')
    + ' \\u00b7 ' + (s.reader_present ? 'Leser bereit' : 'kein Leser');
  $('cardText').textContent = !on
    ? 'Lege die neue Figur auf die Box. Eine unbekannte Figur spielt nichts.'
    : on.card
    ? 'Figur ' + on.uid + ' liegt auf der Box und ist mit \\u201e' + title(on.card)
      + '\\u201c (' + typeName(on.card.type) + ') verknüpft. Neu verknüpfen ersetzt das.'
    : 'Figur ' + on.uid + ' liegt auf der Box und ist noch nicht verknüpft.';
  const pick = $('pick');
  pick.replaceChildren();
  if (d.linkable) {
    pick.append(el('b', d.name), ' ', el('span', typeName(d.type), 'tag'));
    show('verdict', d.warning, d.warning ? 'warn' : '');
  } else {
    show('verdict', d.reason, on ? 'bad' : '');
  }
  $('s1').className = on ? 'done' : 'current';
  $('s2').className = !on ? 'todo' : d.linkable ? 'done' : 'current';
  $('s3').className = on && d.linkable ? 'current' : 'todo';
  const button = $('link');
  button.textContent = on && on.card ? 'Verknüpfung ersetzen' : 'Figur verknüpfen';
  button.disabled = busy || !on || !d.linkable;
  renderCards(s.cards, on ? on.uid : null);
  $('raw').textContent = JSON.stringify(s.queue, null, 2);
}

function renderCards(cards, onUid) {
  const key = JSON.stringify([cards, onUid]);
  if (key === cardsKey) return;
  cardsKey = key;
  $('empty').hidden = cards.length > 0;
  $('cards').replaceChildren(...cards.map(card => {
    const li = el('li'), info = el('div', undefined, 'info');
    info.append(el('b', title(card)));
    if (card.uid === onUid) info.append(' ', el('span', 'auf der Box', 'tag'));
    const details = [card.uid, typeName(card.type)].concat(card.label ? [card.name] : []);
    info.append(el('div', details.join(' \\u00b7 '), 'muted'));
    const rename = el('button', 'Umbenennen'), remove = el('button', 'Entfernen');
    rename.dataset.uid = remove.dataset.uid = card.uid;
    rename.dataset.action = 'rename';
    remove.dataset.action = 'remove';
    rename.onclick = () => openRename(card);
    remove.onclick = () => openRemove(card);
    const row = el('div', undefined, 'row');
    row.append(rename, remove);
    li.append(info, row);
    return li;
  }));
}

// Dialogs: static elements outside the polled list, so a re-render never touches them.
const renameDialog = $('renameDialog'), removeDialog = $('removeDialog');

function openRename(card) {
  dialogFor = {uid: card.uid, action: 'rename'};
  show('renameError', '');
  $('renameInput').value = card.label || '';
  renameDialog.showModal();
  $('renameInput').focus();
  $('renameInput').select();
}

function openRemove(card) {
  dialogFor = {uid: card.uid, action: 'remove'};
  show('removeError', '');
  $('removeText').textContent = '\\u201e' + title(card) + '\\u201c entfernen? Die Figur spielt '
    + 'danach nichts mehr, bis sie neu verknüpft wird.';
  removeDialog.showModal();
  removeDialog.querySelector('.cancel').focus();
}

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
    const button = [...document.querySelectorAll('#cards button')].find(
      b => b.dataset.uid === from.uid && b.dataset.action === from.action);
    (button || $('cardsHeading')).focus();
  });
}

$('link').onclick = async () => {
  const on = state && state.on_reader;
  if (!on) return;
  busy = true; $('link').disabled = true;
  const body = {uid: on.uid}, label = $('label').value.trim();
  if (label) body.label = label;
  try {
    const r = await post('api/link', body);
    const text = 'Verknüpft: ' + title(r.card) + '.' + (r.warning ? ' ' + r.warning : '');
    show('result', text, r.warning ? 'warn' : 'ok');
    $('label').value = '';
  } catch (e) { show('result', e.message, 'bad'); }
  busy = false;
  refresh();
};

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
