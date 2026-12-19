<?php
// lib.php - Funciones comunes de la web del relay Tado (tado.hotelperros.com)
declare(strict_types=1);

date_default_timezone_set('Europe/Madrid');

// Los datos van fuera de la carpeta pública si se puede (../tado-data): así no se pueden
// descargar aunque el servidor ignore el .htaccess, y una publicación nueva desde Git no los toca.
define('DATA_DIR', (function (): string {
    $env = getenv('TADO_DATA_DIR');
    if ($env) { @mkdir($env, 0700, true); return $env; }
    $out = dirname(__DIR__) . '/tado-data';
    if (is_dir($out) || (@mkdir($out, 0700) && is_dir($out))) return $out;
    return __DIR__ . '/data';
})());
const SETTINGS_FILE = DATA_DIR . '/ajustes.php';
const CMD_TTL_S = 900;        // una orden no recogida en 15 min caduca
const MAX_BODY = 262144;
const BUCKET_S = 300;         // historial en tramos de 5 minutos
const KEEP_DAYS = 400;
const COMMANDS = ['ping', 'restart_relay', 'restart_agent', 'reboot', 'settings', 'logs', 'update'];
const EX_KEYS = ['dn_msgs', 'dn_tx', 'dn_ok', 'up_msgs', 'up_tx', 'up_ok'];
// Pruebas del relay, por aparato. at_*: qué pasó con cada copia de un mensaje (salvado: contestó a
// nuestra copia; directo: había oído al puente; cancel: contestó antes de que saliera la copia;
// noack: sin respuesta oída; overlap: la copia salió justo cuando contestaba al puente).
// lt1_*/lt0_*: sorteo por mensaje, conversaciones reenviadas (1) o no (0).
const LOT_KEYS = ['lt1_msgs', 'lt1_tx', 'lt1_ok', 'lt0_msgs', 'lt0_tx', 'lt0_ok'];
const TEST_KEYS = ['at_saved', 'at_direct', 'at_unclear', 'at_cancel', 'at_noack', 'at_overlap',
    'lt1_msgs', 'lt1_tx', 'lt1_ok', 'lt0_msgs', 'lt0_tx', 'lt0_ok'];
const HOUR_KEYS = [...EX_KEYS, ...TEST_KEYS];
const ROLES = ['bridge' => 'Puente Tado', 'valve' => 'Válvula', 'thermostat' => 'Termostato', 'sensor' => 'Sensor', 'other' => 'Otro', 'unknown' => 'Sin identificar'];
const ALERT_DEFAULTS = ['offline_min' => 5, 'no_rx_min' => 30, 'device_missing_h' => 3, 'temp_c' => 75, 'disk_pct' => 90];

// ---------------------------------------------------------------- ajustes
// Se guardan como PHP: aunque el servidor ignorase el .htaccess, no se podrían leer.
function settings(): ?array {
    if (array_key_exists('__tado_settings', $GLOBALS)) return $GLOBALS['__tado_settings'];
    $s = is_file(SETTINGS_FILE) ? include SETTINGS_FILE : null;
    return $GLOBALS['__tado_settings'] = (is_array($s) ? $s : null);
}

function save_settings(array $s): void {
    $php = "<?php\n// Ajustes de la web del relay Tado. No compartir.\nreturn " . var_export($s, true) . ";\n";
    $tmp = SETTINGS_FILE . '.tmp';
    if (file_put_contents($tmp, $php, LOCK_EX) === false || !rename($tmp, SETTINGS_FILE)) {
        throw new RuntimeException('No se pueden guardar los ajustes: revisa que la carpeta de datos se pueda escribir');
    }
    if (function_exists('opcache_invalidate')) opcache_invalidate(SETTINGS_FILE, true);
    $GLOBALS['__tado_settings'] = $s;
}

function cfg(): array { return settings() ?? []; }

function alert_cfg(): array { return array_merge(ALERT_DEFAULTS, cfg()['alerts'] ?? []); }

function new_token(): string { return bin2hex(random_bytes(16)); }

