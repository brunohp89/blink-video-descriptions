#!/usr/bin/env bash
# Turn on automatic security updates (Debian security repository) on the Pi. Idempotent.
#   sudo bash deploy/auto-updates.sh
# unattended-upgrades never reboots by itself here: blink-reboot.timer does it at 05:10,
# at a quiet moment and with a notification, when an update needs it. Everything else
# (kernel and firmware from the Raspberry Pi repository, cloudflared, NordVPN,
# TeamViewer) comes from blink-full-upgrade.timer, once a month.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then echo "Run with sudo." >&2; exit 1; fi

apt-get update -q
DEBIAN_FRONTEND=noninteractive apt-get install -y -q unattended-upgrades

# Run daily: refresh the package lists, install, clean the cache weekly.
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'CONF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
CONF

# Our overrides on top of the distribution's 50unattended-upgrades (origins: Debian
# security for this release).
cat > /etc/apt/apt.conf.d/52blink-unattended <<'CONF'
Unattended-Upgrade::Automatic-Reboot "false";
Unattended-Upgrade::Remove-Unused-Kernel-Packages "true";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
Unattended-Upgrade::MinimalSteps "true";
CONF

systemctl enable --now apt-daily.timer apt-daily-upgrade.timer
echo
echo "Automatic updates on. Next runs:"
systemctl list-timers apt-daily.timer apt-daily-upgrade.timer --no-pager | head -3
echo
echo "What would be installed now (dry run):"
unattended-upgrade --dry-run 2>&1 | tail -5 || true
