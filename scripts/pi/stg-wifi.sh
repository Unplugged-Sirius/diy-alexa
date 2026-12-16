#!/bin/bash
# Add a Wi-Fi network from a text file on the SD card - for a new house, with no screen or keyboard.
# Runs as root at every boot (stg-wifi.service) when /boot/firmware/wifi.txt exists. The file:
#     name: My Wi-Fi
#     password: my-password
# (several name/password pairs are fine). Saved networks are kept, so the old ones still work.
# Afterwards the passwords are blanked out of wifi.txt and the result is written to wifi-log.txt.
set -u
BOOT=/boot/firmware
F=$BOOT/wifi.txt
LOG=$BOOT/wifi-log.txt
[ -f "$F" ] || exit 0
exec >>"$LOG" 2>&1
echo "== $(date '+%Y-%m-%d %H:%M') reading wifi.txt"
rfkill unblock wifi 2>/dev/null || true

name="" added=0
# strip a Windows BOM and CRLF line endings (Notepad)
while IFS= read -r line || [ -n "$line" ]; do
  line=${line//$'\r'/}
  line=${line#$'\xef\xbb\xbf'}
  key=$(printf '%s' "${line%%:*}" | tr '[:upper:]' '[:lower:]' | xargs)
  val=$(printf '%s' "${line#*:}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
  case "$key" in
    name|ssid|wifi|network) name=$val ;;
    password|pass|psk)
      if [ -n "$name" ]; then
        nmcli connection delete id "$name" >/dev/null 2>&1 || true
        if [ -n "$val" ] && nmcli connection add type wifi ifname wlan0 con-name "$name" ssid "$name" \
             wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$val" connection.autoconnect yes >/dev/null; then
          echo "   saved \"$name\""; added=$((added + 1))
        elif [ -z "$val" ] && nmcli connection add type wifi ifname wlan0 con-name "$name" ssid "$name" \
             connection.autoconnect yes >/dev/null; then
          echo "   saved open network \"$name\""; added=$((added + 1))
        else
          echo "   !! couldn't save \"$name\" (password must be 8-63 characters)"
        fi
      fi
      name="" ;;
  esac
done < "$F"

# blank the passwords, keep the names as a record
sed -i -E 's/^([[:space:]]*(password|pass|psk)[[:space:]]*:).*/\1 (saved - removed from this file)/I' "$F"
echo "   $added network(s) saved"
# try them now (the strongest saved network in range wins)
for i in $(seq 1 20); do
  nmcli -t -f DEVICE,STATE dev | grep -q '^wlan0:connected' && break
  nmcli device wifi rescan >/dev/null 2>&1; sleep 3
  nmcli device connect wlan0 >/dev/null 2>&1 || true
done
echo "   now: $(nmcli -t -f DEVICE,STATE,CONNECTION dev | grep '^wlan0') - IP $(hostname -I)"
