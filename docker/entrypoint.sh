#!/bin/bash
# pcscd as root (the reader needs write on its usbfs node), the service as uid 1000.
set -euo pipefail

# --disable-polkit: Debian builds pcscd with polkit, which would refuse the uid-1000 client.
pcscd --foreground --disable-polkit &
pcscd_pid=$!

# pyscard's monitor threads stop for good if pcscd is not up yet.
for _ in $(seq 50); do
  [ -S /run/pcscd/pcscd.comm ] && break
  sleep 0.1
done

if [ -n "${INPUT_GID:-}" ]; then
  groups=(--groups "$INPUT_GID")
else
  groups=(--clear-groups)
fi
setpriv --reuid=1000 --regid=1000 "${groups[@]}" /opt/venv/bin/python -m nfc_player &
service_pid=$!

trap 'kill -TERM "$service_pid" "$pcscd_pid" 2>/dev/null' TERM INT

# Whichever exits first ends the container; the restart policy brings both back.
set +e
wait -n "$pcscd_pid" "$service_pid"
status=$?
kill -TERM "$service_pid" "$pcscd_pid" 2>/dev/null
wait
exit "$status"
