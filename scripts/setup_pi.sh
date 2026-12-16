#!/usr/bin/env bash
# One-shot setup for Raspberry Pi 3B (Raspberry Pi OS Lite **64-bit**, Bookworm or Trixie).
# Run from the diy-alexa folder:   bash scripts/setup_pi.sh
set -euo pipefail
cd "$(dirname "$0")/.."
APP_DIR="$(pwd)"

if [ "$(uname -m)" != "aarch64" ]; then
  echo "!! This needs the 64-bit Raspberry Pi OS (onnxruntime has no 32-bit ARM wheels)."; exit 1
fi

APT="sudo DEBIAN_FRONTEND=noninteractive apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"
echo "== System packages =="
$APT update
$APT install python3-venv python3-dev build-essential \
  libportaudio2 libpulse0 mpv espeak-ng python3-gpiozero python3-lgpio \
  pipewire pipewire-pulse pipewire-alsa wireplumber libspa-0.2-bluetooth \
  bluez alsa-utils

echo "== Timezone (alarms use local time) =="
sudo timedatectl set-timezone Asia/Kolkata

echo "== More swap: 1 GB RAM is tight while pip installs things =="
if [ -f /etc/dphys-swapfile ]; then
  sudo sed -i 's/^CONF_SWAPSIZE=.*/CONF_SWAPSIZE=1024/' /etc/dphys-swapfile
  sudo systemctl restart dphys-swapfile || true
fi

echo "== Python environment =="
python3 -m venv --system-site-packages .venv   # sees apt's gpiozero/lgpio for the optional button
export PIP_DEFAULT_TIMEOUT=60 PIP_RETRIES=5
.venv/bin/pip install --upgrade pip wheel
.venv/bin/pip install --prefer-binary -r requirements.txt
.venv/bin/pip install --no-deps openwakeword
.venv/bin/python -c "from assistant.wakeword import download_feature_models; download_feature_models()"
[ -f .env ] || { cp .env.example .env; echo ">> Created .env - fill it in: nano $APP_DIR/.env"; }

echo "== Audio server runs without anyone logged in =="
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload || true
systemctl --user enable --now pipewire pipewire-pulse wireplumber || true

echo "== Echo cancellation (PipeWire WebRTC AEC) =="
$APT install pulseaudio-utils libspa-0.2-modules || true
mkdir -p ~/.config/pipewire/pipewire.conf.d
cp scripts/pipewire-echo-cancel.conf ~/.config/pipewire/pipewire.conf.d/60-echo-cancel.conf
systemctl --user restart pipewire pipewire-pulse wireplumber || true
sleep 3
ec=""
for i in $(seq 1 15); do  # right after a restart WirePlumber needs a moment ("Failure: Not supported")
  if pactl list short sources 2>/dev/null | grep -q echo-cancel-source      && pactl set-default-source echo-cancel-source 2>/dev/null      && pactl set-default-sink echo-cancel-sink 2>/dev/null; then ec=1; break; fi
  sleep 2
done
if [ -n "$ec" ]; then
  echo ">> Echo cancellation on (default mic/speaker = echo-cancel). Pick your real speaker with wpctl first if needed."
else
  echo ">> PipeWire echo-cancel didn't load - the assistant will use its built-in (Python) echo cancellation instead."
fi

echo "== Speaker volume (the assistant sets its own level on top: 0-10) =="
for s in $(pactl list short sinks 2>/dev/null | awk '{print $2}' | grep '^alsa_output'); do
  pactl set-sink-volume "$s" 90% && echo ">> $s at 90%"
done

echo "== Autostart service =="
mkdir -p ~/.config/systemd/user
sed "s#__APP_DIR__#$APP_DIR#g" scripts/diy-alexa.service > ~/.config/systemd/user/diy-alexa.service
systemctl --user daemon-reload
systemctl --user enable diy-alexa.service

cat <<EOF

Setup done.
  1. Secrets:             nano $APP_DIR/.env
                          (on the Pi use ANTHROPIC_FOUNDRY_API_KEY or a service principal - see README)
  2. Speaker:             see README "Speaker output on the Pi" (AUX or Bluetooth)
  3. Check everything:    .venv/bin/python -m assistant --check
  4. Tune the mic:        .venv/bin/python -m assistant --test-mic
  5. Start for real:      systemctl --user start diy-alexa
     Watch logs:          journalctl --user -u diy-alexa -f
     Dashboard:           set [web] host = "0.0.0.0" and a pin in config.toml, then http://$(hostname).local:8765
EOF
