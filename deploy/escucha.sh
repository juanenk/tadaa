#!/bin/bash
# Para el relay, escucha la radio N minutos (por defecto 10) y lo vuelve a arrancar.
# Corre como servicio aparte: no se interrumpe aunque se cierre el terminal.
# El resultado llega al panel en el siguiente envío del agente.
#   sudo bash /opt/tadaa/deploy/escucha.sh [MINUTOS]
set -eu
# Con "afinar": ajusta desviación y ancho de banda (unos 6 min).
# Con "probar" en vez de minutos: prueba frecuencias/velocidades/sincronización (unos 6 min).
MIN=${1:-10}
if [ "$MIN" = probar ]; then ARGS="--probar"; MSG="Probando combinaciones (unos 6 minutos)"; elif [ "$MIN" = afinar ]; then ARGS="--afinar"; MSG="Afinando la recepcion (unos 6 minutos)"; else ARGS="--minutos $MIN"; MSG="Escuchando $MIN minutos"; fi
[ "$(id -u)" -eq 0 ] || { echo "Ejecútalo con sudo." >&2; exit 1; }
systemctl reset-failed tadaa-escucha 2>/dev/null || true
systemd-run --unit=tadaa-escucha --description="tadaa: escucha de radio" --no-block \
  -p StandardOutput=journal /bin/sh -c "systemctl stop tadaa-relay; \
    runuser -u tadaa -- /opt/tadaa/venv/bin/tadaa-escucha $ARGS; \
    systemctl start tadaa-relay"
echo "$MSG (el relay vuelve solo al terminar)."
echo "Progreso:  journalctl -u tadaa-escucha -f"
