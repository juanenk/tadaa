<?php
// api.php - Recepción de datos de la Raspberry, Telegram y API del panel
//   POST api.php                    (agente, cabecera X-Token) guarda el estado y devuelve órdenes
//   POST api.php?a=tg               (Telegram, webhook) órdenes por el bot
//   GET  api.php?a=cron&k=CLAVE     comprobación periódica de avisos (cron por URL)
//   Panel (con sesión): status, history, device, device_save, positions, command, cmd,
//                       alerts, telegram, token, password, plan, plan_upload, plan_delete
declare(strict_types=1);
require __DIR__ . '/lib.php';

$s = settings();
if (!$s) json_out(['ok' => false, 'error' => 'Sin instalar'], 503);

$action = (string)($_GET['a'] ?? '');
$method = $_SERVER['REQUEST_METHOD'] ?? 'GET';

if ($action === '' && $method === 'POST') ingest($s);
if ($action === 'tg' && $method === 'POST') telegram_webhook($s);
if ($action === 'cron') {
    $k = (string)($_GET['k'] ?? '');
    if ($k === '' || !hash_equals((string)($s['cron_key'] ?? ''), $k)) json_out(['ok' => false], 403);
    json_out(['ok' => true, 'alerts' => array_keys(evaluate_alerts())]);
}

if (!logged_in()) json_out(['ok' => false, 'error' => 'Sin sesión'], 401);
session_write_close();   // no bloquear peticiones simultáneas del panel

$post = $method === 'POST';
if ($post) check_csrf();
$in = $post && $action !== 'plan_upload' ? (json_decode((string)file_get_contents('php://input'), true) ?: []) : [];

switch ($action) {
    case 'status': status(); break;
    case 'history': history((string)($_GET['r'] ?? '24h')); break;
    case 'device': device_detail((string)($_GET['addr'] ?? '')); break;
    case 'cmd': cmd_detail((int)($_GET['id'] ?? 0)); break;
    case 'plan': plan_get(); break;
    case 'device_save': if ($post) device_save($in); break;
    case 'positions': if ($post) positions_save($in); break;
    case 'command': if ($post) command($in); break;
    case 'alerts': if ($post) alerts_save($in); break;
    case 'telegram': if ($post) telegram_setup($in); break;
    case 'token': if ($post) regen_token(); break;
    case 'password': if ($post) change_password($in); break;
    case 'plan_upload': if ($post) plan_upload(); break;
    case 'plan_delete': if ($post) plan_delete(); break;
}
json_out(['ok' => false, 'error' => 'Petición no válida'], 400);