// ---------------------------------------------------------------- base de datos
function db(): PDO {
    static $pdo = null;
    if ($pdo) return $pdo;
    $s = cfg();
    if (!$s) throw new RuntimeException('Sin instalar');
    $pdo = new PDO('sqlite:' . DATA_DIR . '/' . $s['db']);
    $pdo->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
    $pdo->setAttribute(PDO::ATTR_DEFAULT_FETCH_MODE, PDO::FETCH_ASSOC);
    $pdo->exec('PRAGMA busy_timeout = 5000');
    $pdo->exec('PRAGMA journal_mode = WAL');
    $pdo->exec('CREATE TABLE IF NOT EXISTS latest (id INTEGER PRIMARY KEY CHECK (id = 1), ts INTEGER NOT NULL, json TEXT NOT NULL)');
    $pdo->exec('CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)');
    // Tramos de 5 min: diferencias de los contadores del relay
    $pdo->exec('CREATE TABLE IF NOT EXISTS samples (ts INTEGER PRIMARY KEY, n INTEGER NOT NULL DEFAULT 0,
        rx INTEGER NOT NULL DEFAULT 0, relayed INTEGER NOT NULL DEFAULT 0, dup INTEGER NOT NULL DEFAULT 0,
        invalid INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0, lost INTEGER NOT NULL DEFAULT 0,
        recoveries INTEGER NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0,
        duty_max REAL NOT NULL DEFAULT 0, temp_max REAL, online_s INTEGER NOT NULL DEFAULT 0)');
    $pdo->exec('CREATE TABLE IF NOT EXISTS devices (addr TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT \'\',
        role TEXT NOT NULL DEFAULT \'unknown\', x REAL, y REAL, hidden INTEGER NOT NULL DEFAULT 0,
        first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL DEFAULT 0,
        rx_total INTEGER NOT NULL DEFAULT 0, relayed_total INTEGER NOT NULL DEFAULT 0, to_total INTEGER NOT NULL DEFAULT 0,
        beacons_total INTEGER NOT NULL DEFAULT 0, rssi_avg REAL, rssi_last REAL, lqi_last INTEGER, pan TEXT,
        prev_started INTEGER NOT NULL DEFAULT 0, prev_rx INTEGER NOT NULL DEFAULT 0, prev_relayed INTEGER NOT NULL DEFAULT 0,
        prev_to INTEGER NOT NULL DEFAULT 0, prev_beacons INTEGER NOT NULL DEFAULT 0)');
    $pdo->exec('CREATE TABLE IF NOT EXISTS dev_hour (addr TEXT NOT NULL, ts INTEGER NOT NULL,
        rx INTEGER NOT NULL DEFAULT 0, relayed INTEGER NOT NULL DEFAULT 0, rssi_sum REAL NOT NULL DEFAULT 0,
        rssi_n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (addr, ts))');
    $pdo->exec('CREATE TABLE IF NOT EXISTS cmd (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,
        type TEXT NOT NULL, args TEXT, origin TEXT NOT NULL DEFAULT \'web\', status TEXT NOT NULL DEFAULT \'pending\',
        sent_ts INTEGER, ack_ts INTEGER, ok INTEGER, msg TEXT, output TEXT)');
    $pdo->exec('CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,
        level TEXT NOT NULL DEFAULT \'info\', text TEXT NOT NULL)');
    $pdo->exec('CREATE TABLE IF NOT EXISTS alerts (k TEXT PRIMARY KEY, active INTEGER NOT NULL, since INTEGER NOT NULL,
        text TEXT NOT NULL, notified INTEGER NOT NULL DEFAULT 0)');
    // Columnas añadidas después: cuándo llamó el puente a cada aparato y cuántas veces por hora
    // mute: sin avisos de conexión. mto/mfrom: mensajes largos al aparato / del aparato (prueba A/B)
    $add = ['devices' => ['last_to' => 'INTEGER NOT NULL DEFAULT 0', 'mute' => 'INTEGER NOT NULL DEFAULT 0',
            'prev_mto' => 'INTEGER NOT NULL DEFAULT 0', 'prev_mfrom' => 'INTEGER NOT NULL DEFAULT 0'],
        'dev_hour' => ['called' => 'INTEGER NOT NULL DEFAULT 0', 'mto' => 'INTEGER NOT NULL DEFAULT 0', 'mfrom' => 'INTEGER NOT NULL DEFAULT 0']];
    // Conversaciones (mensaje + acuse) por aparato: bajada (del puente) y subida (al puente)
    foreach (HOUR_KEYS as $k) { $add['devices']["prev_$k"] = 'INTEGER NOT NULL DEFAULT 0'; $add['dev_hour'][$k] = 'INTEGER NOT NULL DEFAULT 0'; }
    $add['devices']['ack_q'] = 'REAL';
    $add['devices']['lat_ms'] = 'REAL';   // cuánto tarda en contestar (fin del mensaje → fin de su respuesta)
    $add['dev_hour']['q_sum'] = 'REAL NOT NULL DEFAULT 0';
    $add['dev_hour']['q_n'] = 'INTEGER NOT NULL DEFAULT 0';
    foreach ($add as $t => $cols) {
        $have = array_column($pdo->query("PRAGMA table_info($t)")->fetchAll(), 'name');
        foreach ($cols as $c => $def) if (!in_array($c, $have, true)) $pdo->exec("ALTER TABLE $t ADD COLUMN $c $def");
    }
    return $pdo;
}

