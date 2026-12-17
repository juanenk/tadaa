#!/bin/bash
# Para el relay, escucha la radio N minutos (por defecto 10) y lo vuelve a arrancar.
# Corre como servicio aparte: no se interrumpe aunque se cierre el terminal.
# El resultado llega al panel en el siguiente envío del agente.
#   sudo bash /opt/tadaa/deploy/escucha.sh [MINUTOS]
set -eu
MIN=${1:-10}
[ "$(id -u)" -eq 0 ] || { echo "Ejecútalo con sudo." >&2; exit 1; }
systemctl reset-failed tadaa-escucha 2>/dev/null || true
systemd-run --unit=tadaa-escucha --description="tadaa: escucha de radio" --no-block \
  -p StandardOutput=journal /bin/sh -c "systemctl stop tadaa-relay; \
    runuser -u tadaa -- /opt/tadaa/venv/bin/tadaa-escucha --minutos $MIN; \
    systemctl start tadaa-relay"
echo "Escuchando $MIN minutos (el relay vuelve solo al terminar)."
echo "Progreso:  journalctl -u tadaa-escucha -f"
