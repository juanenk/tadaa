#!/bin/bash
# Ajustes del sistema para que la Raspberry aguante meses sin atención.
# Lo ejecuta instalar.sh; también se puede lanzar a mano:  sudo bash /opt/tadaa/deploy/sistema.sh
#
#  1. WiFi sin ahorro de energía (en la Zero 2 a veces se duerme y no vuelve).
#  2. Vigilante de red: sin conexión 2 min -> reinicia la WiFi; 4 min sin ver el router -> recarga el controlador;
#     8 min -> reinicia la Raspberry.
#  3. Vigilante de hardware: si el sistema se cuelga del todo, el chip la reinicia en ~15 s.
#  4. Arranque sin escritorio (libera la mayor parte de los 512 MB de RAM). Connect sigue con su terminal remoto.
#  5. Registro del sistema persistente (50 MB máx.) para ver qué pasó antes de un corte.
#
# Para volver al escritorio:  sudo systemctl set-default graphical.target && sudo reboot
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Ejecútalo con sudo." >&2; exit 1; }
DIR=$(cd "$(dirname "$0")" && pwd)

echo "== WiFi sin ahorro de energía"
if [ -d /etc/NetworkManager ]; then
  install -d /etc/NetworkManager/conf.d
  printf '[connection]\n# 2 = desactivado\nwifi.powersave = 2\n' > /etc/NetworkManager/conf.d/tadaa-wifi.conf
fi
iw dev wlan0 set power_save off 2>/dev/null || true

echo "== Vigilante de red"
install -m 755 -o root -g root "$DIR/vigilante-red.sh" /usr/local/sbin/tadaa-vigilante-red
cat > /etc/systemd/system/tadaa-vigilante-red.service <<'UNIT'
[Unit]
Description=Comprueba la conexión y recupera la WiFi (tadaa)
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/tadaa-vigilante-red
UNIT
cat > /etc/systemd/system/tadaa-vigilante-red.timer <<'UNIT'
[Unit]
Description=Vigilante de red cada minuto (tadaa)
[Timer]
OnBootSec=3min
OnUnitActiveSec=1min
AccuracySec=10s
[Install]
WantedBy=timers.target
UNIT

echo "== Vigilante de hardware"
install -d /etc/systemd/system.conf.d
printf '[Manager]\nRuntimeWatchdogSec=15\nRebootWatchdogSec=2min\n' > /etc/systemd/system.conf.d/tadaa-watchdog.conf

echo "== Registro persistente"
install -d /etc/systemd/journald.conf.d
printf '[Journal]\nStorage=persistent\nSystemMaxUse=50M\n' > /etc/systemd/journald.conf.d/tadaa.conf
install -d -m 2755 -g systemd-journal /var/log/journal
systemd-tmpfiles --create --prefix /var/log/journal >/dev/null 2>&1 || true

echo "== Arranque sin escritorio"
DESKTOP_WAS=$(systemctl get-default)
systemctl set-default multi-user.target >/dev/null
# El escritorio remoto de Connect necesita el escritorio; el terminal remoto no.
for home in /home/*; do
  rm -f "$home/.config/systemd/user/default.target.wants/rpi-connect-wayvnc.service"
done

systemctl daemon-reload
systemctl daemon-reexec
systemctl restart systemd-journald
systemctl enable --now tadaa-vigilante-red.timer >/dev/null
systemctl reload NetworkManager 2>/dev/null || true

echo
echo "Hecho."
if [ "$DESKTOP_WAS" = graphical.target ]; then
  echo "El escritorio se quita en el próximo arranque: reinicia cuando quieras (sudo reboot)."
fi