function kv_get(string $k, $def = null) {
    $st = db()->prepare('SELECT v FROM kv WHERE k = ?');
    $st->execute([$k]);
    $v = $st->fetchColumn();
    return $v === false ? $def : json_decode($v, true);
}

function kv_set(string $k, $v): void {
    db()->prepare('INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v')
        ->execute([$k, json_encode($v)]);
}

function add_event(string $text, string $level = 'info', ?int $ts = null): void {
    db()->prepare('INSERT INTO events (ts, level, text) VALUES (?, ?, ?)')->execute([$ts ?? time(), $level, $text]);
}

function latest(): ?array {
    $r = db()->query('SELECT ts, json FROM latest WHERE id = 1')->fetch();
    if (!$r) return null;
    return ['ts' => (int)$r['ts'], 'd' => json_decode($r['json'], true)];
}

function queue_command(string $type, array $args = [], string $origin = 'web'): int {
    if (!in_array($type, COMMANDS, true)) throw new InvalidArgumentException('Orden desconocida');
    db()->prepare('INSERT INTO cmd (ts, type, args, origin) VALUES (?, ?, ?, ?)')
        ->execute([time(), $type, $args ? json_encode($args) : null, $origin]);
    return (int)db()->lastInsertId();
}

// Aparatos vistos en menos de GHOST_MIN tramas (oídos + llamadas) y sin nombre: señales sueltas
// (un mando, un timbre, ruido que pasó la suma de control). No se muestran ni se anuncian.
const GHOST_MIN = 3;

// Redes (PAN) de la instalación Tado: las que manda la Raspberry o, si es una versión
// antigua, la más oída y cualquier otra oída al menos una décima parte de veces.
function home_pans(?array $relay): array {
    if (!$relay) return [];
    if (isset($relay['home_pans']) && is_array($relay['home_pans'])) return $relay['home_pans'];
    $p = $relay['pans'] ?? [];
    if (!$p) return [];
    $max = max($p);
    if ($max < 50) return [];
    return array_keys(array_filter($p, fn($n) => $n * 10 >= $max));
}

function is_foreign(?string $pan, array $home): bool {
    return $pan !== null && $pan !== '' && $home && !in_array($pan, $home, true);
}

function new_device_event(string $addr, ?string $pan, array $home, int $now): void {
    if (is_foreign($pan, $home))
        add_event('Aparato ajeno a Tado detectado: ' . strtoupper($addr) . ' (red ' . strtoupper($pan) . ', la tuya es '
            . strtoupper(implode('/', $home)) . '). El relay no le reenvía nada', 'warn', $now);
    else
        add_event('Nuevo dispositivo detectado: ' . strtoupper($addr), 'info', $now);
}

function device_label(array $d): string {
    return $d['name'] !== '' ? $d['name'] : ('Dispositivo ' . strtoupper((string)$d['addr']));
}

function human_secs(int $s): string {
    if ($s < 90) return $s . ' s';
    if ($s < 5400) return round($s / 60) . ' min';
    if ($s < 172800) return str_replace('.', ',', (string)round($s / 3600, 1)) . ' h';
    return str_replace('.', ',', (string)round($s / 86400, 1)) . ' días';
}

// ---------------------------------------------------------------- Telegram
function tg_api(string $method, array $params = [], ?string $token = null): ?array {
    $token = $token ?? (cfg()['telegram']['token'] ?? '');
    if ($token === '') return null;
    $ctx = stream_context_create(['http' => [
        'method' => 'POST', 'timeout' => 10, 'ignore_errors' => true,
        'header' => "Content-Type: application/json\r\n",
        'content' => json_encode($params, JSON_UNESCAPED_UNICODE),
    ]]);
    $r = @file_get_contents('https://api.telegram.org/bot' . $token . '/' . $method, false, $ctx);
    if ($r === false) return null;
    $d = json_decode($r, true);
    return is_array($d) ? $d : null;
}