// ================================================================ Raspberry -> web
function ingest(array $s): never {
    $tok = (string)($_SERVER['HTTP_X_TOKEN'] ?? '');
    if ($tok === '' || !hash_equals($s['token_hash'], hash('sha256', $tok))) {
        usleep(300000);
        json_out(['ok' => false, 'error' => 'Clave del equipo incorrecta'], 401);
    }
    $body = file_get_contents('php://input', false, null, 0, MAX_BODY + 1);
    if ($body === false || strlen($body) > MAX_BODY) json_out(['ok' => false, 'error' => 'Demasiado grande'], 413);
    $d = json_decode($body, true);
    if (!is_array($d)) json_out(['ok' => false, 'error' => 'JSON no válido'], 400);

    $now = time();
    $pdo = db();
    $pdo->beginTransaction();
    $prev = latest();
    $gap = $prev ? $now - $prev['ts'] : null;
    // ¿Ha arrancado de nuevo? Comparando la hora de arranque de este envío y del anterior.
    $up = (int)($d['system']['uptime_s'] ?? 0);
    $pup = (int)($prev['d']['system']['uptime_s'] ?? 0);
    $rebooted = $prev && $up > 0 && $pup > 0 && abs(($now - $up) - ($prev['ts'] - $pup)) > 120;
    if ($prev === null) add_event('Primera conexión de la Raspberry', 'ok', $now);
    elseif ($gap > alert_cfg()['offline_min'] * 60) {
        add_event('La Raspberry vuelve a conectar tras ' . human_secs($gap) . ' sin datos'
            . ($rebooted ? ': se ha reiniciado (arrancó hace ' . human_secs($up) . '), así que se colgó, se cortó la luz o la reinició el vigilante. «Registro anterior» muestra qué pasó antes.'
                         : ': no se ha reiniciado, así que fue la conexión (WiFi o internet), no la Raspberry.'),
            $rebooted ? 'warn' : 'info', $now);
    } elseif ($rebooted) add_event('La Raspberry se ha reiniciado (arrancó hace ' . human_secs($up) . ')', 'info', $now);

    $r = is_array($d['relay'] ?? null) ? $d['relay'] : null;
    $bucket = $now - $now % BUCKET_S;
    $delta = ['rx' => 0, 'relayed' => 0, 'dup' => 0, 'invalid' => 0, 'skipped' => 0, 'lost' => 0, 'recoveries' => 0, 'errors' => 0];

    if ($r && isset($r['counters'])) {
        $c = $r['counters'];
        $started = (int)($r['started_at'] ?? 0);
        $pc = kv_get('prev_counters');
        $fresh = !$pc || (int)$pc['started_at'] !== $started;
        if ($pc && $fresh) add_event('El relay se ha reiniciado (' . ($r['uptime'] ?? '') . ' encendido)', 'info', $now);
        $base = $fresh ? [] : $pc['c'];
        $dv = fn(string $k) => max(0, (int)($c[$k] ?? 0) - (int)($base[$k] ?? 0));
        $delta['rx'] = $dv('rx_packets');
        $delta['relayed'] = $dv('relayed');
        $delta['dup'] = $dv('duplicates');
        $delta['invalid'] = $dv('rx_invalid') + $dv('rx_fcs_bad');
        $delta['skipped'] = $dv('skipped_paused') + $dv('skipped_pan') + $dv('skipped_strong') + $dv('skipped_duty') + $dv('skipped_duty_calls') + $dv('skipped_other') + $dv('skipped_ack') + $dv('skipped_stale') + $dv('skipped_late_call') + $dv('skipped_foreign')
            + $dv('skipped_lottery') + $dv('skipped_answered') + $dv('skipped_first');
        $delta['lost'] = $dv('rx_overflow') + $dv('rx_timeout') + $dv('rx_bad_length') + $dv('tx_errors');
        $delta['recoveries'] = $dv('recoveries') + $dv('reinits');
        $delta['errors'] = $dv('errors');
        kv_set('prev_counters', ['started_at' => $started, 'c' => $c]);
        if ($delta['recoveries'] > 0) add_event('La radio se ha recuperado sola ' . $delta['recoveries'] . ' vez/veces' . (!empty($r['last_recovery']) ? ' (último: ' . $r['last_recovery'] . ')' : ''), 'warn', $now);
        ingest_devices($r, $started, $now);
    }
    $online = $gap !== null && $gap <= 120 ? $gap : 0;
    $pdo->prepare('INSERT INTO samples (ts, n, rx, relayed, dup, invalid, skipped, lost, recoveries, errors, duty_max, temp_max, online_s)
        VALUES (?,1,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(ts) DO UPDATE SET n = n + 1, rx = rx + excluded.rx, relayed = relayed + excluded.relayed, dup = dup + excluded.dup,
        invalid = invalid + excluded.invalid, skipped = skipped + excluded.skipped, lost = lost + excluded.lost,
        recoveries = recoveries + excluded.recoveries, errors = errors + excluded.errors,
        duty_max = max(duty_max, excluded.duty_max), temp_max = max(coalesce(temp_max, -99), coalesce(excluded.temp_max, -99)),
        online_s = online_s + excluded.online_s')
        ->execute([$bucket, $delta['rx'], $delta['relayed'], $delta['dup'], $delta['invalid'], $delta['skipped'], $delta['lost'],
            $delta['recoveries'], $delta['errors'], (float)($r['duty']['pct_last_hour'] ?? 0),
            isset($d['system']['cpu_temp_c']) ? (float)$d['system']['cpu_temp_c'] : null, $online]);

    // Respuestas a órdenes
    foreach (($d['acks'] ?? []) as $ack) {
        if (!is_array($ack) || !isset($ack['id'])) continue;
        $st = $pdo->prepare('SELECT type, origin FROM cmd WHERE id = ?');
        $st->execute([(int)$ack['id']]);
        $row = $st->fetch();
        if (!$row) continue;
        $pdo->prepare('UPDATE cmd SET status = ?, ack_ts = ?, ok = ?, msg = ?, output = ? WHERE id = ?')
            ->execute([!empty($ack['ok']) ? 'done' : 'failed', $now, !empty($ack['ok']) ? 1 : 0,
                mb_substr((string)($ack['msg'] ?? ''), 0, 300), isset($ack['output']) ? mb_substr((string)$ack['output'], 0, 40000) : null, (int)$ack['id']]);
        if ($row['type'] !== 'logs' && $row['type'] !== 'ping') {
            add_event('Orden «' . cmd_name($row['type']) . '»: ' . (!empty($ack['ok']) ? 'hecha' : 'falló') . ' (' . ($ack['msg'] ?? '') . ')', !empty($ack['ok']) ? 'ok' : 'warn', $now);
        }
        if ($row['origin'] === 'telegram') tg_send((!empty($ack['ok']) ? '✅ ' : '❌ ') . htmlspecialchars(cmd_name($row['type']) . ': ' . ($ack['msg'] ?? '')));
    }

    unset($d['acks']);
    $pdo->prepare('INSERT INTO latest (id, ts, json) VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET ts = excluded.ts, json = excluded.json')
        ->execute([$now, json_encode($d, JSON_UNESCAPED_UNICODE)]);

    // Órdenes pendientes
    $pdo->prepare("UPDATE cmd SET status = 'expired' WHERE status = 'pending' AND ts < ?")->execute([$now - CMD_TTL_S]);
    $pend = $pdo->query("SELECT id, type, args FROM cmd WHERE status = 'pending' ORDER BY id LIMIT 10")->fetchAll();
    $out = [];
    foreach ($pend as $p) {
        $out[] = ['id' => (int)$p['id'], 'type' => $p['type'], 'args' => $p['args'] ? json_decode($p['args'], true) : new stdClass()];
        $pdo->prepare("UPDATE cmd SET status = 'sent', sent_ts = ? WHERE id = ?")->execute([$now, $p['id']]);
    }
    if (mt_rand(1, 500) === 1) cleanup($now);
    $pdo->commit();

    evaluate_alerts($now);
    json_out(['ok' => true, 'commands' => $out, 'interval_s' => 30]);
}

function ingest_devices(array $r, int $started, int $now): void {
    $pdo = db();
    $hour = $now - $now % 3600;
    // Hasta encontrar la configuración real de Tado (50 kBd, sync D391) el relay solo oía ruido,
    // y cada paquete de ruido creaba un «dispositivo». Se borran una vez los que no tienen nombre.
    // Lo mismo al pasar a leer bien las tramas largas (sincronización 30/32): las direcciones
    // cortas ahora se leen en el orden correcto y las tramas largas ya no crean dispositivos falsos.
    $rc = $r['radio_config'] ?? [];
    $purge = ($rc['name'] ?? '') === 'tado_gfsk_50k' ? ((int)($rc['sync_mode'] ?? 2) === 3 ? 'purged_v2' : 'purged_noise') : null;
    if ($purge && !kv_get($purge)) {
        $pdo->exec("DELETE FROM dev_hour WHERE addr IN (SELECT addr FROM devices WHERE name IS NULL OR name = '')");
        $n = $pdo->exec("DELETE FROM devices WHERE name IS NULL OR name = ''");
        kv_set('purged_noise', $now); kv_set($purge, $now);
        add_event($purge === 'purged_v2' ? "Formato de las tramas de Tado corregido: lista de dispositivos reiniciada ($n)"
            : "Configuración de radio de Tado encontrada: borrados $n dispositivos falsos creados por el ruido", 'ok', $now);
    }
    // Prueba A/B: se apunta cuándo empieza y termina, para comparar horas con y sin relay
    $ab = !empty($r['settings']['ab_test']);
    $since = kv_get('ab_since');
    if ($ab && !$since) { kv_set('ab_since', $now); add_event('Prueba A/B iniciada: el relay reenvía en las horas pares (UTC) y solo escucha en las impares', 'info', $now); }
    if (!$ab && $since) { kv_set('ab_last', [$since, $now]); db()->prepare('DELETE FROM kv WHERE k = ?')->execute(['ab_since']); add_event('Prueba A/B terminada', 'info', $now); }
    $lot = !empty($r['settings']['lottery_test']);
    $lsince = kv_get('lot_since');
    if ($lot && !$lsince) { kv_set('lot_base', lot_sums(intdiv($now, 3600) * 3600, $now)); kv_set('lot_since', $now); add_event('Sorteo por mensaje iniciado: el relay reenvía la mitad de las conversaciones, elegidas al azar', 'info', $now); }
    if (!$lot && $lsince) { kv_set('lot_last', [$lsince, $now]); db()->prepare('DELETE FROM kv WHERE k = ?')->execute(['lot_since']); add_event('Sorteo por mensaje terminado', 'info', $now); }
    $get = $pdo->prepare('SELECT * FROM devices WHERE addr = ?');
    $home = home_pans($r);
    foreach (($r['devices'] ?? []) as $dv) {
        $addr = strtolower((string)($dv['addr'] ?? ''));
        if (!preg_match('/^[0-9a-f]{4}([0-9a-f]{12})?$/', $addr)) continue;
        $get->execute([$addr]);
        $old = $get->fetch();
        $same = $old && (int)$old['prev_started'] === $started;
        $rx = (int)($dv['rx'] ?? 0); $rel = (int)($dv['relayed'] ?? 0); $to = (int)($dv['to_rx'] ?? 0); $bc = (int)($dv['beacons'] ?? 0);
        $dRx = max(0, $rx - ($same ? (int)$old['prev_rx'] : 0));
        $dRel = max(0, $rel - ($same ? (int)$old['prev_relayed'] : 0));
        $dTo = max(0, $to - ($same ? (int)$old['prev_to'] : 0));
        $dBc = max(0, $bc - ($same ? (int)$old['prev_beacons'] : 0));
        $mto = (int)($dv['msg_to'] ?? 0); $mfrom = (int)($dv['msg_from'] ?? 0);
        $dMto = max(0, $mto - ($same ? (int)$old['prev_mto'] : 0));
        $dMfrom = max(0, $mfrom - ($same ? (int)$old['prev_mfrom'] : 0));
        $lastSeen = (int)($dv['last_seen'] ?? 0);
        $lastTo = (int)($dv['last_to'] ?? 0);
        if (!$old) {
            // Con la configuración de Tado solo cuentan paquetes con suma válida, así que también
            // se guardan los destinos (las válvulas a las que llama el puente) aunque no se les oiga.
            $tado = ($r['radio_config']['name'] ?? '') === 'tado_gfsk_50k';
            if ($rx === 0 && !($tado && $to > 0)) continue;
            $pdo->prepare('INSERT INTO devices (addr, first_seen, last_seen, rx_total, relayed_total, to_total, beacons_total,
                rssi_avg, rssi_last, lqi_last, pan, prev_started, prev_rx, prev_relayed, prev_to, prev_beacons)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)')
                ->execute([$addr, $now, $lastSeen, $dRx, $dRel, $dTo, $dBc, $dv['rssi_avg'] ?? null, $dv['rssi_last'] ?? null,
                    $dv['lqi_last'] ?? null, $dv['pan'] ?? null, $started, $rx, $rel, $to, $bc]);
            if ($dRx + $dTo >= GHOST_MIN) new_device_event($addr, $dv['pan'] ?? null, $home, $now);
        } else {
            $before = (int)$old['rx_total'] + (int)$old['to_total'];
            if ($before < GHOST_MIN && $before + $dRx + $dTo >= GHOST_MIN && $old['name'] === '')
                new_device_event($addr, $dv['pan'] ?? $old['pan'], $home, $now);
            $pdo->prepare('UPDATE devices SET last_seen = max(last_seen, CAST(? AS INTEGER)), rx_total = rx_total + ?, relayed_total = relayed_total + ?,
                to_total = to_total + ?, beacons_total = beacons_total + ?, rssi_avg = coalesce(?, rssi_avg), rssi_last = coalesce(?, rssi_last),
                lqi_last = coalesce(?, lqi_last), pan = coalesce(?, pan), prev_started = ?, prev_rx = ?, prev_relayed = ?, prev_to = ?, prev_beacons = ?
                WHERE addr = ?')
                ->execute([$lastSeen, $dRx, $dRel, $dTo, $dBc, $dv['rssi_avg'] ?? null, $dv['rssi_last'] ?? null, $dv['lqi_last'] ?? null,
                    $dv['pan'] ?? null, $started, $rx, $rel, $to, $bc, $addr]);
        }
        $pdo->prepare('UPDATE devices SET prev_mto = ?, prev_mfrom = ? WHERE addr = ?')->execute([$mto, $mfrom, $addr]);
        // Conversaciones: diferencias de los contadores, sumadas a la hora en curso
        $ex = [];
        foreach (HOUR_KEYS as $k) {
            $v = (int)($dv[$k] ?? 0);
            $ex[$k] = max(0, $v - ($same ? (int)($old["prev_$k"] ?? 0) : 0));
            $pdo->prepare("UPDATE devices SET prev_$k = ? WHERE addr = ?")->execute([$v, $addr]);
        }
        $q = $dv['ack_q_avg'] ?? null;
        if ($q !== null) $pdo->prepare('UPDATE devices SET ack_q = ? WHERE addr = ?')->execute([(float)$q, $addr]);
        if (($dv['lat_ms'] ?? null) !== null && (int)($dv['lat_n'] ?? 0) >= 5)
            $pdo->prepare('UPDATE devices SET lat_ms = ? WHERE addr = ?')->execute([(float)$dv['lat_ms'], $addr]);
        if (array_sum($ex) > 0 || $q !== null) {
            $pdo->prepare('INSERT INTO dev_hour (addr, ts, ' . implode(', ', HOUR_KEYS) . ', q_sum, q_n) VALUES (?, ?, ' . implode(', ', array_fill(0, count(HOUR_KEYS), '?')) . ', ?, ?)
                ON CONFLICT(addr, ts) DO UPDATE SET ' . implode(', ', array_map(fn($k) => "$k = $k + excluded.$k", HOUR_KEYS)) . ',
                q_sum = q_sum + excluded.q_sum, q_n = q_n + excluded.q_n')
                ->execute(array_merge([$addr, $hour], array_values($ex), [$q === null ? 0 : (float)$q, $q === null ? 0 : 1]));
        }
        if ($lastTo > 0) $pdo->prepare('UPDATE devices SET last_to = max(last_to, CAST(? AS INTEGER)) WHERE addr = ?')->execute([$lastTo, $addr]);
        if ($dRx > 0 || $dRel > 0 || $dTo > 0) {
            $rssi = $dRx > 0 ? ($dv['rssi_avg'] ?? null) : null;
            $pdo->prepare('INSERT INTO dev_hour (addr, ts, rx, relayed, called, mto, mfrom, rssi_sum, rssi_n) VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(addr, ts) DO UPDATE SET rx = rx + excluded.rx, relayed = relayed + excluded.relayed,
                called = called + excluded.called, mto = mto + excluded.mto, mfrom = mfrom + excluded.mfrom,
                rssi_sum = rssi_sum + excluded.rssi_sum, rssi_n = rssi_n + excluded.rssi_n')
                ->execute([$addr, $hour, $dRx, $dRel, $dTo, $dMto, $dMfrom, $rssi === null ? 0 : (float)$rssi, $rssi === null ? 0 : 1]);
        }
    }
    // Rol automático (si el usuario no ha elegido otro): el puente es el que habla con todos,
    // o sea, el que más tráfico tiene con diferencia (o el que emite balizas 802.15.4).
    $hasBridge = (int)$pdo->query("SELECT count(*) FROM devices WHERE role = 'bridge'")->fetchColumn();
    if (!$hasBridge) {
        $b = $pdo->query('SELECT addr FROM devices WHERE beacons_total >= 20 ORDER BY beacons_total DESC LIMIT 1')->fetchColumn();
        if (!$b) {
            $top = $pdo->query('SELECT addr, rx_total + to_total AS t FROM devices ORDER BY t DESC LIMIT 2')->fetchAll();
            if ($top && $top[0]['t'] >= 40 && (count($top) < 2 || $top[0]['t'] >= 1.5 * $top[1]['t'])) $b = $top[0]['addr'];
        }
        if ($b) $pdo->prepare("UPDATE devices SET role = 'bridge' WHERE addr = ? AND role = 'unknown'")->execute([$b]);
    }
}

function cleanup(int $now): void {
    $pdo = db();
    $pdo->prepare('DELETE FROM samples WHERE ts < ?')->execute([$now - KEEP_DAYS * 86400]);
    $pdo->prepare('DELETE FROM dev_hour WHERE ts < ?')->execute([$now - KEEP_DAYS * 86400]);
    $pdo->prepare('DELETE FROM events WHERE ts < ?')->execute([$now - KEEP_DAYS * 86400]);
    $pdo->prepare('DELETE FROM cmd WHERE ts < ?')->execute([$now - 90 * 86400]);
}

function cmd_name(string $t): string {
    return ['ping' => 'comprobar conexión', 'restart_relay' => 'reiniciar relay', 'restart_agent' => 'reiniciar agente',
        'reboot' => 'reiniciar Raspberry', 'settings' => 'cambiar ajustes', 'logs' => 'ver registro', 'update' => 'actualizar software'][$t] ?? $t;
}

// ================================================================ panel
// Prueba A/B: horas completas con relay (pares, UTC) frente a sin relay (impares).
function ab_summary(): ?array {
    $since = kv_get('ab_since');
    if ($since) { $from = (int)$since; $to = time(); $running = true; }
    elseif ($last = kv_get('ab_last')) { [$from, $to] = array_map('intval', $last); $running = false; }
    else return null;
    $h0 = intdiv($from + 3599, 3600) * 3600;           // primera hora completa
    $h1 = intdiv($to, 3600) * 3600;                    // la hora en curso no cuenta
    $hours = ['on' => 0, 'off' => 0];
    for ($h = $h0; $h < $h1; $h += 3600) $hours[intdiv($h, 3600) % 2 ? 'off' : 'on']++;
    $st = db()->prepare("SELECT d.addr, ((h.ts / 3600) % 2) off, sum(h.mto) mto, sum(h.mfrom) mfrom, sum(h.rx) rx,
        sum(h.dn_msgs) dn_msgs, sum(h.dn_tx) dn_tx, sum(h.dn_ok) dn_ok, sum(h.up_msgs) up_msgs, sum(h.up_tx) up_tx, sum(h.up_ok) up_ok
        FROM dev_hour h JOIN devices d ON d.addr = h.addr WHERE d.role != 'bridge' AND d.name != '' AND d.hidden = 0
        AND h.ts >= ? AND h.ts < ? GROUP BY d.addr, off");
    $st->execute([$h0, $h1]);
    $dev = [];
    foreach ($st as $r) {
        $x = ['mto' => (int)$r['mto'], 'mfrom' => (int)$r['mfrom'], 'rx' => (int)$r['rx']];
        foreach (EX_KEYS as $k) $x[$k] = (int)$r[$k];
        $dev[$r['addr']][(int)$r['off'] ? 'off' : 'on'] = $x;
    }
    return ['running' => $running, 'from' => $from, 'to' => $to, 'hours' => $hours, 'devices' => $dev];
}

const LOT_KEYS = ['lt1_msgs', 'lt1_tx', 'lt1_ok', 'lt0_msgs', 'lt0_tx', 'lt0_ok'];

function lot_sums(int $from, int $to): array {
    $st = db()->prepare('SELECT d.addr, ' . implode(', ', array_map(fn($k) => "sum(h.$k) $k", LOT_KEYS)) . "
        FROM dev_hour h JOIN devices d ON d.addr = h.addr WHERE d.role != 'bridge' AND h.ts >= ? AND h.ts <= ? GROUP BY d.addr");
    $st->execute([$from, $to]);
    $out = [];
    foreach ($st as $r) foreach (LOT_KEYS as $k) $out[$r['addr']][$k] = (int)$r[$k];
    return $out;
}

// Sorteo por mensaje: suma de las conversaciones reenviadas (lt1) y no reenviadas (lt0) desde que empezó.
function lot_summary(): ?array {
    $since = kv_get('lot_since');
    if ($since) { $from = (int)$since; $to = time(); $running = true; }
    elseif ($last = kv_get('lot_last')) { [$from, $to] = array_map('intval', $last); $running = false; }
    else return null;
    // Los datos van por horas: se resta lo que ya había en la hora en que empezó (de un sorteo anterior).
    $base = kv_get('lot_base') ?: [];
    $dev = [];
    foreach (lot_sums(intdiv($from, 3600) * 3600, $to) as $addr => $r) {
        foreach (LOT_KEYS as $k) $r[$k] = max(0, $r[$k] - (int)($base[$addr][$k] ?? 0));
        if ($r['lt1_msgs'] + $r['lt0_msgs'] > 0) $dev[$addr] = $r;
    }
    return ['running' => $running, 'from' => $from, 'to' => $to, 'devices' => $dev];
}

function devices_merged(): array {
    $now = time();
    $rows = db()->query('SELECT addr, name, role, x, y, hidden, mute, ack_q, lat_ms, first_seen, last_seen, last_to, rx_total, relayed_total, to_total, beacons_total,
        rssi_avg, rssi_last, lqi_last, pan FROM devices ORDER BY last_seen DESC')->fetchAll();
    // Conectividad: de las horas en que el puente llamó al aparato, en cuántas se le oyó contestar
    $st = db()->prepare('SELECT addr, sum(rx) rx, sum(relayed) relayed, sum(called) called,
        sum(dn_msgs) dn_msgs, sum(dn_tx) dn_tx, sum(dn_ok) dn_ok, sum(up_msgs) up_msgs, sum(up_tx) up_tx, sum(up_ok) up_ok,
        ' . implode(', ', array_map(fn($k) => "sum($k) $k", TEST_KEYS)) . ',
        CASE WHEN sum(q_n) > 0 THEN sum(q_sum) / sum(q_n) END q24,
        sum(called > 0) h_called, sum(called > 0 AND rx > 0) h_ok FROM dev_hour WHERE ts >= ? GROUP BY addr');
    $st->execute([$now - 86400]);
    $day = [];
    foreach ($st as $r) $day[$r['addr']] = $r;
    $home = home_pans(latest()['d']['relay'] ?? null);
    foreach ($rows as &$r) {
        $r['foreign'] = is_foreign($r['pan'], $home);
        $r['ghost'] = $r['name'] === '' && in_array($r['role'], ['unknown', ''], true)
            && (int)$r['rx_total'] + (int)$r['to_total'] < GHOST_MIN;
        $r['rx_24h'] = (int)($day[$r['addr']]['rx'] ?? 0);
        $r['relayed_24h'] = (int)($day[$r['addr']]['relayed'] ?? 0);
        $r['called_24h'] = (int)($day[$r['addr']]['called'] ?? 0);
        $hc = (int)($day[$r['addr']]['h_called'] ?? 0);
        $r['hours_called'] = $hc;
        foreach (HOUR_KEYS as $k) $r[$k . '_24h'] = (int)($day[$r['addr']][$k] ?? 0);
        $r['lat_ms'] = $r['lat_ms'] === null ? null : round((float)$r['lat_ms'], 1);
        $r['ack_q_24h'] = isset($day[$r['addr']]['q24']) ? round((float)$day[$r['addr']]['q24'], 1) : null;
        $r['conn_pct'] = $hc ? (int)round(100 * (int)$day[$r['addr']]['h_ok'] / $hc) : null;
        foreach (['first_seen', 'last_seen', 'last_to', 'rx_total', 'relayed_total', 'to_total', 'beacons_total', 'hidden', 'mute'] as $k) $r[$k] = (int)$r[$k];
        $r['label'] = device_label($r);
    }
    return $rows;
}

function status(): never {
    $now = time();
    $L = latest();
    $alerts = evaluate_alerts($now);
    $pdo = db();
    $mid = strtotime('today');
    $today = $pdo->prepare('SELECT coalesce(sum(rx),0) rx, coalesce(sum(relayed),0) relayed, coalesce(sum(dup),0) dup,
        coalesce(sum(invalid),0) invalid, coalesce(sum(lost),0) lost, coalesce(sum(skipped),0) skipped,
        coalesce(sum(recoveries),0) recoveries, coalesce(sum(errors),0) errors FROM samples WHERE ts >= ?');
    $today->execute([$mid]);
    $pdo->prepare("UPDATE cmd SET status = 'expired' WHERE status = 'pending' AND ts < ?")->execute([$now - CMD_TTL_S]);
    $pdo->prepare("UPDATE cmd SET status = 'lost' WHERE status = 'sent' AND sent_ts < ?")->execute([$now - 900]);
    $cmds = $pdo->query('SELECT id, ts, type, args, origin, status, ack_ts, ok, msg, output IS NOT NULL has_output FROM cmd ORDER BY id DESC LIMIT 12')->fetchAll();
    foreach ($cmds as &$c) { $c['name'] = cmd_name($c['type']); $c['args'] = $c['args'] ? json_decode($c['args'], true) : null; }
    $tg = cfg()['telegram'] ?? [];
    json_out([
        'ok' => true,
        'now' => $now,
        'ts' => $L['ts'] ?? null,
        'age' => $L ? $now - $L['ts'] : null,
        'online' => $L && $now - $L['ts'] <= alert_cfg()['offline_min'] * 60,
        'd' => $L['d'] ?? null,
        'alerts' => db()->query('SELECT k, since, text FROM alerts WHERE active = 1 ORDER BY since')->fetchAll(),
        'today' => array_map('intval', $today->fetch()),
        'devices' => devices_merged(),
        'home_pans' => home_pans($L['d']['relay'] ?? null),
        'ab' => ab_summary(),
        'lot' => lot_summary(),
        'relay_pos' => kv_get('relay_pos'),
        'plan' => plan_file() !== null,
        'plan_opacity' => kv_get('plan_opacity', 0.35),
        'commands' => $cmds,
        'events' => $pdo->query('SELECT ts, level, text FROM events ORDER BY id DESC LIMIT 40')->fetchAll(),
        'roles' => ROLES,
        'alert_cfg' => alert_cfg(),
        'telegram' => ['token_set' => !empty($tg['token']), 'bot' => $tg['bot'] ?? null, 'chat' => $tg['chat_name'] ?? null,
            'linked' => !empty($tg['chat_id']), 'enabled' => $tg['enabled'] ?? true],
        'cron_url' => base_url() . '/api.php?a=cron&k=' . (cfg()['cron_key'] ?? ''),
    ]);
}

function history(string $range): never {
    $now = time();
    [$span, $step] = match ($range) { '7d' => [7 * 86400, 6 * 3600], '30d' => [30 * 86400, 86400], default => [86400, 3600] };
    $from = $now - $span;
    $from -= ($from + (int)date('Z')) % $step; // tramos alineados a la hora local
    $st = db()->prepare("SELECT ((ts + :z) / :st) * :st - :z AS b, sum(rx) rx, sum(relayed) relayed, sum(dup) dup, sum(invalid) invalid,
        sum(skipped) skipped, sum(lost) lost, sum(recoveries) recoveries, sum(errors) errors, max(duty_max) duty, max(temp_max) temp,
        sum(online_s) online FROM samples WHERE ts >= :f GROUP BY b ORDER BY b");
    $st->execute([':z' => (int)date('Z'), ':st' => $step, ':f' => $from]);
    $rows = [];
    foreach ($st as $r) $rows[(int)$r['b']] = $r;
    $out = [];
    for ($t = $from; $t <= $now; $t += $step) {
        $r = $rows[$t] ?? null;
        $out[] = ['t' => $t, 'rx' => (int)($r['rx'] ?? 0), 'relayed' => (int)($r['relayed'] ?? 0), 'dup' => (int)($r['dup'] ?? 0),
            'invalid' => (int)($r['invalid'] ?? 0), 'skipped' => (int)($r['skipped'] ?? 0), 'lost' => (int)($r['lost'] ?? 0),
            'recoveries' => (int)($r['recoveries'] ?? 0), 'errors' => (int)($r['errors'] ?? 0), 'duty' => $r ? (float)$r['duty'] : null,
            'temp' => $r && $r['temp'] > -99 ? (float)$r['temp'] : null, 'online' => min(1, (int)($r['online'] ?? 0) / $step)];
    }
    json_out(['ok' => true, 'step' => $step, 'rows' => $out]);
}

function device_detail(string $addr): never {
    $now = time();
    $st = db()->prepare('SELECT ts, rx, relayed, rssi_sum, rssi_n FROM dev_hour WHERE addr = ? AND ts >= ? ORDER BY ts');
    $st->execute([strtolower($addr), $now - 48 * 3600]);
    $rows = [];
    foreach ($st as $r) $rows[(int)$r['ts']] = $r;
    $out = [];
    for ($t = $now - $now % 3600 - 47 * 3600; $t <= $now; $t += 3600) {
        $r = $rows[$t] ?? null;
        $out[] = ['t' => $t, 'rx' => (int)($r['rx'] ?? 0), 'relayed' => (int)($r['relayed'] ?? 0),
            'rssi' => $r && $r['rssi_n'] > 0 ? round($r['rssi_sum'] / $r['rssi_n'], 1) : null];
    }
    // Con quién habla (según los enlaces que ve el relay ahora)
    $links = [];
    $L = latest();
    foreach (($L['d']['relay']['links'] ?? []) as $l) {
        if ($l['src'] === strtolower($addr) || $l['dst'] === strtolower($addr)) $links[] = $l;
    }
    json_out(['ok' => true, 'hours' => $out, 'links' => array_slice($links, 0, 12)]);
}

function cmd_detail(int $id): never {
    $st = db()->prepare('SELECT * FROM cmd WHERE id = ?');
    $st->execute([$id]);
    $c = $st->fetch();
    if (!$c) json_out(['ok' => false, 'error' => 'No existe'], 404);
    $c['name'] = cmd_name($c['type']);
    json_out(['ok' => true, 'cmd' => $c]);
}

function device_save(array $in): never {
    $addr = strtolower((string)($in['addr'] ?? ''));
    $name = trim(mb_substr((string)($in['name'] ?? ''), 0, 40));
    $role = (string)($in['role'] ?? 'unknown');
    if (!isset(ROLES[$role])) json_out(['ok' => false, 'error' => 'Tipo no válido'], 400);
    $st = db()->prepare('UPDATE devices SET name = ?, role = ?, hidden = ? WHERE addr = ?');
    $st->execute([$name, $role, !empty($in['hidden']) ? 1 : 0, $addr]);
    if (array_key_exists('mute', $in)) db()->prepare('UPDATE devices SET mute = ? WHERE addr = ?')->execute([!empty($in['mute']) ? 1 : 0, $addr]);
    if ($role === 'bridge') db()->prepare("UPDATE devices SET role = 'unknown' WHERE role = 'bridge' AND addr != ?")->execute([$addr]);
    if (!empty($in['forget'])) {
        db()->prepare('DELETE FROM devices WHERE addr = ?')->execute([$addr]);
        db()->prepare('DELETE FROM dev_hour WHERE addr = ?')->execute([$addr]);
    }
    json_out(['ok' => true]);
}

function positions_save(array $in): never {
    $pos = $in['positions'] ?? null;
    if (!is_array($pos)) json_out(['ok' => false, 'error' => 'Sin posiciones'], 400);
    $st = db()->prepare('UPDATE devices SET x = ?, y = ? WHERE addr = ?');
    foreach ($pos as $addr => $xy) {
        if (!is_array($xy) || count($xy) !== 2) continue;
        $x = max(0, min(1000, (float)$xy[0])); $y = max(0, min(640, (float)$xy[1]));
        if ($addr === 'relay') kv_set('relay_pos', [$x, $y]);
        else $st->execute([$x, $y, strtolower((string)$addr)]);
    }
    if (isset($in['plan_opacity'])) kv_set('plan_opacity', max(0.05, min(1, (float)$in['plan_opacity'])));
    json_out(['ok' => true]);
}

function command(array $in): never {
    $type = (string)($in['type'] ?? '');
    $args = is_array($in['args'] ?? null) ? $in['args'] : [];
    if (!in_array($type, COMMANDS, true)) json_out(['ok' => false, 'error' => 'Orden no válida'], 400);
    $id = queue_command($type, $args);
    if ($type !== 'logs' && $type !== 'ping') add_event('Orden enviada desde la web: ' . cmd_name($type), 'info');
    json_out(['ok' => true, 'id' => $id]);
}

function alerts_save(array $in): never {
    $s = cfg();
    $a = alert_cfg();
    $lim = ['offline_min' => [2, 120], 'no_rx_min' => [5, 1440], 'device_missing_h' => [1, 168], 'temp_c' => [50, 90], 'disk_pct' => [50, 99]];
    foreach ($lim as $k => [$lo, $hi]) if (isset($in[$k])) $a[$k] = max($lo, min($hi, (int)$in[$k]));
    $s['alerts'] = $a;
    save_settings($s);
    json_out(['ok' => true, 'alert_cfg' => $a]);
}

function telegram_setup(array $in): never {
    $s = cfg();
    $t = $s['telegram'] ?? [];
    $act = (string)($in['action'] ?? '');
    if ($act === 'token') {
        $tok = trim((string)($in['token'] ?? ''));
        if (!preg_match('/^\d{5,12}:[A-Za-z0-9_-]{30,50}$/', $tok)) json_out(['ok' => false, 'error' => 'Eso no parece un token de BotFather (números:letras).']);
        $me = tg_api('getMe', [], $tok);
        if (!($me['ok'] ?? false)) json_out(['ok' => false, 'error' => 'Telegram no acepta ese token: ' . ($me['description'] ?? 'sin respuesta')]);
        tg_api('deleteWebhook', [], $tok);
        $t = ['token' => $tok, 'bot' => $me['result']['username'] ?? '', 'enabled' => true, 'secret' => new_token()];
    } elseif ($act === 'link') {
        if (empty($t['token'])) json_out(['ok' => false, 'error' => 'Pon antes el token del bot']);
        tg_api('deleteWebhook');
        $up = tg_api('getUpdates', ['limit' => 50, 'timeout' => 0]);
        $chat = null;
        foreach (array_reverse($up['result'] ?? []) as $u) {
            $m = $u['message'] ?? null;
            if ($m && ($m['chat']['type'] ?? '') === 'private') { $chat = $m['chat']; break; }
        }
        if (!$chat) json_out(['ok' => false, 'error' => 'No encuentro tu mensaje. Abre el bot en Telegram, pulsa «Iniciar» (o escribe /start) y vuelve a probar.']);
        $t['chat_id'] = (string)$chat['id'];
        $t['chat_name'] = trim(($chat['first_name'] ?? '') . ' ' . ($chat['last_name'] ?? '')) ?: ($chat['username'] ?? '');
        $s['telegram'] = $t;
        save_settings($s);
        $hook = tg_api('setWebhook', ['url' => base_url() . '/api.php?a=tg', 'secret_token' => $t['secret'],
            'allowed_updates' => ['message']]);
        tg_api('setMyCommands', ['commands' => [
            ['command' => 'estado', 'description' => 'Estado del relay'],
            ['command' => 'dispositivos', 'description' => 'Dispositivos y última señal'],
            ['command' => 'reiniciar', 'description' => 'Reiniciar el relay'],
            ['command' => 'pausar', 'description' => 'Dejar de reenviar'],
            ['command' => 'reanudar', 'description' => 'Volver a reenviar'],
        ]]);
        tg_send("✅ <b>Relay Tado</b> vinculado. Te avisaré aquí si algo falla.\nEscribe /estado cuando quieras.");
        json_out(['ok' => true, 'webhook' => (bool)($hook['ok'] ?? false), 'webhook_error' => $hook['description'] ?? null]);
    } elseif ($act === 'test') {
        $ok = tg_send("🔔 Prueba de aviso del <b>Relay Tado</b>. Si lees esto, funciona.");
        json_out(['ok' => $ok, 'error' => $ok ? null : 'No se ha podido enviar']);
    } elseif ($act === 'enabled') {
        $t['enabled'] = !empty($in['enabled']);
    } elseif ($act === 'remove') {
        if (!empty($t['token'])) tg_api('deleteWebhook');
        $t = [];
    } else {
        json_out(['ok' => false, 'error' => 'Acción no válida'], 400);
    }
    $s['telegram'] = $t;
    save_settings($s);
    json_out(['ok' => true]);
}

function regen_token(): never {
    $s = cfg();
    $tok = new_token();
    $s['token_hash'] = hash('sha256', $tok);
    save_settings($s);
    add_event('Clave del equipo cambiada: hay que ponerla en la Raspberry', 'warn');
    json_out(['ok' => true, 'token' => $tok]);
}

function change_password(array $in): never {
    $s = cfg();
    if (!password_verify((string)($in['old'] ?? ''), $s['password_hash'])) json_out(['ok' => false, 'error' => 'La contraseña actual no es correcta']);
    $new = (string)($in['new'] ?? '');
    if (strlen($new) < 10) json_out(['ok' => false, 'error' => 'Mínimo 10 caracteres']);
    $s['password_hash'] = password_hash($new, PASSWORD_DEFAULT);
    save_settings($s);
    json_out(['ok' => true]);
}

// ---------------------------------------------------------------- plano de la casa
function plan_file(): ?string {
    foreach (['jpg', 'png', 'webp'] as $e) if (is_file(DATA_DIR . '/plano.' . $e)) return DATA_DIR . '/plano.' . $e;
    return null;
}

function plan_get(): never {
    $f = plan_file();
    if (!$f) { http_response_code(404); exit; }
    $types = ['jpg' => 'image/jpeg', 'png' => 'image/png', 'webp' => 'image/webp'];
    header('Content-Type: ' . $types[pathinfo($f, PATHINFO_EXTENSION)]);
    header('Cache-Control: private, max-age=300');
    readfile($f);
    exit;
}

function plan_upload(): never {
    $f = $_FILES['plan'] ?? null;
    if (!$f || $f['error'] !== UPLOAD_ERR_OK) json_out(['ok' => false, 'error' => 'No ha llegado la imagen']);
    if ($f['size'] > 4 * 1024 * 1024) json_out(['ok' => false, 'error' => 'Máximo 4 MB']);
    $info = @getimagesize($f['tmp_name']);
    $ext = ['image/jpeg' => 'jpg', 'image/png' => 'png', 'image/webp' => 'webp'][$info['mime'] ?? ''] ?? null;
    if (!$ext) json_out(['ok' => false, 'error' => 'Tiene que ser JPG, PNG o WebP']);
    foreach (['jpg', 'png', 'webp'] as $e) @unlink(DATA_DIR . '/plano.' . $e);
    if (!move_uploaded_file($f['tmp_name'], DATA_DIR . '/plano.' . $ext)) json_out(['ok' => false, 'error' => 'No se ha podido guardar']);
    json_out(['ok' => true]);
}

function plan_delete(): never {
    foreach (['jpg', 'png', 'webp'] as $e) @unlink(DATA_DIR . '/plano.' . $e);
    json_out(['ok' => true]);
}

// ================================================================ Telegram -> web
function telegram_webhook(array $s): never {
    $t = $s['telegram'] ?? [];
    $sec = (string)($_SERVER['HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN'] ?? '');
    if (empty($t['secret']) || !hash_equals($t['secret'], $sec)) json_out(['ok' => false], 403);
    $u = json_decode((string)file_get_contents('php://input'), true);
    $m = $u['message'] ?? null;
    $chat = (string)($m['chat']['id'] ?? '');
    if (!$m || $chat === '' || $chat !== (string)($t['chat_id'] ?? '')) json_out(['ok' => true]); // otros chats: se ignoran
    $cmd = strtolower(preg_replace('/@.*$/', '', strtok(trim((string)($m['text'] ?? '')), ' ')));
    $reply = match ($cmd) {
        '/estado', '/start' => tg_status_text(),
        '/dispositivos' => tg_devices_text(),
        '/reiniciar' => tg_queue('restart_relay', [], 'Reiniciando el relay…'),
        '/pausar' => tg_queue('settings', ['paused' => true], 'Pausando el reenvío…'),
        '/reanudar' => tg_queue('settings', ['paused' => false], 'Reanudando el reenvío…'),
        default => "Órdenes: /estado, /dispositivos, /reiniciar, /pausar, /reanudar",
    };
    tg_send($reply, $chat);
    json_out(['ok' => true]);
}

function tg_queue(string $type, array $args, string $text): string {
    queue_command($type, $args, 'telegram');
    add_event('Orden enviada desde Telegram: ' . cmd_name($type), 'info');
    return '⏳ ' . $text . ' (la Raspberry la recoge en menos de 30 s)';
}

function tg_status_text(): string {
    $L = latest();
    if (!$L) return 'Todavía no ha llegado ningún dato de la Raspberry.';
    $now = time();
    $alerts = evaluate_alerts($now);
    $age = $now - $L['ts'];
    $r = $L['d']['relay'] ?? null;
    $sys = $L['d']['system'] ?? [];
    $lines = ['<b>Relay Tado</b> — ' . ($age <= alert_cfg()['offline_min'] * 60 ? '🟢 en línea' : '🔴 sin conexión desde hace ' . human_secs($age))];
    if ($r) {
        $c = $r['counters'] ?? [];
        $lines[] = 'Encendido: ' . ($r['uptime'] ?? '?');
        $lines[] = 'Último paquete: hace ' . human_secs(max(0, (int)$r['time'] - (int)($r['last_rx_at'] ?? $r['time'])));
        $lines[] = 'Recibidos ' . ($c['rx_packets'] ?? 0) . ' · reenviados ' . ($c['relayed'] ?? 0) . ' · emisión ' . ($r['duty']['pct_last_hour'] ?? 0) . ' %';
    }
    if (isset($sys['cpu_temp_c'])) $lines[] = 'Raspberry: ' . $sys['cpu_temp_c'] . ' °C' . (isset($sys['wifi']['dbm']) ? ' · WiFi ' . $sys['wifi']['dbm'] . ' dBm' : '');
    $lines[] = $alerts ? "\n⚠️ " . implode("\n⚠️ ", array_map('htmlspecialchars', $alerts)) : "\nSin problemas.";
    return implode("\n", $lines);
}

function tg_devices_text(): string {
    $now = time();
    $out = ['<b>Dispositivos</b>'];
    foreach (devices_merged() as $d) {
        if ($d['hidden']) continue;
        $ago = $d['last_seen'] ? $now - $d['last_seen'] : null;
        $dot = $ago === null ? '⚪' : ($ago < 900 ? '🟢' : ($ago < 3 * 3600 ? '🟡' : '🔴'));
        $out[] = $dot . ' ' . htmlspecialchars($d['label']) . ' — ' . ($ago === null ? 'nunca' : 'hace ' . human_secs($ago))
            . ($d['rssi_avg'] !== null ? ' · ' . round((float)$d['rssi_avg']) . ' dBm' : '') . ' · ' . $d['relayed_24h'] . ' reenviados (24 h)';
    }
    return count($out) > 1 ? implode("\n", array_slice($out, 0, 30)) : 'Aún no se ha detectado ningún dispositivo.';
}
