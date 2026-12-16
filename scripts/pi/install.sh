#!/bin/bash
# STG first-boot installer - runs ONCE, as root, on the Pi (started by stg-setup.service, which cloud-init's
# user-data installs on the very first boot). Nothing to type: it waits for Wi-Fi, installs everything,
# runs a self-check and reboots into the assistant (~30 min on a Pi 3B).
#
# Progress + errors go to /boot/firmware/stg-setup-log.txt - if something goes wrong, put the card in a
# laptop and read "stg-setup-log.txt" on the boot drive. A failed run simply tries again on the next boot.
set -uo pipefail
BOOT=/boot/firmware
SETUP=$BOOT/stg-setup
LOG=$BOOT/stg-setup-log.txt
# shellcheck source=/dev/null
. "$SETUP/settings.env"                      # PI_USER, WIFI_COUNTRY
U=${PI_USER:-stg}
HOME_DIR=$(getent passwd "$U" | cut -d: -f6)
APP=$HOME_DIR/diy-alexa
UID_=$(id -u "$U")

exec >>"$LOG" 2>&1
echo
echo "===== STG setup started $(date '+%Y-%m-%d %H:%M:%S') ====="

as_user() {  # run as the assistant's user, with its audio session (PipeWire runs per user)
  runuser -u "$U" -- env HOME="$HOME_DIR" USER="$U" LOGNAME="$U" XDG_RUNTIME_DIR="/run/user/$UID_" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$UID_/bus" STG_UNATTENDED=1 "$@"
}
speak() { command -v espeak-ng >/dev/null && as_user espeak-ng -s 150 "$1" 2>/dev/null || true; }
fail() {
  echo "!!!!! SETUP FAILED: $1"
  echo "!!!!! It will try again next time the Pi is switched on. Details are above in this file."
  speak "Setup failed. $1. I will try again next time you switch me on."
  exit 1
}

echo "== 1/5 Waiting for Wi-Fi and the internet =="
rfkill unblock wifi 2>/dev/null || true
raspi-config nonint do_wifi_country "${WIFI_COUNTRY:-IN}" 2>/dev/null || true
online=""
for i in $(seq 1 180); do  # up to 15 min; an HTTPS fetch also proves the clock is set (TLS needs it)
  if curl -fsS --max-time 8 -o /dev/null https://pypi.org/simple/pip/; then online=1; break; fi
  [ $((i % 12)) -eq 1 ] && { echo "   not online yet ($(date +%T))"; nmcli -t -f DEVICE,STATE,CONNECTION dev 2>/dev/null; }
  sleep 5
done
echo "   IP address: $(hostname -I)"
if [ -z "$online" ]; then
  nmcli dev wifi list 2>/dev/null | head -20
  fail "No internet. Check the Wi-Fi name and password in network-config on the card, and that it is a 2.4 GHz network"
fi

echo "== 2/5 Copying the assistant to $APP =="
mkdir -p "$APP"
cp -r "$SETUP/diy-alexa/." "$APP/" || fail "Could not copy the assistant from the card"
mkdir -p "$APP/data" "$APP/logs"
touch "$APP/data/first_boot"              # the assistant greets you once after this install
chown -R "$U:$U" "$APP"
chmod 600 "$APP/.env" 2>/dev/null || true

echo "== 3/5 Starting the user's audio session =="
loginctl enable-linger "$U"
for i in $(seq 1 30); do [ -S "/run/user/$UID_/bus" ] && break; sleep 2; done
[ -S "/run/user/$UID_/bus" ] || fail "The user session did not start"

echo "== 4/5 Installing (apt + Python packages + audio setup) - the slow part =="
as_user bash "$APP/scripts/setup_pi.sh" || fail "The install step failed"

echo "== Wi-Fi from the card (wifi.txt) for when you move house =="
sed "s#/home/stg/diy-alexa#$APP#" "$APP/scripts/pi/stg-wifi.service" > /etc/systemd/system/stg-wifi.service
systemctl daemon-reload && systemctl enable stg-wifi.service
cp "$APP/scripts/pi/ADD-WIFI.txt" "$BOOT/ADD-WIFI.txt"

echo "== 5/5 Self-check =="
as_user bash -c "cd '$APP' && timeout 300 .venv/bin/python -m assistant --check" || echo "   (some checks failed - see above)"

echo "== Done =="
systemctl disable stg-setup.service
rm -rf "$SETUP/diy-alexa"                 # the API keys now live only in $APP/.env (readable by $U only)
IP=$(hostname -I | awk '{print $1}')
echo "SUCCESS $(date '+%Y-%m-%d %H:%M:%S')"
echo "  Dashboard:  https://$IP:8765   (or https://$(hostname).local:8765)"
echo "  SSH:        ssh $U@$IP"
speak "Setup finished. Restarting now."
sync
systemctl reboot
