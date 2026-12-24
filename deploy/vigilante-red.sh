#!/bin/bash
# Lo lanza tadaa-vigilante-red.timer cada minuto (como root).
# Sin internet 2 min -> reinicia la WiFi (una vez cada 10 min como mucho).
# Sin ver ni el router 4 min -> recarga el controlador de la WiFi (una vez por corte).
# Sin ver ni el router 8 min y la Raspberry encendida hace más de 30 min -> reinicia la Raspberry.
# Si es internet lo que falla pero el router responde, no reinicia nada: no serviría.
# En la Zero 2 la WiFi a veces se cuelga sin dar error: apagar y encender la radio no basta,
# pero reiniciar la Raspberry lo arregla al momento (19, 22 y 24/12/2026). Por eso los plazos son cortos.
ST=${TADAA_RED_DIR:-/run/tadaa-red}; mkdir -p "$ST"
now=${TADAA_NOW:-$(date +%s)}
log() { logger -t tadaa-red "$*"; }

gw=$(ip -4 route show default 2>/dev/null | awk '{print $3; exit}')
net_ok=0; gw_ok=0
if curl -fsS -m 10 -o /dev/null https://tado.hotelperros.com/ 2>/dev/null || ping -c1 -W3 1.1.1.1 >/dev/null 2>&1; then net_ok=1; fi
if [ -n "$gw" ] && ping -c1 -W3 "$gw" >/dev/null 2>&1; then gw_ok=1; fi

if [ $net_ok = 1 ]; then
  [ -f "$ST/caida" ] && log "conexión recuperada tras $(( now - $(cat "$ST/caida") )) s"
  rm -f "$ST/caida" "$ST/sin_router" "$ST/recargado"
  exit 0
fi

[ -f "$ST/caida" ] || { echo "$now" > "$ST/caida"; log "sin conexión (router: $([ $gw_ok = 1 ] && echo responde || echo no responde))"; }
down=$(( now - $(cat "$ST/caida") ))
if [ $gw_ok = 1 ]; then rm -f "$ST/sin_router" "$ST/recargado"; else [ -f "$ST/sin_router" ] || echo "$now" > "$ST/sin_router"; fi
no_gw=0; [ -f "$ST/sin_router" ] && no_gw=$(( now - $(cat "$ST/sin_router") ))

uptime_s=${TADAA_UPTIME:-$(cut -d. -f1 /proc/uptime)}
if [ $no_gw -ge 480 ] && [ "$uptime_s" -ge 1800 ]; then
  log "$(( no_gw / 60 )) min sin ver el router y recuperar la WiFi no ha bastado: reinicio la Raspberry"
  sync
  systemctl reboot
  exit 0
fi

if [ $no_gw -ge 240 ] && [ ! -f "$ST/recargado" ]; then
  log "$(( no_gw / 60 )) min sin ver el router: recargo el controlador de la WiFi"
  touch "$ST/recargado"
  modprobe -r brcmfmac_wcc 2>/dev/null || true
  modprobe -r brcmfmac 2>/dev/null && sleep 2
  modprobe brcmfmac 2>/dev/null || log "no se ha podido cargar el controlador de la WiFi"
  sleep 10
  iw dev wlan0 set power_save off 2>/dev/null || true
  exit 0
fi

last=$(cat "$ST/ultimo_reinicio_wifi" 2>/dev/null || echo 0)
if [ $down -ge 120 ] && [ $(( now - last )) -ge 600 ]; then
  log "sin conexión desde hace $down s: reinicio la WiFi"
  echo "$now" > "$ST/ultimo_reinicio_wifi"
  if command -v nmcli >/dev/null; then
    nmcli radio wifi off; sleep 5; nmcli radio wifi on
  else
    ip link set wlan0 down; sleep 5; ip link set wlan0 up
  fi
  iw dev wlan0 set power_save off 2>/dev/null || true
fi
exit 0
