# nfc-player

A Toniebox-style player: put a figure on the box and its music, audiobook or radio station plays through [Music Assistant](https://music-assistant.io/); lift it and playback stops.

- **What it does and why:** [app README](https://github.com/sir-toby/self-host/blob/main/home-automation/nfc-player/README.md) in `sir-toby/self-host`.
- **How it runs on the Pi 4:** [stack README](https://github.com/sir-toby/self-host/blob/main/deploy/stacks/nfc-player/README.md).
- **Work:** [issues](https://github.com/sir-toby/nfc-player/issues), slices under [#1](https://github.com/sir-toby/nfc-player/issues/1).

**Status:** tracer bullet ([#4](https://github.com/sir-toby/nfc-player/issues/4)): card on plays, card off stops. No debounce, resume, buttons or link page yet.

## Shape

One `asyncio` process (`src/nfc_player/`):

| Module | Job |
|---|---|
| `reader.py` | pyscard's `CardMonitor` + `ReaderMonitor` (threads) → `CardOn` / `CardOff` / `ReaderStatus` events. Reads only the UID (`FF CA 00 00 00`); switches the ACR1552U buzzer off on every reader that appears |
| `cards.py` | `/data/cards.yaml`: UID → `type`, `uri`, `name`, `label`. Re-read when its mtime changes |
| `player.py` | What an event does: card on → `play_media(replace)`, card off → stop, unknown card → log only |
| `music.py` | The MA WebSocket, reconnected with backoff |
| `health.py` | `GET /health` on port 8080 |

## Configuration

| Variable | Default | |
|---|---|---|
| `MA_URL` | `ws://192.168.178.95:8095/ws` | Music Assistant WebSocket |
| `MA_TOKEN` | – (required) | Long-lived token of the dedicated MA user |
| `MA_PLAYER_ID` | – (required) | The one target player |
| `NFC_PLAYER_DATA` | `/data` | Holds `cards.yaml` |
| `HTTP_PORT` | `8080` | `/health` |
| `LOG_LEVEL` | `INFO` | |
| `INPUT_GID` | – | Host `input` gid, joined by the service (entrypoint) |

## cards.yaml

See [`cards.example.yaml`](cards.example.yaml). UIDs are upper-case hex; `04:a1:…` is accepted too. A card placed but not listed logs `unknown card <UID>`, which is the way to find a new card's UID. An invalid file keeps the last good mapping and logs the error.

## Health

`GET /health` → `{"ma": bool, "reader": bool}`. 200 while the loop answers and MA is connected or has been down for less than 2 minutes, else 503. A missing reader does not fail the status code.

## Image

- Debian trixie, `pcscd` + `libccid` + `python3-pyscard` from Debian, the rest in a venv.
- The entrypoint starts `pcscd --foreground --disable-polkit` as root and the service as uid 1000 (`setpriv`). If either exits, the container exits.
- `ifdDriverOptions=0x0001` is set in libccid's `Info.plist` at build time, so the buzzer-off escape command is allowed.
- CI builds the arm64 image on every push. A tag `vX.Y.Z` pushes `ghcr.io/sir-toby/nfc-player:X.Y.Z`. Before 1.0.0, tag `v1.0.0-rc.N`.

## Running by hand on the Pi

Until the stack exists ([#5](https://github.com/sir-toby/nfc-player/issues/5)). Host prep first: [blacklist the kernel NFC driver](https://github.com/sir-toby/self-host/blob/main/deploy/stacks/nfc-player/README.md#first-run) and create `/srv/apps/nfc-player/data` owned by `1000:1000`.

```sh
docker run --rm -it --name nfc-player \
  -v /dev/bus/usb:/dev/bus/usb --device-cgroup-rule 'c 189:* rmw' \
  -v /srv/apps/nfc-player/data:/data \
  -e MA_TOKEN=… -e MA_PLAYER_ID=… \
  -p 8080:8080 \
  ghcr.io/sir-toby/nfc-player:1.0.0-rc.1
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
