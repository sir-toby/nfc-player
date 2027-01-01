# nfc-player

A Toniebox-style player: put a figure on the box and its music, audiobook, radio station or voice message plays through [Music Assistant](https://music-assistant.io/); lift it and playback stops.

- **Work:** [issues](https://github.com/sir-toby/nfc-player/issues), slices under [#1](https://github.com/sir-toby/nfc-player/issues/1).
- **Enclosure:** 3D model, print files and measured parts in [`enclosure/`](enclosure/).

**Status:** tag on plays, tag off stops after a debounce, music resumes per tag ([#6](https://github.com/sir-toby/nfc-player/issues/6)), end of content per type ([#9](https://github.com/sir-toby/nfc-player/issues/9)), the MA app can take over ([#10](https://github.com/sir-toby/nfc-player/issues/10)). Tags are linked on the service's own page ([link page](#link-page), [#11](https://github.com/sir-toby/nfc-player/issues/11)), or get a recorded message ([voice figures](#voice-figures), [#18](https://github.com/sir-toby/nfc-player/issues/18)). [Buttons](#buttons) for volume and next/previous track ([#7](https://github.com/sir-toby/nfc-player/issues/7)) or audiobook chapter ([#8](https://github.com/sir-toby/nfc-player/issues/8)).

## Shape

One `asyncio` process (`src/nfc_player/`):

| Module | Job |
|---|---|
| `buttons.py` | The USB buttons (evdev): volume steps with hold-repeat, next/previous; reopens the device after a replug |
| `reader.py` | pyscard's `CardMonitor` + `ReaderMonitor` (threads) → `TagOn` / `TagOff` / `ReaderStatus` events. Reads only the UID (`FF CA 00 00 00`); switches the ACR1552U buzzer off on every reader that appears |
| `tags.py` | `/data/tags.yaml`: UID → `type`, `uri`, `name`, `label`. Written by the link page, re-read when it changes on disk |
| `player.py` | What an event does: tag on → play or resume, tag off → debounce, then save position + stop; different tag → swap at once; unknown tag → log only; queue update → follow the tag's content, see it end, detach the tag when the MA app takes over |
| `power.py` | The [on/off switch](#on-and-off): the marker file `/data/switched-off`, `PowerChanged` events, presses dropped while off |
| `state.py` | `/data/state.json`: position per music tag (and "ended" flags), written atomically on events only |
| `music.py` | The MA WebSocket, reconnected with backoff; play/resume with repeat mode, autoplay and shuffle off, stop, volume steps, track skips and audiobook chapter seeks, the queue position from the client's cache; the target queue's updates → `QueueChanged` events on the same queue as the reader's |
| `detect.py` | What the link page would link: the target queue's state → content or refusal |
| `linkpage.py` | The link page and its JSON API, on the same port as `/health` |
| `voice.py` | Voice messages in `/data/voice/`: sniffing, atomic writes, deleting files no tag points to |
| `health.py` | `GET /health` on port 8080 |

## Configuration

Environment variables; [`.env.example`](.env.example) lists them.

| Variable | Default | |
|---|---|---|
| `MA_URL` | – (required) | Music Assistant WebSocket, e.g. `ws://<ma-host>:8095/ws` |
| `MA_TOKEN` | – (required) | Long-lived token of the dedicated MA user |
| `MA_PLAYER_ID` | – (required) | The one target player |
| `NFC_PLAYER_DATA` | `/data` | Holds `tags.yaml`, `state.json`, `voice/` and, while [off](#on-and-off), `switched-off` |
| `TAG_REMOVE_DEBOUNCE_SECONDS` | `2` | A tag lifted and put back within this time changes nothing. |
| `RESUME_WINDOW_MINUTES` | `30` | A music tag placed again within this time resumes, later it starts over |
| `ON_END_PLAYLIST` | `repeat` | What happens when a playlist runs out: `repeat` (MA repeat mode *all*) or `stop` (repeat *off*) |
| `ON_END_ALBUM` | `stop` | The same for albums |
| `ON_END_TRACK` | `stop` | The same for single tracks and voice messages |
| `ON_END_AUDIOBOOK` | `stop` | The same for audiobooks. Radio has no setting: a station does not end |
| `HTTP_PORT` | `8080` | `/health` and the link page |
| `VOICE_BASE_URL` | – | The address Music Assistant reaches this service at, e.g. `http://<box>:8080`. Unset: [voice figures](#voice-figures) are off |
| `NFC_PLAYER_BUTTONS` | – | The [buttons](#buttons)' input device, a `/dev/input/by-id/…` path. Unset: no buttons |
| `BUTTON_PREV` | `288` | Key code of the previous-track button |
| `BUTTON_NEXT` | `289` | Key code of the next-track button |
| `BUTTON_VOL_DOWN` | `290` | Key code of the volume-down button |
| `BUTTON_VOL_UP` | `291` | Key code of the volume-up button |
| `LOG_LEVEL` | `INFO` | |
| `INPUT_GID` | – | Host `input` gid, joined by the service (entrypoint); needed to read the buttons |

## tags.yaml

Owned by the service: the [link page](#link-page) writes it. See [`tags.example.yaml`](tags.example.yaml) for the format. UIDs are upper-case hex; `04:a1:…` is accepted too. A hand edit still works (no restart needed); an invalid file keeps the last good mapping and logs the error, and the link page refuses to write until it is fixed.

Writes are atomic (temp file in the same directory, fsync, `os.replace`) and serialized; the next tag placed sees a new link at once.

An older `cards.yaml` (the name before the rename) is not read; re-link the figures on the link page.

## What a tag does

| | |
|---|---|
| Tag lifted | Playback continues for `TAG_REMOVE_DEBOUNCE_SECONDS`. Back in time: nothing happens. Otherwise: position saved (music only), then stop |
| Other linked tag placed meanwhile | Swap at once: the old tag's position is saved, the new tag plays |
| Music (`playlist`, `album`, `track`) | Last played less than `RESUME_WINDOW_MINUTES` ago: same queue item and second. Otherwise from the start |
| `audiobook` | Played again; Audiobookshelf keeps the position |
| `radio` | Played again (live) |
| `voice` | Always from the start; nothing saved in `state.json`. Repeats per `ON_END_TRACK` |
| Every start | The queue's repeat mode is set per `ON_END_*` (the MA app may have changed it), MA's autoplay ("don't stop the music") and shuffle are switched off. Shuffle switched on in the MA app afterwards stays on until the next start |
| Content ran out (`stop`) | Playback ends; the tag is still attached. Next placement starts at the top, a finished audiobook too (once, overriding Audiobookshelf's position at the end) |
| Other music started in the MA app | Last action wins: the tag is detached. Its last position seen in the queue is saved; lifting it does nothing; placing it again resumes as usual. Pause, skip and volume from the app are simply adopted |
| Unknown tag | Logged only. Not a swap: a pending debounce runs out and stops as usual |
| Service starts (deploy, restart) with a tag on the reader | Tag events wait until MA is connected, then run in order. If MA still plays that tag's content, it is adopted without a command; otherwise it plays or resumes as usual |
| Service stops within the debounce | The removal takes effect at once: position saved, then stop |

Resume is `play_media(replace)` followed by `play_index(index, seek_position)`, so the first item may sound for a moment. The index counts in the playlist's own order. If shuffle was switched on in the MA app while the figure played, the saved index belongs to the shuffled order, so resuming can land on a different track.

Shuffle is switched off with `play_media(shuffle=False)`, which needs an MA server with schema 51 or newer.

## Buttons

Four buttons on a USB encoder that reports as a joystick (a "Zero Delay" arcade encoder: inputs 1–4 are the key codes 288–291, `BTN_TRIGGER` … `BTN_TOP`). Any input device with key events works.

| Button | What it does |
|---|---|
| Volume up / down | One volume step on the player (MA's `players/cmd/volume_up` or `volume_down`), also with nothing playing. Held: one step on press, then one every 300 ms until released |
| Next | The next track; on the last track, the first one. In an audiobook: the next chapter; in the last chapter, the first one |
| Previous | Always the track before, however long the current one has played. On the first track it restarts that track (no jump to the end). In an audiobook: back to the start of the current chapter if it has played for more than 5 s, else the chapter before |

- Next and previous act on press, only while a **track** (music, a voice message) or an **audiobook** plays, whether a figure or the MA app started it. A track: a jump to that queue index at second 0. Paused, ended or empty: ignored. Radio and podcast episodes: nothing.
- An audiobook is one queue item, so a chapter is a seek within it (MA's `player_queues/seek`) to the chapter's start. The chapters come from the book's metadata in MA (`metadata.chapters`); `current_chapters` in `GET /api/state` shows how many MA reports for what plays now. A book without chapters jumps 5 minutes back (not before the start) or forward; a forward jump that would reach the end is ignored (`no chapters, ±5 min would pass the end` in the log), so a press never ends the book.
- A figure's resume position follows the skip: the box reads where the queue is when the figure is lifted.
- **The mapping is set per box**, in the environment (`BUTTON_*`): which code does what depends on where the buttons sit on the enclosure. The defaults (288 previous, 289 next, 290 volume down, 291 volume up) are only a starting point. Two buttons on one code, or a code that is not a number from 1 to 767, stop the service at start with an error. To find a button's code, press it and look for `unmapped button <code>` in the log (set a `BUTTON_*` to an unused code first if all four are mapped).
- Only key events count. The encoder's other events (a constant stream of `EV_ABS` from its unconnected analog inputs, an `EV_MSC` scan code before every key) are dropped without logging. It sends no key autorepeat; the 300 ms repeat is the service's own.
- A missing or unplugged device is logged once and opened again every 2 s: replugging the encoder needs no restart. Without the device the service runs as before; `/health` shows `"buttons": false`.
- The container needs the device and read access to it: `/dev/input` mounted (a directory, so the `by-id` link still works after a replug), the input major `13` in `device_cgroup_rules`, and `INPUT_GID` set to the host's `input` group (see [Running it](#running-it)).

## On and off

**Ausschalten** at the top of the [link page](#link-page) makes the box ignore the reader and the [buttons](#buttons). Whatever plays keeps playing; the page still sees the figure on the box and can link it.

| | |
|---|---|
| Figure placed, swapped or lifted while off | Nothing changes |
| Switched on (**Einschalten**), same figure still on the box | Playback continues, the figure works as before |
| Switched on, figure lifted meanwhile | Its music plays on; the position saved is the one when it was lifted. Stop the music in the MA app, or place a figure and lift it |
| Switched on, a linked figure placed or put back meanwhile | Nothing playing: it starts, as if just placed. Its own music still playing: that continues. Other music playing, from the MA app or from the figure before: that continues; lift the figure and place it again to start it |
| Switched on after a restart or a reader reconnect while off | The figure on the box counts as placed meanwhile |
| The switch can't be stored (disk full, read-only) | The page shows an error and nothing changes |
| Restart, deploy, power cut | It stays off: the empty file `switched-off` in the data directory marks it |

`/health` keeps reporting the reader and the buttons as devices.

## Link page

`http://<box>:8080/` on the LAN, made for a phone. No login, no playback control, no search: the Music Assistant app is the picker.

1. Put the tag on the box. *Auf der Box* shows it: no figure, a new (unlinked) one with an optional label field, or a linked one with what it plays and **Umbenennen** (rename).
2. In the MA app, start what the tag should play on the box's player (`MA_PLAYER_ID`). *Music Assistant spielt* shows live what is playing.
3. Press **„…“ mit dieser Figur verknüpfen** (link "…" to this figure). Notes above the button say why it can't be linked yet, that a linked tag already plays this, or which link it replaces; replacing keeps the label.

Below, *Deine Figuren* lists the tags, renames them (`label`) and removes them; tag IDs and the raw queue are under *Technische Details*. The page asks again on the server at the moment of linking: the tag must still lie on the box and the queue must still be linkable; type, URI and name always come from MA, never from the browser.

What is linked depends on the target queue:

| MA queue | Linked as |
|---|---|
| Exactly one playlist or album source | That playlist or album. Warns if items were added on top (judged from the items' origin); only the playlist/album is linked |
| No source, one item | That track, audiobook or radio station |
| Several sources, or several loose items | **Refused**: "Save it as a playlist in Music Assistant first, then play that playlist." While a track plays (usually one track appended to an old queue), the reason instead says how to play only that track ("play now, replace the queue") |
| Dynamic (`is_dynamic`: dynamic playlist, provider station, endless mix) | **Refused**: no fixed content. "Play a playlist, album, track, audiobook or radio station instead." |
| Empty, or no queue | **Refused**: start something in the MA app first |
| Anything else (artist, podcast episode, …) | **Refused**: that type can't be linked |

The rule lives in [`detect.py`](src/nfc_player/detect.py) as a pure function on a queue snapshot.

API (JSON; the page uses it, `curl` works too):

| | |
|---|---|
| `GET /api/state` | Tag on the reader (UID, linked tag or `null`), the detection result, a raw view of the queue fields the rule reads (`sources`, `items`, `current`, `current_origin`, `is_dynamic`, `item_origins`, …; also `current_chapters`, the chapters MA reports for the current item, `null` if none) and all tags (a voice tag with `voice_file`, its path for the preview); `voice`: whether voice figures are on. Never contains the MA token; `user:password@` in URLs is masked |
| `POST /api/link` | `{"uid": "04…", "label": "optional"}`: links the tag on the reader to what the queue holds now. 409 if that tag is not on the box or the queue is refused |
| `POST /api/rename` | `{"uid": "04…", "label": "…"}`; empty label removes it |
| `POST /api/remove` | `{"uid": "04…"}` |
| `POST /api/power` | `{"on": false}` or `{"on": true}`: [on/off](#on-and-off); `on` in `GET /api/state` shows it |
| `POST /api/voice` | multipart: `uid`, `file`, optional `name` (default „Sprachnachricht“) and `label` (a new figure only). See [voice figures](#voice-figures) |
| `GET /voice/<file>` | A stored message, for MA and the page's preview. Only names the service generated |

POSTs must have `Content-Type: application/json` (`/api/voice`: `multipart/form-data`) and, where the browser sends them, a same-origin `Origin` / `Sec-Fetch-Site`: a foreign web page can't make a browser on the LAN change tags. There is no login on purpose; anyone on the LAN can reach the port.

## Voice figures

A figure that plays a voice message: recorded on the link page or uploaded there (e.g. a voice note from a messenger). One message per figure; a new one replaces the old. Needs `VOICE_BASE_URL`.

- **Figure on the box** (new, linked to music, or already a voice figure): **Sprachnachricht aufnehmen oder hochladen** below the link button. A music link is replaced, with the same note as a relink; the label stays.
- **Figure not on the box:** a voice figure in *Deine Figuren* has **Nachricht ersetzen**. A new voice figure has to lie on the box once.
- The dialog records (**Aufnehmen**) or takes a file (**Datei hochladen**), plays it back on the phone, and saves it under an optional name. Recording needs a secure context: open the page over HTTPS (a reverse proxy); over plain `http://<box>:8080` only upload is offered. The page plays messages on the phone only, never on the box.

| | |
|---|---|
| File | `/data/voice/<random id>.<ext>`, next to `tags.yaml`. The extension comes from the first bytes: Ogg, WebM/Matroska, MP4/M4A, AAC (ADTS, e.g. Signal), MP3, WAV, FLAC; anything else is refused. Max 20 MB, checked while the upload streams in. No transcoding: MA decodes it with ffmpeg |
| tags.yaml | `type: voice`, `uri: builtin://track/<VOICE_BASE_URL>/voice/<file>`, `name` = the message's name |
| Writes | The file goes to a temp name, fsync, rename; then `tags.yaml`. If that fails, the new file is deleted. A file no tag points to is deleted after each change and once at startup |
| Serving | `GET /voice/<file>`, no login, like the rest of the page; MA fetches the message from there, so `VOICE_BASE_URL` must be an address the MA host reaches. It can't be taken from the request: the phone may come through a proxy MA can't reach |

Why `builtin://track/…`: MA (2.10) takes a plain `http://` URL without music tags for a *sound effect*, which never ends, so the end of content would never be seen. The `track` prefix makes it a track; the queue then reports the end like any other track.

## state.json

Written by the service only, next to `tags.yaml`; no need to edit it. Format and rules in [`state.py`](src/nfc_player/state.py):

```json
{"version": 1, "positions": {"04A1B2C3D4E580": {"uri": "library://playlist/12", "index": 3, "elapsed": 61.5, "played_at": 1796572800.0}}}
```

- Written only when a tag leaves for good, is swapped or detached, or its content ends, never periodically (SD card), and atomically (temp file + `os.replace`).
- `"ended": true` (optional) marks content that ran to its end: the next placement starts at the top. Files without it load as before.
- If the queue no longer plays the tag's content at that moment (changed in the MA app), the last saved position is kept.
- A position whose `uri` differs from the tag's current `uri` in `tags.yaml` is ignored.
- A missing or invalid file means "no positions" and is logged; the next save rewrites it.

## Health

`GET /health`:

```json
{"ma": true, "reader": true, "buttons": true, "token_days_left": 287}
```

- `ma`: connected to Music Assistant right now.
- `reader`: the NFC reader is plugged in and seen by pcscd.
- `buttons`: `true` while the [buttons](#buttons)' input device is open, `false` while `NFC_PLAYER_BUTTONS` is set but the device is missing or unreadable, `null` when it is not set.
- `token_days_left`: whole days until `MA_TOKEN` expires, rounded down; negative once it has expired, `null` if the token carries no expiry date. MA's long-lived tokens are JWTs whose `exp` claim is the expiry (365 days after creation, never renewed), so it is read from the token itself; no extra setting. Below 30 days the service also logs a warning once a day.

The status code is 200 while the loop answers and MA is connected or has been down for less than 2 minutes, else 503. Only that drives the Docker healthcheck: a missing reader or buttons, or an expiring token, shows in the JSON, for an external monitor to alert on, but does not mark the container unhealthy.

## Image

- Debian trixie, `pcscd` + `libccid` + `python3-pyscard` + `python3-evdev` from Debian, the rest in a venv.
- The entrypoint starts `pcscd --foreground --disable-polkit` as root and the service as uid 1000 (`setpriv`). If either exits, the container exits.
- `ifdDriverOptions=0x0001` is set in libccid's `Info.plist` at build time, so the buzzer-off escape command is allowed.
- CI builds the arm64 image on every push. A push to `main` publishes `ghcr.io/sir-toby/nfc-player:latest` and `:<git sha>`; a tag `vX.Y.Z` publishes `:X.Y.Z`.

## Running it

1. **Blacklist the kernel NFC driver** on the host; it claims the reader before pcscd can:
   ```sh
   printf 'blacklist pn533_usb\nblacklist pn533\nblacklist nfc\n' | sudo tee /etc/modprobe.d/blacklist-nfc.conf
   sudo modprobe -r pn533_usb pn533 nfc
   ```
   Check: `lsmod | grep pn533` prints nothing. Do not run `pcscd` on the host as well.
2. **Data directory** owned by uid 1000 (the link page creates `tags.yaml` in it): `sudo mkdir -p data && sudo chown 1000:1000 data`.
3. **Buttons** (optional): find the encoder under `/dev/input/by-id/` (e.g. `…-event-joystick`) for `NFC_PLAYER_BUTTONS`, and the host's `input` gid for `INPUT_GID`: `getent group input | cut -d: -f3`.
4. **Music Assistant token:** a dedicated MA user, long-lived token from *Settings → Profile*. It expires after 365 days; `/health` counts down (`token_days_left`).
5. `cp .env.example .env` and fill it in, then:

```yaml
services:
  nfc-player:
    image: ghcr.io/sir-toby/nfc-player:latest
    restart: unless-stopped
    env_file: .env
    ports:
      - "8080:8080"
    volumes:
      - ./data:/data              # a directory, not single files: the atomic rename needs it
      - /dev/bus/usb:/dev/bus/usb
      - /dev/input:/dev/input     # buttons; a directory, so a replugged encoder shows up
    device_cgroup_rules:
      - 'c 189:* rmw'             # USB; a replugged reader comes back without a recreate
      - 'c 13:* rmw'              # input devices (buttons), the same for a replugged encoder
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"]
```

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
git config core.hooksPath .githooks
PATH=.venv/bin:$PATH scripts/check
```

`scripts/check` runs format, lint, type check and tests; CI and the pre-push hook run the same script. The rules are in [`CODING_STANDARDS.md`](CODING_STANDARDS.md).

pyscard and evdev are not needed for the tests: `reader.py` imports pyscard only in `Reader.start()`, `buttons.py` imports evdev only to open the real device.

## To verify on the hardware

- [ ] The buzzer-off escape command (`E0 00 00 21 01 <behaviour>`, bits 3–5 cleared). From ACS's [ACR1552U reference manual](https://www.acs.com.hk/en/download-manual/13474/REF-ACR1552U-Series-1.09.pdf) 1.09, 6.2.10; not yet tried on the device.
- [ ] The beep stays off after a replug (the service re-sends it whenever the reader appears).
- [ ] Removal latency (estimated 0.25–0.9 s).
- [ ] Replugging the reader keeps tags working without a container restart.
- [ ] A finished Audiobookshelf book starts at 0: `play_media(start_position=0)` (schema 102+), else `play_index(0, seek_position=0)` after `play_media`.
- [ ] Takeover and end detection need the queue to report the tag's URI (as a source, the current item or its album/playlist). A tag whose URI never shows there is never detached and its end goes unnoticed; lifting it still stops.

- [ ] Voice figures (#18): a message recorded over HTTPS on a phone plays to the end and stops; a replaced message plays the new one; a messenger `.opus` upload plays. (Seen against MA 2.10.15: the queue's current item reports the `builtin://track/…` URI unchanged and `ended` at the end, so lifting, takeover and end detection follow it.)

- [x] Buttons (#7): all four work on the box; holding volume repeats and stops on release; replugging the encoder keeps them working without a restart. (Tested on the box on 2026-12-14.)
- [ ] Audiobook chapters (#8): with an Audiobookshelf book playing, `current_chapters` in `GET /api/state` is a number (else MA delivers no chapters on the queue item and every book jumps ±5 min); next/previous land on chapter starts.

## To verify against the running MA

- [ ] The link rule, read from MA server 2.10.5 source, not yet checked against the running server (2.10.15, schema 65). For each kind below: start it on the target player in the MA app, open *What Music Assistant reports* on the link page (or `GET /api/state`) and check that `detection` is right, then adjust [`detect.py`](src/nfc_player/detect.py) if not:
  1. a library playlist
  2. an album
  3. a single track
  4. an Audiobookshelf audiobook
  5. a Spotify playlist
  6. a radio station
  7. a hand-built queue (several tracks added one by one) → refused
  8. a dynamic playlist / endless mix → refused
- [ ] Whether the server reports `origin` on queue items; without it the "added on top" warning never shows (`item_origins` is then all `(none)`).
