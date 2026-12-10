#!/usr/bin/env bash
# One-off hardening of an existing install (2026-12-10 security review). Run with the
# services stopped:  sudo blinkctl stop && sudo bash deploy/harden.sh
#  - web.env: only the secrets the web app needs (not the GPU agent / LM Studio keys);
#  - data folder: the web app may write the database, not the clip archive;
#  - archive: owned by root, read-only for the web app.
set -euo pipefail

APP=/opt/blink-describer
DATA=/mnt/ssd/blink-describer

if [[ $EUID -ne 0 ]]; then echo "Run with sudo." >&2; exit 1; fi
if systemctl is-active --quiet blink-describer blink-web; then
  echo "Stop the services first: sudo blinkctl stop" >&2; exit 1
fi

grep -E '^(WEB_[A-Z_]+|GEMINI_API_KEY)=' "$APP/.env" > "$APP/web.env"
chown root:root "$APP/web.env" && chmod 600 "$APP/web.env"
echo "web.env: $(cut -d= -f1 "$APP/web.env" | tr '\n' ' ')"

# setgid: new files stay in group blink; sticky: the web app cannot rename or delete
# what root created there (e.g. the clips folder).
chown root:blink "$DATA" && chmod 3770 "$DATA"
chown -R root:blink "$DATA/clips"
find "$DATA/clips" -type d -exec chmod 2750 {} +
find "$DATA/clips" -type f -exec chmod 0640 {} +
for f in "$DATA"/db.sqlite "$DATA"/db.sqlite-wal "$DATA"/db.sqlite-shm; do
  [[ -e $f ]] && chown root:blink "$f" && chmod 0660 "$f"
done
echo "permissions done: $(stat -c '%A %U:%G %n' "$DATA" "$DATA/clips" "$DATA/db.sqlite")"
