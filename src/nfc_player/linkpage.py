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
            raise BadRequest(409, f"Card {uid} is not on the box (any more). Place it again.")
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
            raise BadRequest(404, f"Card {uid} is not linked.") from None
        log.info("renamed card %s to %r", uid, card.label)
        return {"card": _card(card)}

    async def remove(_: web.Request, body: dict[str, Any]) -> dict[str, Any]:
        uid = _uid(body)
        try:
            cards.remove(uid)
        except KeyError:
            raise BadRequest(404, f"Card {uid} is not linked.") from None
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
                message = f"cards.yaml is invalid, fix or remove it first: {err}"
                return web.json_response({"error": message}, status=409)
            except OSError as err:
                log.error("could not write cards.yaml: %s", err)
                return web.json_response({"error": "Could not write cards.yaml."}, status=500)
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
        raise BadRequest(415, "Send JSON (Content-Type: application/json).")
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None and site not in ("same-origin", "none"):
        raise BadRequest(403, "Cross-site request refused.")
    origin = request.headers.get("Origin")
    if origin is not None and urlsplit(origin).netloc != request.host:
        raise BadRequest(403, "Cross-origin request refused.")


async def _json_body(request: web.Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise BadRequest(400, "Body is not valid JSON.") from None
    if not isinstance(body, dict):
        raise BadRequest(400, "Body must be a JSON object.")
    return body


def _uid(body: dict[str, Any]) -> str:
    raw = body.get("uid")
    uid = normalize_uid(raw) if isinstance(raw, str) else ""
    if not UID_PATTERN.fullmatch(uid):
        raise BadRequest(400, "uid must be the card's UID in hex.")
    return uid


def _label(body: dict[str, Any], *, required: bool) -> str | None:
    """The stripped label; "" removes it, None (absent, link only) keeps the old one."""
    raw = body.get("label")
    if raw is None and not required:
        return None
    if not isinstance(raw, str):
        raise BadRequest(400, "label must be a string.")
    label = raw.strip()
    if len(label) > LABEL_MAX:
        raise BadRequest(400, f"label must be at most {LABEL_MAX} characters.")
    if not label.isprintable():
        raise BadRequest(400, "label must not contain control characters.")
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
    "track": "Track",
    "audiobook": "Audiobook",
    "radio": "Radio station",
}

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>nfc-player: link cards</title>
<style>
:root{--bg:#f6f5f2;--fg:#1d1d1b;--muted:#6b6a66;--card:#fff;--line:#dedcd6;--accent:#2f6fde;
--ok:#1f8a4c;--warn:#b86e00;--bad:#c0392b}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe7;--muted:#9a9993;
--card:#22211f;--line:#383733;--accent:#6c9cff;--ok:#4cc27e;--warn:#e0a040;--bad:#ff6b5b}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.4 system-ui,sans-serif}
main{max-width:640px;margin:auto;padding:12px}
.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;
margin-bottom:12px}
h1{font-size:19px;margin:0 0 4px}h2{font-size:16px;margin:0 0 8px}
.muted{color:var(--muted);font-size:14px}
button{font:inherit;border:1px solid var(--line);background:var(--card);color:var(--fg);
border-radius:8px;padding:8px 12px;cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600;
padding:12px 18px;width:100%}
button:disabled{opacity:.45;cursor:default}
input{font:inherit;width:100%;padding:10px;border:1px solid var(--line);border-radius:8px;
background:var(--bg);color:var(--fg);margin-bottom:8px}
.steps{list-style:none;padding:0;margin:12px 0 0}
.steps li{display:flex;gap:12px;padding:12px;border:1px solid var(--line);border-radius:10px;
margin-bottom:8px}
.steps .n{flex:0 0 28px;height:28px;border-radius:50%;border:1px solid var(--line);
display:grid;place-items:center;font-weight:600}
.steps .body{flex:1;min-width:0}
.steps li.done .n{background:var(--ok);border-color:var(--ok);color:#fff}
.steps li.current{border-color:var(--accent)}
.steps li.todo{opacity:.55}
.verdict{border-radius:8px;padding:8px 10px;margin-top:6px;font-size:14px}
.verdict:empty{display:none}
.ok{background:color-mix(in srgb,var(--ok) 14%,transparent)}
.warn{background:color-mix(in srgb,var(--warn) 16%,transparent)}
.bad{background:color-mix(in srgb,var(--bad) 14%,transparent)}
.tag{font-size:12px;padding:1px 6px;border-radius:99px;border:1px solid var(--line);
color:var(--muted);white-space:nowrap}
.list{list-style:none;margin:0;padding:0}
.list li{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:10px 0;
border-top:1px solid var(--line)}
.list .info{min-width:0;overflow-wrap:anywhere}
.row{display:flex;gap:6px}
pre{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px;
font-size:12px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
summary{cursor:pointer}
</style>
</head>
<body>
<main>
<div class="panel">
  <h1>Link a card</h1>
  <div class="muted" id="status">Loading...</div>
  <ol class="steps">
    <li id="s1"><span class="n">1</span><div class="body"><b>Place the card on the box</b>
      <div class="muted" id="cardText"></div></div></li>
    <li id="s2"><span class="n">2</span><div class="body">
      <b>Start its content in the Music Assistant app</b>
      <div class="muted">On the box's player: a playlist, album, single track, audiobook or
      radio station.</div>
      <div id="pick"></div><div class="verdict" id="verdict"></div></div></li>
    <li id="s3"><span class="n">3</span><div class="body"><b>Link</b>
      <div class="muted" style="margin:4px 0 8px">The card will play what step 2 shows.</div>
      <input id="label" maxlength="LABEL_MAX" placeholder="Label, e.g. the figure (optional)">
      <button class="primary" id="link" disabled>Link card</button>
      <div class="verdict" id="result"></div></div></li>
  </ol>
</div>
<div class="panel">
  <h2>Cards</h2>
  <div class="muted" id="empty">No cards yet.</div>
  <ul class="list" id="cards"></ul>
</div>
<div class="panel">
  <details><summary class="muted">What Music Assistant reports</summary>
  <pre id="raw"></pre></details>
</div>
</main>
<script>
const TYPES = TYPE_NAMES_JSON;
const $ = id => document.getElementById(id);
let state = null, busy = false, cardsKey = '';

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

async function post(path, body) {
  const r = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
                               body: JSON.stringify(body)});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

function render() {
  const s = state, on = s.on_reader, d = s.detection;
  $('status').textContent = 'Music Assistant ' + (s.ma_connected ? 'connected' : 'not connected')
    + ' \\u00b7 ' + (s.reader_present ? 'reader ready' : 'no reader');
  $('cardText').textContent = !on
    ? 'Put the new card (or a figure) on the box. An unknown card plays nothing.'
    : on.card
    ? 'Card ' + on.uid + ' is on the box, linked to ' + title(on.card)
      + ' (' + TYPES[on.card.type] + '). Linking again replaces that.'
    : 'Card ' + on.uid + ' is on the box, not linked yet.';
  const pick = $('pick');
  pick.replaceChildren();
  if (d.linkable) {
    pick.append(el('b', d.name), ' ', el('span', TYPES[d.type] || d.type, 'tag'));
    show('verdict', d.warning, d.warning ? 'warn' : '');
  } else {
    show('verdict', d.reason, on ? 'bad' : '');
  }
  $('s1').className = on ? 'done' : 'current';
  $('s2').className = !on ? 'todo' : d.linkable ? 'done' : 'current';
  $('s3').className = on && d.linkable ? 'current' : 'todo';
  const button = $('link');
  button.textContent = on && on.card ? 'Replace link' : 'Link card';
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
    if (card.uid === onUid) info.append(' ', el('span', 'on the box', 'tag'));
    const details = [card.uid, TYPES[card.type] || card.type].concat(card.label ? [card.name] : []);
    info.append(el('div', details.join(' \\u00b7 '), 'muted'));
    const rename = el('button', 'Rename'), remove = el('button', 'Remove');
    const row = el('div', undefined, 'row');
    rename.onclick = () => act('api/rename', card, () => {
      const label = prompt('Label (empty removes it)', card.label || '');
      return label === null ? null : {uid: card.uid, label};
    });
    remove.onclick = () => act('api/remove', card, () =>
      confirm('Remove the link of ' + title(card) + '?') ? {uid: card.uid} : null);
    row.append(rename, remove);
    li.append(info, row);
    return li;
  }));
}

async function act(path, card, ask) {
  const body = ask();
  if (!body) return;
  try { await post(path, body); show('result', ''); }
  catch (e) { show('result', e.message, 'bad'); }
  refresh();
}

$('link').onclick = async () => {
  const on = state && state.on_reader;
  if (!on) return;
  busy = true; $('link').disabled = true;
  const body = {uid: on.uid}, label = $('label').value.trim();
  if (label) body.label = label;
  try {
    const r = await post('api/link', body);
    const text = 'Linked: ' + title(r.card) + (r.warning ? '. ' + r.warning : '');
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
    $('status').textContent = 'The box does not answer.';
  }
}
(async function poll() { await refresh(); setTimeout(poll, 1000); })();
</script>
</body>
</html>
""".replace("TYPE_NAMES_JSON", json.dumps(TYPE_NAMES)).replace("LABEL_MAX", str(LABEL_MAX))
