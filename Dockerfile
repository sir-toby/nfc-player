# nfc-player: pcscd (root) + the service (uid 1000) in one container.
# How to run it: README.md#running-it
FROM debian:trixie-slim

# python3-pyscard from Debian: PyPI has no Linux wheels and building needs swig + headers.
# python3-evdev too (the buttons): its PyPI release is a source build needing gcc + headers.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      pcscd libccid python3 python3-venv python3-pyscard python3-evdev util-linux \
 && rm -rf /var/lib/apt/lists/*

# ifdDriverOptions bit 0 allows escape commands, which the buzzer-off command needs.
RUN plist=/usr/lib/pcsc/drivers/ifd-ccid.bundle/Contents/Info.plist \
 && sed -i '/<key>ifdDriverOptions<\/key>/{n;s/0x[0-9A-Fa-f]*/0x0001/}' "$plist" \
 && grep -A1 '<key>ifdDriverOptions</key>' "$plist" | grep -q 0x0001

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN python3 -m venv --system-site-packages /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir . \
 && /opt/venv/bin/python -c "import smartcard, evdev, music_assistant_client, nfc_player"

COPY docker/entrypoint.sh /entrypoint.sh
ENV NFC_PLAYER_DATA=/data PYTHONUNBUFFERED=1
EXPOSE 8080
ENTRYPOINT ["/entrypoint.sh"]
