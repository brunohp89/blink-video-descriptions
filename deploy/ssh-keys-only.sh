#!/usr/bin/env bash
# SSH with keys only: no passwords, no root login. Run once, after logging in with a
# key at least once (docs/OPERATIONS.md, "SSH with keys"):
#   sudo bash /opt/blink-describer/deploy/ssh-keys-only.sh [user]
# It refuses while the user has no authorized key or no key login in the last 7 days,
# so that it cannot lock you out. Sessions already open stay open.
# Undo: sudo rm /etc/ssh/sshd_config.d/00-keys-only.conf && sudo systemctl reload ssh
set -euo pipefail

USER_NAME=${1:-${SUDO_USER:-}}
CONF=/etc/ssh/sshd_config.d/00-keys-only.conf

if [[ $EUID -ne 0 ]]; then echo "Run with sudo." >&2; exit 1; fi
if [[ -z $USER_NAME || $USER_NAME == root ]]; then
  echo "Name the user who logs in: sudo bash $0 <user>" >&2; exit 1
fi
HOME_DIR=$(getent passwd "$USER_NAME" | cut -d: -f6)
KEYS="$HOME_DIR/.ssh/authorized_keys"

if ! grep -qE '^(ssh-|ecdsa-|sk-)' "$KEYS" 2>/dev/null; then
  echo "No key in $KEYS: add yours first, passwords stay on." >&2; exit 1
fi
if ! journalctl -u ssh --since "-7d" -o cat --no-pager \
    | grep -q "^Accepted publickey for $USER_NAME from"; then
  echo "No key login by $USER_NAME in the last 7 days: log in once with the key" \
       "(it must not ask for the account password), then run this again." >&2
  exit 1
fi

# sshd keeps the first value it reads for each option, and reads the drop-ins in name
# order: 00- wins over 50-cloud-init.conf, which turns passwords on.
cat > "$CONF" <<'EOF'
# Written by deploy/ssh-keys-only.sh: keys only, no root login.
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
EOF
chmod 644 "$CONF"

if ! sshd -t; then
  rm -f "$CONF"
  echo "sshd rejected the configuration: nothing changed." >&2; exit 1
fi
systemctl reload ssh
sshd -T | grep -E '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin) '
echo "Done: SSH accepts keys only. Keep this session open and try a new login first."
