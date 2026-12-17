# Panel web del relay Tado

Web en PHP para ver y gestionar el relay desde fuera de casa (https://tado.hotelperros.com).
La Raspberry (servicio `tadaa-agent`) envía su estado cada 30 s; la web guarda el historial,
le pasa las órdenes y avisa por Telegram. No hace falta abrir puertos: la conexión sale de casa.

Necesita PHP 8.1+ con SQLite (pdo_sqlite) y HTTPS. Sin MySQL.

## Publicación (Hostinger, igual que solar.hotelperros.com)

Cada cambio en `web/` que llega a `main` se publica solo en la rama `web` del repositorio
(`.github/workflows/publicar-web.yml`). En Hostinger → *Git* se descarga esa rama en la carpeta
del subdominio con «Implementación automática».

1. **Subdominio**: en hPanel crea `tado.hotelperros.com` y activa el certificado SSL.
2. **DNS** (Cloudflare): registro A `tado` → IP del servidor de Hostinger, en modo «Solo DNS».
3. **Git**: hPanel → Avanzado → Git → repositorio `https://github.com/juanenk/tadaa.git`,
   rama `web`, carpeta del subdominio (`public_html` de `tado.hotelperros.com`). Activa la implementación automática
   y pega el webhook en GitHub (Settings → Webhooks).
4. **Instalar**: abre https://tado.hotelperros.com, elige la contraseña y **copia la clave del equipo**.
5. **Cron** (para avisar aunque la Raspberry esté apagada): hPanel → Avanzado → Cron Jobs, cada 5 minutos:
   `php /home/USUARIO/domains/tado.hotelperros.com/public_html/cron.php`
6. **Raspberry**: `sudo bash /opt/tadaa/deploy/instalar.sh CLAVE` (o pon la clave en `/etc/tadaa/agent.json`).
7. **Telegram**: Ajustes → Avisos por Telegram, y sigue los pasos (BotFather → token → Iniciar → Vincular).

## Qué hay en el panel

- **Mapa**: relay en el centro, el puente Tado y cada dispositivo oído. El color dice cuándo se oyó por última
  vez, el grosor cuántos mensajes se han reenviado en 24 h y los puntos que se mueven son tráfico de los últimos
  minutos. Se pueden mover los puntos y poner de fondo un plano de la casa. Tocando un dispositivo: nombre, tipo,
  señal, mensajes y gráfica de 48 h.
- **Estado**: último paquete, reenviados hoy, % de emisión, estado de la radio, salud de la Raspberry (temperatura,
  bajo voltaje, WiFi, disco), órdenes (reiniciar relay, pausar, ver registro, actualizar, reiniciar Raspberry) y
  ajustes del relay (límite de emisión, filtros).
- **Historial**: paquetes por hora/día, conexión, emisión, recuperaciones y sucesos.
- **Ajustes**: Telegram, cuándo avisar, plano, clave del equipo y contraseña.

## Avisos

Sin datos de la Raspberry, relay caído, relay sordo (no recibe nada), radio en mal estado, límite de emisión
alcanzado, relay en pausa, bajo voltaje, temperatura alta, disco lleno y dispositivos con nombre que dejan de oírse.
Cada aviso llega una vez al empezar y otra al resolverse.

Por Telegram, en el chat del bot: `/estado`, `/dispositivos`, `/reiniciar`, `/pausar`, `/reanudar`.
Solo responde al chat vinculado.

## Seguridad

- Datos fuera de la carpeta pública (`../tado-data/`), o en `data/` protegida con `.htaccess`.
- Contraseña y clave del equipo guardadas como hash. 10 contraseñas erróneas bloquean 15 minutos.
- Las órdenes son una lista cerrada; la Raspberry no ejecuta nada que no esté en esa lista.
- El webhook de Telegram se comprueba con una clave secreta y solo se atiende al chat vinculado.

## Probar en el PC

```
set TADO_DATA_DIR=%TEMP%\tado-data
php -S 127.0.0.1:8088 -t web
```
