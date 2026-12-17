#!/bin/bash
# Installs (or reinstalls) the relay and the agent on a Raspberry Pi.
#
#   sudo bash instalar.sh [TOKEN] [URL]
#
# - Clones github.com/juanenk/tadaa into /opt/tadaa (an old /opt/tadaa is
#   moved aside to /opt/tadaa.anterior-DATE).
# - Creates the system user "tadaa" (groups spi, gpio, systemd-journal, video).
# - Installs tadaa-relay.service and tadaa-agent.service, the sudoers rule
#   that lets the agent restart the relay or reboot, and runs sistema.sh
#   (WiFi power save off, network and hardware watchdogs, no desktop, journal).
# - Writes /etc/tadaa/agent.json if TOKEN is given.
set -euo pipefail

REPO=${REPO:-https://github.com/juanenk/tadaa.git}
TOKEN=${1:-}
URL=${2:-https://tado.hotelperros.com/api.php}
DEST=/opt/tadaa

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo." >&2; exit 1; }

echo "== Clock"
# The Pi has no RTC: until NTP syncs the clock can be behind, and apt then
# rejects the repository signatures as "not live yet".
timedatectl set-ntp true 2>/dev/null || true
for i in $(seq 1 60); do
  [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] && break
  [ "$i" = 1 ] && echo "   waiting for the clock to sync…"
  sleep 5
done
echo "   $(date)"

echo "== Packages"
APT="-o DPkg::Lock::Timeout=900"
# Finish any package installation that was interrupted (power cut, earlier run…).
dpkg --configure -a || true
apt-get $APT update -qq || apt-get $APT update -qq
apt-get $APT install -y -qq git python3-venv python3-dev gcc iw >/dev/null

echo "== SPI"
REBOOT_NEEDED=0
if [ ! -e /dev/spidev0.0 ]; then
  if command -v raspi-config >/dev/null; then
    raspi-config nonint do_spi 0
  else
    CFG=/boot/firmware/config.txt; [ -f "$CFG" ] || CFG=/boot/config.txt
    grep -q '^dtparam=spi=on' "$CFG" || echo 'dtparam=spi=on' >> "$CFG"
  fi
  REBOOT_NEEDED=1
fi

echo "== User"
id tadaa >/dev/null 2>&1 || useradd --system --home-dir "$DEST" --no-create-home --shell /usr/sbin/nologin tadaa
for g in spi gpio systemd-journal video; do
  getent group "$g" >/dev/null && usermod -aG "$g" tadaa
done

echo "== Stop old services"
systemctl stop tadaa-agent 2>/dev/null || true
systemctl stop tadaa-relay 2>/dev/null || true

echo "== Code in $DEST"
if [ -d "$DEST/.git" ] && git -c safe.directory="$DEST" -C "$DEST" remote get-url origin 2>/dev/null | grep -q "juanenk/tadaa"; then
  sudo -u tadaa git -C "$DEST" fetch --quiet origin main
  sudo -u tadaa git -C "$DEST" reset --quiet --hard origin/main
else
  if [ -e "$DEST" ]; then
    OLD="$DEST.anterior-$(date +%Y%m%d-%H%M%S)"
    echo "   moving the old installation to $OLD"
    mv "$DEST" "$OLD"
  fi
  git clone --quiet "$REPO" "$DEST"
  chown -R tadaa:tadaa "$DEST"
fi
sudo -u tadaa git -C "$DEST" config core.fileMode false
chmod +x "$DEST/deploy/"*.sh

echo "== Python environment"
[ -x "$DEST/venv/bin/python" ] || sudo -u tadaa python3 -m venv "$DEST/venv"
sudo -u tadaa "$DEST/venv/bin/pip" install --quiet --disable-pip-version-check --upgrade pip
sudo -u tadaa "$DEST/venv/bin/pip" install --quiet --disable-pip-version-check "$DEST"

echo "== Configuration"
install -d -m 750 -o root -g tadaa /etc/tadaa
if [ -n "$TOKEN" ]; then
  printf '{\n  "url": "%s",\n  "token": "%s",\n  "interval_s": 30\n}\n' "$URL" "$TOKEN" > /etc/tadaa/agent.json
fi
if [ -f /etc/tadaa/agent.json ]; then
  chown root:tadaa /etc/tadaa/agent.json
  chmod 640 /etc/tadaa/agent.json
fi
install -d -m 755 -o tadaa -g tadaa /var/lib/tadaa

cat > /etc/sudoers.d/tadaa <<'EOF'
# tadaa-agent may restart the relay and reboot the Pi (orders from the web panel)
tadaa ALL=(root) NOPASSWD: /usr/bin/systemctl restart tadaa-relay, /usr/bin/systemctl reboot
EOF
chmod 440 /etc/sudoers.d/tadaa
visudo -cf /etc/sudoers.d/tadaa >/dev/null

echo "== System (WiFi, watchdogs, no desktop, persistent journal)"
bash "$DEST/deploy/sistema.sh"

echo "== Services"
install -m 644 "$DEST/deploy/tadaa-relay.service" /etc/systemd/system/
install -m 644 "$DEST/deploy/tadaa-agent.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable tadaa-relay >/dev/null
if [ -f /etc/tadaa/agent.json ]; then
  systemctl enable tadaa-agent >/dev/null
else
  echo "   /etc/tadaa/agent.json missing: the agent stays off until you run this again with the token."
fi

if [ "$REBOOT_NEEDED" -eq 1 ]; then
  echo "== SPI was just enabled: rebooting in 5 s"
  sleep 5
  systemctl reboot
fi

systemctl restart tadaa-relay
[ -f /etc/tadaa/agent.json ] && systemctl restart tadaa-agent
sleep 3
systemctl --no-pager --lines=5 status tadaa-relay || true
echo
echo "Done. Relay stats: curl -s localhost:8080/stats"
