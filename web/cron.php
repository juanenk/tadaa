<?php
// cron.php - Comprobación periódica de avisos (Hostinger → Avanzado → Cron Jobs, cada 5 minutos):
//   php /home/USUARIO/domains/tado.hotelperros.com/public_html/cron.php
// Hace falta porque si la Raspberry deja de enviar, nadie más despierta a la web para avisar.
declare(strict_types=1);
if (PHP_SAPI !== 'cli') { http_response_code(403); exit; }
require __DIR__ . '/lib.php';
if (!settings()) { fwrite(STDERR, "Sin instalar\n"); exit(1); }
$a = evaluate_alerts();
echo date('c') . ' avisos activos: ' . (implode(', ', array_keys($a)) ?: 'ninguno') . "\n";