function tg_send(string $html, ?string $chat = null): bool {
    $t = cfg()['telegram'] ?? [];
    $chat = $chat ?? ($t['chat_id'] ?? '');
    if (empty($t['token']) || $chat === '' || empty($t['enabled'] ?? true)) return false;
    $r = tg_api('sendMessage', ['chat_id' => $chat, 'text' => $html, 'parse_mode' => 'HTML',
        'disable_web_page_preview' => true]);
    return (bool)($r['ok'] ?? false);
}

// ---------------------------------------------------------------- avisos
// Calcula los problemas activos; los que empiezan o terminan se apuntan y se avisan por Telegram.
function evaluate_alerts(?int $now = null): array {
    $now = $now ?? time();
    $a = alert_cfg();
    $L = latest();
    $want = [];
    if ($L) {
        $d = $L['d'];
        $age = $now - $L['ts'];
        if ($age > $a['offline_min'] * 60) {
            $want['offline'] = 'La Raspberry no envía datos desde hace ' . human_secs($age);
        } else {
            $svc = $d['service']['ActiveState'] ?? null;
            $r = $d['relay'] ?? null;
            if (!$r) {
                $want['relay_down'] = 'El relay no responde' . ($svc && $svc !== 'active' ? " (servicio: $svc)" : '');
            } else {
                $lastRx = (int)($r['last_rx_at'] ?? $r['started_at'] ?? $L['ts']);
                $silence = ((int)($r['time'] ?? $L['ts'])) - $lastRx;
                if ($silence > $a['no_rx_min'] * 60) $want['deaf'] = 'El relay no recibe ningún paquete desde hace ' . human_secs($silence);
                $st = $r['radio_state'] ?? 'RX';
                if (!in_array($st, ['RX', 'RX_END', 'RX_RST', 'TXRX_SWITCH', 'init'], true)) $want['radio'] = "La radio está en un estado anómalo ($st)";
                $lim = (float)($r['settings']['duty_limit_pct'] ?? 0.9);
                if (!empty($r['settings']['duty_unlimited'])) $want['duty_off'] = 'Límite de emisión desactivado (modo pruebas): recuerda volver a activarlo';
                elseif ((float)($r['duty']['pct_last_hour'] ?? 0) >= $lim * 0.97) $want['duty'] = 'Se ha alcanzado el límite de emisión (' . $lim . ' % de la última hora): el relay deja de reenviar también los mensajes';
                if (!empty($r['settings']['paused'])) $want['paused'] = 'El relay está en pausa: escucha pero no reenvía';
            }
            $sys = $d['system'] ?? [];
            if (!empty($sys['throttled']['undervoltage_now'])) $want['power'] = 'La Raspberry tiene bajo voltaje: revisa el cargador o el cable USB';
            if (isset($sys['cpu_temp_c']) && $sys['cpu_temp_c'] >= $a['temp_c']) $want['hot'] = 'La Raspberry está muy caliente (' . $sys['cpu_temp_c'] . ' °C)';
            if (isset($sys['disk_used_pct']) && $sys['disk_used_pct'] >= $a['disk_pct']) $want['disk'] = 'La tarjeta SD está casi llena (' . $sys['disk_used_pct'] . ' %)';
        }
        if (!isset($want['offline'])) {
            $refNow = (int)($d['relay']['time'] ?? $L['ts']);
            $lim = $a['device_missing_h'] * 3600;
            $st = db()->query("SELECT addr, name, last_seen FROM devices WHERE hidden = 0 AND mute = 0 AND name != ''");
            foreach ($st as $dev) {
                if ($dev['last_seen'] > 0 && $refNow - (int)$dev['last_seen'] > $lim) {
                    $want['dev:' . $dev['addr']] = $dev['name'] . ' no se oye desde hace ' . human_secs($refNow - (int)$dev['last_seen']);
                }
            }
        }
    }

    $pdo = db();
    $cur = [];
    foreach ($pdo->query('SELECT * FROM alerts WHERE active = 1') as $r) $cur[$r['k']] = $r;
    // Sin datos no se sabe si los demás problemas siguen: se mantienen como estaban.
    if (isset($want['offline'])) {
        foreach ($cur as $k => $r) if ($k !== 'offline') $want[$k] = $r['text'];
    }
    $msgs = [];
    foreach ($want as $k => $text) {
        if (!isset($cur[$k])) {
            $pdo->prepare('INSERT INTO alerts (k, active, since, text) VALUES (?, 1, ?, ?)
                ON CONFLICT(k) DO UPDATE SET active = 1, since = excluded.since, text = excluded.text, notified = 0')
                ->execute([$k, $now, $text]);
            add_event($text, 'warn', $now);
            $msgs[] = '⚠️ ' . htmlspecialchars($text);
        } else {
            $pdo->prepare('UPDATE alerts SET text = ? WHERE k = ?')->execute([$text, $k]);
        }
    }
    // Aparatos marcados «sin avisos»: su aviso se quita sin mandar «resuelto».
    $muted = array_flip(array_map(fn($a) => 'dev:' . $a, db()->query('SELECT addr FROM devices WHERE mute = 1')->fetchAll(PDO::FETCH_COLUMN)));
    foreach ($cur as $k => $r) {
        if (!isset($want[$k]) && isset($muted[$k])) {
            $pdo->prepare('UPDATE alerts SET active = 0 WHERE k = ?')->execute([$k]);
            unset($cur[$k]);
        }
    }
    foreach ($cur as $k => $r) {
        if (!isset($want[$k])) {
            $pdo->prepare('UPDATE alerts SET active = 0 WHERE k = ?')->execute([$k]);
            $txt = 'Resuelto: ' . $r['text'] . ' (duró ' . human_secs($now - (int)$r['since']) . ')';
            add_event($txt, 'ok', $now);
            $msgs[] = '✅ ' . htmlspecialchars(preg_replace('/ desde hace .*$/', '', $r['text'])) . ' — resuelto tras ' . human_secs($now - (int)$r['since']);
        }
    }
    if ($msgs && !empty(cfg()['telegram']['chat_id'])) {
        tg_send("<b>Relay Tado</b>\n" . implode("\n", $msgs));
    }
    return $want;
}

// ---------------------------------------------------------------- sesión
function is_https(): bool {
    return (!empty($_SERVER['HTTPS']) && $_SERVER['HTTPS'] !== 'off')
        || (($_SERVER['HTTP_X_FORWARDED_PROTO'] ?? '') === 'https');
}

function start_session(): void {
    if (session_status() === PHP_SESSION_ACTIVE) return;
    session_name('tado_sid');
    session_set_cookie_params(['lifetime' => 30 * 86400, 'path' => '/', 'secure' => is_https(),
        'httponly' => true, 'samesite' => 'Lax']);
    ini_set('session.gc_maxlifetime', (string)(30 * 86400));
    session_start();
}

function logged_in(): bool { start_session(); return !empty($_SESSION['ok']); }

function csrf_token(): string {
    start_session();
    if (empty($_SESSION['csrf'])) $_SESSION['csrf'] = new_token();
    return $_SESSION['csrf'];
}

function check_csrf(): void {
    $t = $_SERVER['HTTP_X_CSRF'] ?? ($_POST['csrf'] ?? '');
    if (!is_string($t) || !hash_equals(csrf_token(), $t)) json_out(['ok' => false, 'error' => 'Sesión caducada: recarga la página'], 403);
}

// Bloqueo sencillo ante contraseñas erróneas: 10 fallos => 15 minutos
function login_blocked(): bool {
    $s = cfg();
    return ($s['fails'] ?? 0) >= 10 && time() - ($s['fail_ts'] ?? 0) < 900;
}

function try_login(string $pass): bool {
    $s = cfg();
    if (!$s || login_blocked()) return false;
    if (password_verify($pass, $s['password_hash'])) {
        if (($s['fails'] ?? 0) !== 0) { $s['fails'] = 0; save_settings($s); }
        start_session();
        session_regenerate_id(true);
        $_SESSION['ok'] = true;
        return true;
    }
    $s['fails'] = (($s['fails'] ?? 0) >= 10 ? 0 : ($s['fails'] ?? 0)) + 1;
    $s['fail_ts'] = time();
    save_settings($s);
    usleep(800000);
    return false;
}

// ---------------------------------------------------------------- respuestas
function json_out(array $d, int $code = 200): never {
    http_response_code($code);
    header('Content-Type: application/json; charset=utf-8');
    header('Cache-Control: no-store');
    echo json_encode($d, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    exit;
}

function h(string $s): string { return htmlspecialchars($s, ENT_QUOTES, 'UTF-8'); }

function base_url(): string {
    $dir = rtrim(str_replace('\\', '/', dirname($_SERVER['SCRIPT_NAME'] ?? '/')), '/');
    return (is_https() ? 'https' : 'http') . '://' . ($_SERVER['HTTP_HOST'] ?? 'localhost') . $dir;
}
