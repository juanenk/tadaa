<?php
// index.php - Instalación, acceso y panel del relay Tado
declare(strict_types=1);
require __DIR__ . '/lib.php';

header('X-Frame-Options: DENY');
header('X-Content-Type-Options: nosniff');
header('Referrer-Policy: same-origin');

$s = settings();
$error = '';
$newToken = null;

// ---------------------------------------------------------------- instalación (solo la primera vez)
if (!$s) {
    $problems = [];
    if (!extension_loaded('pdo_sqlite')) $problems[] = 'El hosting no tiene SQLite para PHP (pdo_sqlite).';
    if (!is_writable(DATA_DIR)) $problems[] = 'No se puede escribir en ' . basename(DATA_DIR) . ': dale permisos de escritura (755 o 775).';
    if (($_SERVER['REQUEST_METHOD'] ?? '') === 'POST' && !$problems) {
        $p1 = (string)($_POST['p1'] ?? '');
        $p2 = (string)($_POST['p2'] ?? '');
        if (strlen($p1) < 10) $error = 'La contraseña debe tener al menos 10 caracteres.';
        elseif ($p1 !== $p2) $error = 'Las dos contraseñas no coinciden.';
        else {
            $newToken = new_token();
            save_settings([
                'password_hash' => password_hash($p1, PASSWORD_DEFAULT),
                'token_hash' => hash('sha256', $newToken),
                'db' => 'tado-' . bin2hex(random_bytes(6)) . '.sqlite',
                'cron_key' => new_token(),
                'created' => date('c'),
            ]);
            db();
            add_event('Web instalada', 'ok');
            start_session();
            session_regenerate_id(true);
            $_SESSION['ok'] = true;
        }
    }
    page_head('Instalar');
    if ($newToken) { ?>
        <div class="box">
          <h2>Instalada</h2>
          <p>Esta es la <b>clave del equipo</b>. La Raspberry la usa para enviar sus datos:</p>
          <p><code class="tok"><?= h($newToken) ?></code></p>
          <p class="mut">Dirección de recepción: <code><?= h(base_url() . '/api.php') ?></code></p>
          <p class="warn">Cópiala ahora: por seguridad no se vuelve a mostrar. Si la pierdes, genera otra en Ajustes.</p>
          <p><a class="btn" href="./">Ir al panel</a></p>
        </div>
    <?php } else { ?>
        <form class="box" method="post">
          <h2>Instalar el panel del relay</h2>
          <?php foreach ($problems as $pr) echo '<p class="err">' . h($pr) . '</p>'; ?>
          <?php if ($error) echo '<p class="err">' . h($error) . '</p>'; ?>
          <p>Elige la contraseña para entrar en el panel (mínimo 10 caracteres).</p>
          <label>Contraseña<input type="password" name="p1" autocomplete="new-password" required minlength="10"></label>
          <label>Repítela<input type="password" name="p2" autocomplete="new-password" required minlength="10"></label>
          <button class="btn" <?= $problems ? 'disabled' : '' ?>>Instalar</button>
        </form>
    <?php }
    page_foot();
    exit;
}

// ---------------------------------------------------------------- acceso
if (isset($_GET['salir'])) {
    start_session();
    $_SESSION = [];
    session_destroy();
    header('Location: ./');
    exit;
}
if (!logged_in()) {
    if (($_SERVER['REQUEST_METHOD'] ?? '') === 'POST') {
        if (login_blocked()) $error = 'Demasiados intentos fallidos. Espera 15 minutos.';
        elseif (try_login((string)($_POST['p'] ?? ''))) { header('Location: ./'); exit; }
        else $error = 'Contraseña incorrecta.';
    }
    page_head('Entrar'); ?>
    <form class="box" method="post">
      <h2>Entrar</h2>
      <?php if ($error) echo '<p class="err">' . h($error) . '</p>'; ?>
      <label>Contraseña<input type="password" name="p" autocomplete="current-password" required autofocus></label>
      <button class="btn">Entrar</button>
    </form>
    <?php page_foot();
    exit;
}

