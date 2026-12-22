#!/bin/bash
# Install or upgrade auto-update on this machine. Run with sudo.
set -euo pipefail
cd "$(dirname "$0")"

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo: sudo bash install.sh" >&2
    exit 1
fi
if ! command -v apt-get >/dev/null || ! command -v python3 >/dev/null; then
    echo "This needs apt and python3" >&2
    exit 1
fi

CONF=/etc/auto-update.conf
if [ ! -f "$CONF" ]; then
    echo "Updates can wait while someone is watching Plex. That needs Tautulli."
    echo "Leave the address empty to skip this, for example on the Raspberry Pi."
    read -rp "Tautulli address (e.g. http://localhost:8181): " url
    key=""
    if [ -n "$url" ]; then
        read -rsp "Tautulli API key (hidden as you type): " key
        echo
    fi
    read -rp "Restart this machine by itself when an update needs it? [y/N] " answer
    reboot=no
    case "$answer" in [Yy]*) reboot=yes ;; esac

    # Holds an API key, so only root may read it
    (umask 077; cat > "$CONF" <<CONFIG
# Don't update before this hour (0-23)
EARLIEST_HOUR=4
# Wait while anyone is streaming. Leave empty to skip the check
TAUTULLI_URL=$url
TAUTULLI_API_KEY=$key
# Restart when an update needs it: yes or no
AUTO_REBOOT=$reboot
CONFIG
    )
fi

# Plexbot reads the report in here
install -d -m 755 /var/lib/auto-update
install -m 755 auto_update.py /usr/local/sbin/auto-update
install -m 644 auto-update.service auto-update.path /etc/systemd/system/
# A minute from 5 to 54, so this machine doesn't check at the same moment as everyone else
minute=$((RANDOM % 50 + 5))
minute=$(printf "%02d" "$minute")
sed "s/^OnCalendar=.*/OnCalendar=*:$minute/" auto-update.timer > /etc/systemd/system/auto-update.timer
chmod 644 /etc/systemd/system/auto-update.timer
# needrestart runs inside apt; if it restarted this service the two would wait on each other
mkdir -p /etc/needrestart/conf.d
echo '$nrconf{override_rc}{qr(^auto-update\.service$)} = 0;' > /etc/needrestart/conf.d/auto-update.conf
systemctl daemon-reload

echo
echo "What will be updated each day, along with apt packages:"
/usr/local/sbin/auto-update --check
echo
read -rp "Turn on daily updates? The first one may start right away. [y/N] " answer
case "$answer" in
    [Yy]*)
        # Plexbot asks for an update by leaving a file in here. On the server it does that
        # as the user /off logs in with, so install this while logged in as that user.
        install -d -m 755 -o "${SUDO_USER:-root}" /var/lib/auto-update/requests
        systemctl enable auto-update.timer auto-update.path
        systemctl restart auto-update.timer auto-update.path
        echo "Daily updates are on. It checks at $minute minutes past each hour."
        echo "See what happened with: journalctl -u auto-update"
        ;;
    *) echo "Installed but not turned on. Run this again when you're ready." ;;
esac
