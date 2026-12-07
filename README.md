# nfc-player

A Toniebox-style player: put a figure on the box and its music, audiobook or radio station plays through [Music Assistant](https://music-assistant.io/); lift it and playback stops.

- **Work:** [issues](https://github.com/sir-toby/nfc-player/issues), slices under [#1](https://github.com/sir-toby/nfc-player/issues/1).

**Status:** card on plays, card off stops after a debounce, music resumes per card ([#6](https://github.com/sir-toby/nfc-player/issues/6)), end of content per type ([#9](https://github.com/sir-toby/nfc-player/issues/9)), the MA app can take over ([#10](https://github.com/sir-toby/nfc-player/issues/10)). No buttons or link page yet.

## Shape

One `asyncio` process (`src/nfc_player/`):

| Module | Job |
|---|---|
| `reader.py` | pyscard's `CardMonitor` + `ReaderMonitor` (threads) → `CardOn` / `CardOff` / `ReaderStatus` events. Reads only the UID (`FF CA 00 00 00`); switches the ACR1552U buzzer off on every reader that appears |
| `cards.py` | `/data/cards.yaml`: UID → `type`, `uri`, `name`, `label`. Re-read when its mtime changes |
| `player.py` | What an event does: card on → play or resume, card off → debounce, then save position + stop; different card → swap at once; unknown card → log only; queue update → follow the card's content, see it end, detach the card when the MA app takes over |
| `state.py` | `/data/state.json`: position per music card (and "ended" flags), written atomically on events only |
| `music.py` | The MA WebSocket, reconnected with backoff; play/resume with repeat mode and autoplay off, stop, the queue position from the client's cache; the target queue's updates → `QueueChanged` events on the same queue as the reader's |
| `health.py` | `GET /health` on port 8080 |

## Configuration

Environment variables; [`.env.example`](.env.example) lists them.

| Variable | Default | |
|---|---|---|
| `MA_URL` | – (required) | Music Assistant WebSocket, e.g. `ws://<ma-host>:8095/ws` |
| `MA_TOKEN` | – (required) | Long-lived token of the dedicated MA user |
| `MA_PLAYER_ID` | – (required) | The one target player |
| `NFC_PLAYER_DATA` | `/data` | Holds `cards.yaml` and `state.json` |
| `CARD_REMOVE_DEBOUNCE_SECONDS` | `2` | A card lifted and put back within this time changes nothing |
| `RESUME_WINDOW_MINUTES` | `30` | A music card placed again within this time resumes, later it starts over |
| `ON_END_PLAYLIST` | `repeat` | What happens when a playlist runs out: `repeat` (MA repeat mode *all*) or `stop` (repeat *off*) |
| `ON_END_ALBUM` | `stop` | The same for albums |
| `ON_END_TRACK` | `stop` | The same for single tracks |
| `ON_END_AUDIOBOOK` | `stop` | The same for audiobooks. Radio has no setting: a station does not end |
| `HTTP_PORT` | `8080` | `/health` |
| `LOG_LEVEL` | `INFO` | |
| `INPUT_GID` | – | Host `input` gid, joined by the service (entrypoint) |

## cards.yaml

See [`cards.example.yaml`](cards.example.yaml). UIDs are upper-case hex; `04:a1:…` is accepted too. A card placed but not listed logs `unknown card <UID>`, which is the way to find a new card's UID. An invalid file keeps the last good mapping and logs the error.

## What a card does

| | |
|---|---|
| Card lifted | Playback continues for `CARD_REMOVE_DEBOUNCE_SECONDS`. Back in time: nothing happens. Otherwise: position saved (music only), then stop |
| Other linked card placed meanwhile | Swap at once: the old card's position is saved, the new card plays |
| Music (`playlist`, `album`, `track`) | Last played less than `RESUME_WINDOW_MINUTES` ago: same queue item and second. Otherwise from the start |
| `audiobook` | Played again; Audiobookshelf keeps the position |
| `radio` | Played again (live) |
| Every start | The queue's repeat mode is set per `ON_END_*` (the MA app may have changed it), MA's autoplay ("don't stop the music") is switched off |
| Content ran out (`stop`) | Playback ends; the card is still attached. Next placement starts at the top, a finished audiobook too (once, overriding Audiobookshelf's position at the end) |
| Other music started in the MA app | Last action wins: the card is detached. Its last position seen in the queue is saved; lifting it does nothing; placing it again resumes as usual. Pause, skip and volume from the app are simply adopted |
| Unknown card | Logged only. Not a swap: a pending debounce runs out and stops as usual |
| Service starts (deploy, restart) with a card on the reader | Card events wait until MA is connected, then run in order. If MA still plays that card's content, it is adopted without a command; otherwise it plays or resumes as usual |
| Service stops within the debounce | The removal takes effect at once: position saved, then stop |

Resume is `play_media(replace)` followed by `play_index(index, seek_position)`, so the first item may sound for a moment. With shuffle on in MA, the saved index points at a different item.

## state.json

Written by the service only, next to `cards.yaml`; no need to edit it. Format and rules in [`state.py`](src/nfc_player/state.py):

```json
{"version": 1, "positions": {"04A1B2C3D4E580": {"uri": "library://playlist/12", "index": 3, "elapsed": 61.5, "played_at": 1796572800.0}}}
```

- Written only when a card leaves for good, is swapped or detached, or its content ends, never periodically (SD card), and atomically (temp file + `os.replace`).
- `"ended": true` (optional) marks content that ran to its end: the next placement starts at the top. Files without it load as before.
- If the queue no longer plays the card's content at that moment (changed in the MA app), the last saved position is kept.
- A position whose `uri` differs from the card's current `uri` in `cards.yaml` is ignored.
- A missing or invalid file means "no positions" and is logged; the next save rewrites it.

## Health

`GET /health` → `{"ma": bool, "reader": bool}`. 200 while the loop answers and MA is connected or has been down for less than 2 minutes, else 503. A missing reader does not fail the status code.

## Image

- Debian trixie, `pcscd` + `libccid` + `python3-pyscard` from Debian, the rest in a venv.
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
2. **Data directory** owned by uid 1000, with a `cards.yaml` in it: `sudo mkdir -p data && sudo chown 1000:1000 data`.
3. **Music Assistant token:** a dedicated MA user, long-lived token from *Settings → Profile*. It expires after 365 days.
4. `cp .env.example .env` and fill it in, then:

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
    device_cgroup_rules:
      - 'c 189:* rmw'             # USB; a replugged reader comes back without a recreate
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"]
```

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest && .venv/bin/ruff check . && .venv/bin/ruff format --check .
```

pyscard is not needed for the tests: `reader.py` imports it only in `Reader.start()`.

## To verify on the hardware

- [ ] The buzzer-off escape command (`E0 00 00 21 01 <behaviour>`, bits 3–5 cleared). From ACS's [ACR1552U reference manual](https://www.acs.com.hk/en/download-manual/13474/REF-ACR1552U-Series-1.09.pdf) 1.09, 6.2.10; not yet tried on the device.
- [ ] The beep stays off after a replug (the service re-sends it whenever the reader appears).
- [ ] Removal latency (estimated 0.25–0.9 s).
- [ ] Replugging the reader keeps cards working without a container restart.
- [ ] A finished Audiobookshelf book starts at 0: `play_media(start_position=0)` (schema 102+), else `play_index(0, seek_position=0)` after `play_media`.
- [ ] Takeover and end detection need the queue to report the card's URI (as a source, the current item or its album/playlist). A card whose URI never shows there is never detached and its end goes unnoticed; lifting it still stops.