// ---------------------------------------------------------------- panel
page_head('Panel', csrf_token()); ?>
<nav class="tabs">
  <button data-t="map" class="on"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="2.5"/><circle cx="4.5" cy="6" r="2"/><circle cx="19.5" cy="6" r="2"/><circle cx="19" cy="19" r="2"/><path d="M6.2 7.2l3.9 3.3M17.8 7.2l-3.9 3.3M13.7 13.8l3.8 3.7"/></svg>Mapa</button>
  <button data-t="now"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 12h4l3-7 4 14 3-7h4"/></svg>Estado</button>
  <button data-t="hist"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 20V11M10 20V5M15 20v-7M20 20V8"/></svg>Historial</button>
  <button data-t="cfg"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M4.9 19.1L7 17M17 7l2.1-2.1"/></svg>Ajustes</button>
</nav>

<div class="top">
  <span id="online" class="pill">…</span>
  <span id="age" class="mut"></span>
  <span id="alertcount" class="pill warn hide"></span>
</div>
<div id="alerts"></div>

<section id="map">
  <div class="card mapcard">
    <div class="maptools">
      <div class="legend">
        <span style="--c:var(--acc)">contesta / activo</span><span style="--c:var(--warn)">hace rato</span><span style="--c:var(--bad)">no contesta / perdido</span><span style="--c:var(--mut)">lejos del relay / no se le oye</span>
        <span class="mut">· grosor = paquetes reenviados (24 h)</span>
      </div>
      <div class="mapbtns">
        <button class="btn sec small" id="edit">Mover</button>
        <button class="btn small hide" id="savepos">Guardar posiciones</button>
        <button class="btn sec small hide" id="cancelpos">Cancelar</button>
      </div>
    </div>
    <div class="mapwrap"><svg id="mapsvg" viewBox="0 0 1000 640" role="img" aria-label="Mapa de dispositivos"></svg></div>
    <p class="mut" id="maphint"></p>
  </div>
  <div class="card hide" id="devpanel"></div>
  <div class="card">
    <div class="k">Dispositivos</div>
    <div class="tablewrap"><table class="list" id="devlist"></table></div>
    <label class="inline"><input type="checkbox" id="showhidden"> Mostrar ocultos</label>
  </div>
</section>

<section id="now" class="hide">
  <div class="metrics">
    <div class="metric"><div class="k">Último paquete recibido</div><div class="v" id="lastrx">-</div><div class="mut" id="lastrxtxt"></div></div>
    <div class="metric"><div class="k">Reenviados hoy</div><div class="v" id="trel">-</div><div class="mut" id="treltxt"></div></div>
    <div class="metric"><div class="k">Emisión (última hora)</div><div class="v" id="duty">-</div><div class="mut" id="dutytxt"></div></div>
    <div class="metric"><div class="k">Encendido</div><div class="v" id="up">-</div><div class="mut" id="uptxt"></div></div>
  </div>
  <div class="grid">
    <div class="card"><div class="k">Relay</div><table class="kv" id="relaykv"></table></div>
    <div class="card"><div class="k">Raspberry</div><table class="kv" id="syskv"></table></div>
    <div class="card"><div class="k">Hoy</div><table class="kv" id="todaykv"></table></div>
  </div>
  <div class="card">
    <div class="k">Acciones</div>
    <div class="actions">
      <button class="btn sec" data-cmd="restart_relay">Reiniciar relay</button>
      <button class="btn sec" id="pausebtn">Pausar reenvío</button>
      <button class="btn sec" data-cmd="logs">Ver registro</button>
      <button class="btn sec" data-cmd="logs" data-unit="previous" title="Lo último que pasó antes del último reinicio">Registro anterior</button>
      <button class="btn sec" data-cmd="logs" data-unit="red" title="Cortes de WiFi o internet y qué hizo el vigilante de red (reiniciar la WiFi o la Raspberry)">Registro de red</button>
      <button class="btn sec" data-cmd="ping">Comprobar conexión</button>
      <button class="btn sec" data-cmd="update">Actualizar software</button>
      <button class="btn bad" data-cmd="reboot">Reiniciar Raspberry</button>
    </div>
    <p class="mut">La Raspberry recoge las órdenes en su siguiente envío (menos de 30 s).</p>
    <table class="kv" id="cmds"></table>
    <pre id="cmdout" class="out hide"></pre>
  </div>
  <div class="card">
    <div class="k">Ajustes del relay</div>
    <div class="form2">
      <label>Límite de emisión (% de la hora)<input type="number" id="s_duty" min="0.05" max="1" step="0.05"></label>
      <label>Parte del límite para las llamadas cortas del puente (%)<input type="number" id="s_calls" min="10" max="100" step="5"></label>
      <label class="inline"><input type="checkbox" id="s_nolimit"> Sin límite de emisión (solo para pruebas: en la UE no se puede pasar del 1 %)</label>
      <label>No reenviar si llega más fuerte que (dBm)<input type="number" id="s_rssi" min="-100" max="0" step="1" placeholder="desactivado"></label>
      <label>Solo la red (PAN) <select id="s_pan"></select></label>
      <label>Comprobación de errores (FCS) <select id="s_fcs"><option value="auto">Automática</option><option value="on">Siempre</option><option value="off">Nunca</option></select></label>
      <label>Reiniciar la radio si no oye nada en (min)<input type="number" id="s_reinit" min="1" max="1440" step="1"></label>
      <label class="inline"><input type="checkbox" id="s_acks"> Reenviar también los ACK</label>
      <div><b>Reenvío:</b> <span id="s_help" class="mut"></span></div>
      <label class="inline"><input type="checkbox" id="s_retry"> <b>Solo repeticiones:</b> no tocar el primer intento del puente y ayudar solo cuando repite un mensaje porque nadie contestó</label>
      <label class="inline"><input type="checkbox" id="s_ab"> <b>Prueba A/B:</b> reenviar solo en las horas pares y escuchar sin reenviar en las impares, para comparar</label>
      <label class="inline"><input type="checkbox" id="s_lot"> <b>Sorteo por mensaje:</b> reenviar la mitad de las conversaciones, elegidas al azar, para comparar (más rápido y justo que por horas)</label>
      <label class="inline"><input type="checkbox" id="s_foreign"> Aislar aparatos ajenos a Tado: no reenviar nada de otras redes (vecinos, alarmas, timbres…)</label>
      <label class="inline"><input type="checkbox" id="s_regen"> Rehacer las ráfagas de despertar con la cuenta atrás corregida (si no, se reenvían tal cual)</label>
      <label class="inline"><input type="checkbox" id="s_bcast"> Con aparatos marcados, reenviar también los avisos generales del puente (ráfagas de despertar)</label>
    </div>
    <button class="btn sec" id="s_save">Aplicar</button> <span id="s_msg" class="mut"></span>
  </div>
  <div class="card" id="attrcard">
    <div class="k">¿A quién contestan? · copias del relay (24 h)</div>
    <div id="attrbody"></div>
  </div>
  <div class="card hide" id="lotcard">
    <div class="k">Sorteo por mensaje · conversaciones reenviadas frente a no reenviadas</div>
    <div id="lotbody"></div>
  </div>
  <div class="card hide" id="abcard">
    <div class="k">Prueba A/B · con relay frente a sin relay</div>
    <div id="abbody"></div>
  </div>
</section>

<section id="hist" class="hide">
  <div class="top"><button class="btn sec small on" data-r="24h">24 h</button><button class="btn sec small" data-r="7d">7 días</button><button class="btn sec small" data-r="30d">30 días</button></div>
  <div class="card"><div class="k">Paquetes</div><div class="chartwrap"><div id="hchart" class="chart"></div><div id="htip" class="tip hide"></div></div><div class="legend" id="hleg"></div></div>
  <div class="card"><div class="k">Conexión y salud</div><div class="chartwrap"><div id="hchart2" class="chart small"></div></div><div class="legend" id="hleg2"></div></div>
  <div class="card"><div class="k">Sucesos</div><table class="kv" id="events"></table></div>
</section>

<section id="cfg" class="hide">
  <div class="card">
    <div class="k">Avisos por Telegram</div>
    <div id="tgbox"></div>
  </div>
  <div class="card">
    <div class="k">Cuándo avisar</div>
    <div class="form2">
      <label>Sin datos de la Raspberry durante (min)<input type="number" id="a_offline" min="2" max="120"></label>
      <label>Relay sin recibir nada durante (min)<input type="number" id="a_norx" min="5" max="1440"></label>
      <label>Dispositivo con nombre sin oírse durante (h)<input type="number" id="a_dev" min="1" max="168"></label>
      <label>Temperatura de la Raspberry (°C)<input type="number" id="a_temp" min="50" max="90"></label>
    </div>
    <button class="btn sec" id="a_save">Guardar</button> <span id="a_msg" class="mut"></span>
    <p class="mut">Solo se vigilan los dispositivos a los que hayas puesto nombre.</p>
    <p class="mut">Para avisar aunque la Raspberry esté apagada, en Hostinger → Avanzado → Cron Jobs añade cada 5 minutos:<br>
      <code>php <?= h(__DIR__) ?>/cron.php</code></p>
  </div>
  <div class="card">
    <div class="k">Plano de la casa</div>
    <p class="mut">Una foto o dibujo de la planta como fondo del mapa (JPG, PNG o WebP, máximo 4 MB).</p>
    <input type="file" id="planfile" accept="image/jpeg,image/png,image/webp">
    <button class="btn sec small" id="plandel">Quitar plano</button>
    <label>Transparencia del plano<input type="range" id="planop" min="0.05" max="1" step="0.05"></label>
  </div>
  <div class="card">
    <div class="k">Clave del equipo</div>
    <p>La Raspberry se identifica con esta clave (en <code>/etc/tadaa/agent.json</code>). Si generas otra, hay que ponerla allí.</p>
    <button class="btn sec" id="newtok">Generar clave nueva</button> <code id="tokout" class="tok"></code>
    <p class="mut">Dirección de recepción: <code><?= h(base_url() . '/api.php') ?></code></p>
  </div>
  <div class="card">
    <div class="k">Contraseña del panel</div>
    <label>Actual<input type="password" id="pold" autocomplete="current-password"></label>
    <label>Nueva (mín. 10)<input type="password" id="pnew" autocomplete="new-password"></label>
    <button class="btn sec" id="pchg">Cambiar</button> <span id="pmsg"></span>
  </div>
  <p><a href="?salir=1">Cerrar sesión</a></p>
</section>
<script src="app.js?v=<?= filemtime(__DIR__ . '/app.js') ?>"></script>
<?php page_foot();

// ---------------------------------------------------------------- plantilla
function page_head(string $title, string $csrf = ''): void { ?>
<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Relay Tado · <?= h($title) ?></title>
<meta name="robots" content="noindex,nofollow">
<?php if ($csrf) echo '<meta name="csrf" content="' . h($csrf) . '">'; ?>
<link rel="icon" href="icon.svg">
<link rel="manifest" href="manifest.webmanifest">
<meta name="theme-color" content="#ff9800">
<meta name="apple-mobile-web-app-capable" content="yes">
<link rel="apple-touch-icon" href="icon.svg">
<link rel="stylesheet" href="app.css?v=<?= filemtime(__DIR__ . '/app.css') ?>">
</head><body>
<header><h1><img src="icon.svg" alt=""><span>Relay <b>Tado</b> <small>868 MHz</small></span></h1></header>
<main>
<?php }

function page_foot(): void { ?>
</main></body></html>
<?php }
