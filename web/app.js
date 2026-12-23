// app.js - Panel del relay Tado
'use strict';
const $ = id => document.getElementById(id);
const CSRF = document.querySelector('meta[name=csrf]').content;
const SVGNS = 'http://www.w3.org/2000/svg';
const nf = (v, d = 0) => Number(v).toLocaleString('es-ES', {minimumFractionDigits: d, maximumFractionDigits: d});
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const fmtTime = ts => new Date(ts * 1000).toLocaleString('es-ES', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
const fmtHour = ts => new Date(ts * 1000).toLocaleTimeString('es-ES', {hour: '2-digit', minute: '2-digit'});
const dur = s => s < 90 ? Math.round(s) + ' s' : s < 5400 ? Math.round(s / 60) + ' min' : s < 172800 ? nf(s / 3600, 1) + ' h' : nf(s / 86400, 1) + ' días';
const ago = (ts, now) => ts ? 'hace ' + dur(Math.max(0, now - ts)) : 'nunca';

async function api(q, body, isForm) {
  let opt = {};
  if (body !== undefined) {
    opt = {method: 'POST', headers: {'X-CSRF': CSRF}, body: isForm ? body : JSON.stringify(body)};
    if (!isForm) opt.headers['Content-Type'] = 'application/json';
  }
  const r = await fetch('api.php?a=' + q, opt);
  if (r.status === 401) { location.reload(); throw new Error('sin sesión'); }
  return r.json();
}

// ------------------------------------------------------------------ estado general
let S = null;          // última respuesta de status
let sel = null;        // dispositivo seleccionado en el mapa
let editing = false, editPos = {}, drag = null;
let fastUntil = 0, timer = null;

function statusOf(ts, now) {
  if (!ts) return {c: 'var(--mut)', k: 'none', t: 'nunca'};
  const a = now - ts;
  if (a < 900) return {c: 'var(--acc)', k: 'ok', t: 'activo'};
  if (a < 3 * 3600) return {c: 'var(--warn)', k: 'warn', t: 'hace rato'};
  return {c: 'var(--bad)', k: 'bad', t: 'perdido'};
}
// Estado de un aparato: no basta con «cuándo se le oyó». Si el puente lo está llamando
// y no se le oye contestar, es justo el caso de una válvula que se queda sin conexión.
const FAR_RSSI = -92;  // dBm medios por debajo de los cuales el relay apenas le oye
function devStatus(d, now) {
  const heard = d.last_seen ? now - d.last_seen : Infinity;
  const called = d.last_to ? now - d.last_to : Infinity;
  if (d.foreign) return {c: 'var(--mut)', k: 'foreign', t: 'ajeno a Tado'};
  if (d.role !== 'bridge') {
    if (heard < 900) return {c: 'var(--acc)', k: 'ok', t: 'contesta'};
    // Con señal muy débil en el relay, no oírle contestar no significa que no conteste al
    // puente: probablemente está lejos de la Raspberry Pi y cerca del puente.
    if (d.rssi_avg != null && d.rssi_avg <= FAR_RSSI && d.last_seen && heard < 6 * 3600)
      return {c: 'var(--mut)', k: 'far', t: 'lejos del relay'};
    if (called < 900 && d.last_to > (d.last_seen || 0) + 120) return {c: 'var(--bad)', k: 'bad', t: 'no contesta'};
    if (!d.last_seen && d.last_to) return {c: 'var(--mut)', k: 'none', t: 'no se le oye'};
  }
  return statusOf(d.last_seen, now);
}
// Aparatos a los que ayuda el relay (vacío = a todos)
const helpList = () => S.d?.relay?.settings?.help_addrs || [];
const helped = d => d.role !== 'bridge' && helpList().includes(d.addr);
// Conversaciones (mensaje + acuse en claro): % entregados y repeticiones por mensaje
const exStats = (msgs, tx, ok) => msgs ? {pct: Math.round(100 * ok / msgs), rep: (tx - msgs) / msgs, n: msgs} : null;
const exTxt = x => x ? `${x.pct} % contestados · ${nf(x.rep, 1)} repeticiones por mensaje (${nf(x.n)} mensajes)` : '-';
const connTxt = d => d.conn_pct == null ? '' : `contesta ${d.conn_pct} % de las horas`;
const rssiTxt = r => r == null ? '-' : nf(r) + ' dBm';
const rssiQ = r => r == null ? '' : r > -70 ? 'excelente' : r > -82 ? 'buena' : r > -92 ? 'justa' : 'débil';

async function refresh() {
  try { S = await api('status'); } catch (e) { return; }
  renderTop();
  if (!editing && !drag) renderMap();
  renderDevList();
  renderAB();
  renderLot();
  renderAttr();
  if (sel) renderDevPanel(false);
  renderNow();
  renderCfg();
  if (tab === 'hist') renderEvents();
}

function schedule() {
  clearTimeout(timer);
  timer = setTimeout(async () => { await refresh(); schedule(); }, Date.now() < fastUntil ? 4000 : 15000);
}

function renderTop() {
  const on = $('online');
  if (!S.d) { on.textContent = 'Esperando el primer envío de la Raspberry'; on.className = 'pill off'; $('age').textContent = ''; }
  else {
    on.textContent = S.online ? 'En línea' : 'Sin conexión';
    on.className = 'pill ' + (S.online ? '' : 'bad');
    $('age').textContent = S.online ? 'último dato ' + ago(S.ts, S.now) : 'último dato ' + fmtTime(S.ts) + ' (' + ago(S.ts, S.now) + ')';
  }
  $('alerts').innerHTML = S.alerts.map(a => `<div class="alert ${['offline', 'relay_down', 'deaf', 'radio', 'power'].includes(a.k) ? 'bad' : ''}">
    <span>⚠</span><span>${esc(a.text)}</span><small>desde ${esc(fmtTime(a.since))}</small></div>`).join('');
}

// ------------------------------------------------------------------ pestañas
// Cambio de pestaña animado: una «píldora» degradada se desliza hasta la pestaña elegida
// (con un pequeño rebote), la sección actual sale hacia un lado desenfocándose y la nueva
// entra desde el otro, con sus tarjetas apareciendo una tras otra. Respeta «reducir movimiento».
let tab = 'map', tabSeq = 0;
const tabNav = document.querySelector('.tabs');
const tabBtns = [...tabNav.querySelectorAll('button')];
const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)');
const ink = document.createElement('span');
ink.className = 'ink';
tabNav.prepend(ink);

function moveInk(b, instant) {
  if (!b) return;
  const nb = tabNav.getBoundingClientRect(), bb = b.getBoundingClientRect();
  if (instant) ink.style.transition = 'none';
  ink.style.width = bb.width + 'px';
  ink.style.transform = `translateX(${bb.left - nb.left - tabNav.clientLeft}px)`;
  if (instant) { void ink.offsetWidth; ink.style.transition = ''; }
}

function staggerIn(section) {
  const items = [];
  [...section.children].forEach(c => {
    if (c.classList.contains('hide')) return;
    if (c.classList.contains('grid') || c.classList.contains('metrics')) items.push(...c.children); else items.push(c);
  });
  items.slice(0, 10).forEach((el, i) => el.animate(
    [{opacity: 0, transform: 'translateY(18px) scale(.985)'}, {opacity: 1, transform: 'none'}],
    {duration: 560, delay: 90 + i * 55, easing: 'cubic-bezier(.22,1,.36,1)', fill: 'backwards'}));
}

function afterShow() {
  if (tab === 'hist') { loadHist(); renderEvents(); }
}

function showTab(t) {
  const to = $(t), from = document.querySelector('main > section:not(.hide)');
  const b = tabBtns.find(x => x.dataset.t === t);
  if (!to || from === to) return;
  const dir = tabBtns.indexOf(b) > tabBtns.findIndex(x => x.dataset.t === tab) ? 1 : -1;
  tabBtns.forEach(x => x.classList.toggle('on', x === b));
  moveInk(b);
  tab = t;
  const id = ++tabSeq;
  const swap = () => {
    document.querySelectorAll('main > section').forEach(s => s.classList.toggle('hide', s !== to));
    afterShow();
  };
  if (reduceMotion.matches || !to.animate || !from) { swap(); return; }
  b.querySelector('svg')?.animate([{transform: 'scale(.7)'}, {transform: 'scale(1.18)'}, {transform: 'scale(1)'}],
    {duration: 520, easing: 'cubic-bezier(.34,1.56,.64,1)'});
  from.getAnimations().forEach(a => a.cancel());
  const out = from.animate(
    [{opacity: 1, transform: 'none', filter: 'blur(0)'},
     {opacity: 0, transform: `translateX(${-dir * 32}px) scale(.985)`, filter: 'blur(6px)'}],
    {duration: 170, easing: 'cubic-bezier(.4,0,1,1)', fill: 'forwards'});
  out.onfinish = () => {
    out.cancel();
    if (id !== tabSeq) return;          // ya se pidió otra pestaña
    swap();
    if (window.scrollY > 120) window.scrollTo({top: 0, behavior: 'smooth'});
    to.animate(
      [{opacity: 0, transform: `translateX(${dir * 48}px) scale(.98)`, filter: 'blur(10px)'},
       {opacity: 1, transform: 'none', filter: 'blur(0)'}],
      {duration: 520, easing: 'cubic-bezier(.22,1,.36,1)'});
    staggerIn(to);
  };
}

tabBtns.forEach(b => b.onclick = () => showTab(b.dataset.t));
addEventListener('resize', () => moveInk(tabBtns.find(x => x.dataset.t === tab), true));
requestAnimationFrame(() => moveInk(tabBtns.find(x => x.dataset.t === tab), true));
document.fonts?.ready.then(() => moveInk(tabBtns.find(x => x.dataset.t === tab), true));

// En el móvil, deslizar el dedo a los lados cambia de pestaña (menos sobre el mapa o tablas)
let swipe = null;
document.querySelector('main').addEventListener('touchstart', e => {
  const t = e.touches[0];
  swipe = e.touches.length === 1 && !e.target.closest('.mapwrap, .tablewrap, .chart, .spark, input, select, textarea, .tabs')
    ? {x: t.clientX, y: t.clientY, at: Date.now()} : null;
}, {passive: true});
document.querySelector('main').addEventListener('touchend', e => {
  if (!swipe) return;
  const t = e.changedTouches[0], dx = t.clientX - swipe.x, dy = t.clientY - swipe.y;
  if (Math.abs(dx) > 70 && Math.abs(dy) < 45 && Date.now() - swipe.at < 600) {
    const i = tabBtns.findIndex(x => x.dataset.t === tab) + (dx < 0 ? 1 : -1);
    if (tabBtns[i]) showTab(tabBtns[i].dataset.t);
  }
  swipe = null;
}, {passive: true});

// ================================================================== PRUEBA A/B
// Por aparato: mensajes del puente por hora (si le cuesta, repite más) y cuántos contesta.
function renderAB() {
  const ab = S.ab, card = $('abcard');
  card.classList.toggle('hide', !ab);
  if (!ab) return;
  const h = ab.hours, hourNow = Math.floor((S.d?.relay?.time || S.now) / 3600);
  const head = (ab.running ? `En marcha desde ${new Date(ab.from * 1000).toLocaleString('es-ES', {dateStyle: 'short', timeStyle: 'short'})}. `
      + `Ahora: <b>${hourNow % 2 ? 'sin relay' : 'con relay'}</b> hasta las ${new Date((hourNow + 1) * 3600000).toLocaleTimeString('es-ES', {timeStyle: 'short'})}. `
      : 'Terminada. ') + `Horas completas: ${h.on} con relay y ${h.off} sin relay.`;
  const ex = x => x ? exStats(x.dn_msgs, x.dn_tx, x.dn_ok) : null;
  const cell = x => x ? `${x.pct} % · ${nf(x.rep, 1)} rep.` : '-';
  const rows = S.devices.filter(d => ab.devices[d.addr] && d.role !== 'bridge' && !d.hidden).map(d => {
    const on = ex(ab.devices[d.addr].on), off = ex(ab.devices[d.addr].off);
    const verdict = !on || !off || on.n < 20 || off.n < 20 ? '<span class="mut">faltan datos</span>'
      : off.rep - on.rep >= 0.1 || on.pct - off.pct >= 5 ? '<span class="good">mejor con relay</span>'
      : on.rep - off.rep >= 0.1 || off.pct - on.pct >= 5 ? '<span class="badc">peor con relay</span>' : 'igual';
    return `<tr><td>${helped(d) ? '★ ' : ''}${esc(d.label)}</td><td class="n">${cell(on)}</td><td class="n">${cell(off)}</td><td>${verdict}</td></tr>`;
  }).join('');
  $('abbody').innerHTML = `<p class="mut">${head}</p>
    <div class="tablewrap"><table class="list"><tr><th>Aparato</th><th>Con relay</th><th>Sin relay</th><th></th></tr>${rows}</table></div>
    <p class="mut">Cada celda: % de mensajes del puente que el aparato contestó · repeticiones por mensaje (cuando no contesta, el puente lo repite). Si el relay ayuda, con relay sube el % y bajan las repeticiones. Hacen falta al menos 1–2 días para que sea fiable.
    En los aparatos lejos del relay el % no sirve: el relay no oye sus respuestas.</p>`;
}

// Dos pruebas a la vez confundirían los resultados: marcar una desmarca la otra.
$('s_ab').addEventListener('change', () => { if ($('s_ab').checked) $('s_lot').checked = false; });
$('s_lot').addEventListener('change', () => { if ($('s_lot').checked) $('s_ab').checked = false; });

// Veredicto común a las dos comparaciones (con relay / sin relay)
function verdict(on, off) {
  if (!on || !off || on.n < 20 || off.n < 20) return '<span class="mut">faltan datos</span>';
  const better = off.rep - on.rep >= 0.1 || on.pct - off.pct >= 5, worse = on.rep - off.rep >= 0.1 || off.pct - on.pct >= 5;
  if (better && worse) return '<span class="warnc">contradictorio</span>';
  if (better) return '<span class="good">mejor con relay</span>';
  if (worse) return '<span class="badc">peor con relay</span>';
  return 'igual';
}

function renderLot() {
  const lot = S.lot, card = $('lotcard');
  card.classList.toggle('hide', !lot);
  if (!lot) return;
  const head = (lot.running ? `En marcha desde ${new Date(lot.from * 1000).toLocaleString('es-ES', {dateStyle: 'short', timeStyle: 'short'})}. `
    : 'Terminado. ') + 'Cada conversación con un aparato (mensaje, repeticiones y respuestas) se sortea: la mitad se reenvían y la otra mitad no.'
    + (S.d?.relay?.settings?.retry_only ? ' Con «Solo repeticiones», únicamente entran los mensajes que el puente tuvo que repetir.' : '');
  const cell = x => x ? `${x.pct} % · ${nf(x.rep, 1)} rep. <span class="mut">(${nf(x.n)})</span>` : '-';
  const rows = S.devices.filter(d => lot.devices[d.addr] && d.role !== 'bridge' && !d.hidden && !d.ghost).map(d => {
    const x = lot.devices[d.addr];
    const on = exStats(x.lt1_msgs, x.lt1_tx, x.lt1_ok), off = exStats(x.lt0_msgs, x.lt0_tx, x.lt0_ok);
    return `<tr><td>${helped(d) ? '★ ' : ''}${esc(d.label)}</td><td class="n">${cell(on)}</td><td class="n">${cell(off)}</td><td>${verdict(on, off)}</td></tr>`;
  }).join('') || '<tr><td colspan="4" class="mut">Aún no ha terminado ninguna conversación sorteada.</td></tr>';
  $('lotbody').innerHTML = `<p class="mut">${head}</p>
    <div class="tablewrap"><table class="list"><tr><th>Aparato</th><th>Reenviadas</th><th>No reenviadas</th><th></th></tr>${rows}</table></div>
    <p class="mut">Cada celda: % de mensajes contestados · repeticiones por mensaje (número de mensajes). Solo entran los aparatos a los que ayuda el relay (★). Con unas horas ya se ve la tendencia; con 20 o más mensajes por lado da un veredicto.</p>`;
}

// ¿A quién contesta cada aparato? Por el momento de su respuesta se sabe si oyó al puente o nuestra copia.
const attrOf = d => ({saved: d.at_saved_24h, direct: d.at_direct_24h, unclear: d.at_unclear_24h, cancel: d.at_cancel_24h,
  noack: d.at_noack_24h, overlap: d.at_overlap_24h});
function renderAttr() {
  const devs = S.devices.filter(d => d.role !== 'bridge' && !d.hidden && !d.ghost && !d.foreign
    && (d.lat_ms != null || Object.values(attrOf(d)).some(v => v > 0)));
  const rows = devs.map(d => {
    const a = attrOf(d), sent = a.saved + a.direct + a.unclear + a.noack;
    return `<tr><td>${helped(d) ? '★ ' : ''}${esc(d.label)}</td><td class="n">${d.lat_ms == null ? '-' : nf(d.lat_ms, 1) + ' ms'}</td>
      <td class="n"><b>${nf(a.saved)}</b></td><td class="n">${nf(a.direct)}</td><td class="n">${nf(a.cancel)}</td><td class="n">${nf(a.noack)}</td>
      <td class="n">${nf(a.unclear)}</td><td class="n">${a.overlap ? '<span class="badc">' + nf(a.overlap) + '</span>' : '0'}${sent ? ' <span class="mut">de ' + nf(sent) + '</span>' : ''}</td></tr>`;
  }).join('') || '<tr><td colspan="8" class="mut">Todavía sin datos: hacen falta unos minutos de tráfico.</td></tr>';
  $('attrbody').innerHTML = `<div class="tablewrap"><table class="list"><tr><th>Aparato</th><th>Contesta en</th><th>Salvados</th><th>Sobraban</th>
    <th>Cancelados</th><th>Sin respuesta</th><th>Dudosos</th><th>Encima de su respuesta</th></tr>${rows}</table></div>
    <p class="mut">El aparato contesta siempre el mismo tiempo después de oír un mensaje («Contesta en»), y nuestra copia sale unos milisegundos después del original.
    Por eso, el momento de su respuesta dice qué oyó: <b>Salvados</b> = contestó a nuestra copia (no prueba que sin ella se hubiera perdido: eso lo dice el sorteo);
    <b>Sobraban</b> = ya había oído al puente; <b>Cancelados</b> = contestó antes de que saliera la copia y no se envió;
    <b>Sin respuesta</b> = no se le oyó contestar tras la copia; <b>Encima de su respuesta</b> = nuestra copia salió justo cuando contestaría al puente y podría taparla.</p>`;
}

// ================================================================== MAPA
const W = 1000, H = 640, RELAY_DEF = [420, 320];

// Sin nombre y señal suelta o de otra red (vecinos o tramas con errores): no se muestran salvo con «Mostrar ocultos».
const stray = d => !d.hidden && (d.ghost || (d.foreign && !d.name));

function visibleDevices() {
  return S.devices.filter(d => !(d.hidden || stray(d)) || $('showhidden').checked);
}

function defaultLayout(devs, relayPos) {
  // El puente a la izquierda del relay; el resto en columnas a la derecha, sin solaparse:
  // primero los aparatos a los que ayuda el relay (★), luego los que tienen nombre
  // (por orden alfabético) y al final los que aún no se han identificado.
  const out = {};
  devs.filter(d => d.role === 'bridge').forEach((d, i) => out[d.addr] = [120, relayPos[1] - 40 + i * 150]);
  const rank = d => (helped(d) ? 0 : d.name ? 1 : 2);
  const others = devs.filter(d => d.role !== 'bridge')
    .sort((a, b) => rank(a) - rank(b) || (a.name || a.addr).localeCompare(b.name || b.addr, 'es'));
  const cols = others.length > 10 ? 3 : 2;
  const perCol = Math.max(1, Math.ceil(others.length / cols));
  const xs = cols === 3 ? [620, 770, 920] : [660, 880];
  const top = 70, step = Math.min(150, (H - 2 * top) / Math.max(1, perCol - 1));
  others.forEach((d, i) => {
    const c = Math.floor(i / perCol), r = i % perCol;
    const n = Math.min(perCol, others.length - c * perCol);
    const y0 = H / 2 - (n - 1) * step / 2;  // centrar cada columna
    out[d.addr] = [xs[c], y0 + r * step];
  });
  return out;
}

function positions() {
  const relay = editPos.relay || S.relay_pos || RELAY_DEF;
  const devs = visibleDevices();
  const def = defaultLayout(devs.filter(d => d.x == null), relay);
  const pos = {relay};
  devs.forEach(d => pos[d.addr] = editPos[d.addr] || (d.x != null ? [d.x, d.y] : def[d.addr]));
  return pos;
}

function el(tag, attrs, parent) {
  const e = document.createElementNS(SVGNS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(e);
  return e;
}

const ICONS = {
  // dibujados en una caja de 24x24 centrada en el nodo
  bridge: 'M4 11l8-6 8 6M6 10v9h12v-9M10 19v-5h4v5',
  valve: 'M7 4h10M12 4v4M6 8h12v12H6zM9 11v6M12 11v6M15 11v6',
  thermostat: 'M10 4a2 2 0 014 0v9a4 4 0 11-4 0zM12 10v6',
  sensor: 'M12 3a9 9 0 019 9M12 7a5 5 0 015 5M12 11a1 1 0 011 1M5 21l7-9',
  other: 'M5 5h14v14H5z',
  unknown: 'M9.5 9a2.5 2.5 0 115 .5c0 1.5-2.5 2-2.5 3.5M12 17h.01',
  relay: 'M12 12v9M8 21h8M7.5 7.5a6.4 6.4 0 000 9M16.5 7.5a6.4 6.4 0 010 9M4.6 4.6a10.5 10.5 0 000 14.8M19.4 4.6a10.5 10.5 0 010 14.8M12 10.5a1.5 1.5 0 100 3 1.5 1.5 0 000-3z',
};

function renderMap() {
  const svg = $('mapsvg');
  svg.innerHTML = '';
  svg.classList.toggle('editing', editing);
  const now = S.d?.relay?.time || S.now;
  if (S.plan) {
    el('image', {href: 'api.php?a=plan&v=' + (S.planV || 0), x: 0, y: 0, width: W, height: H,
      preserveAspectRatio: 'xMidYMid meet', opacity: S.plan_opacity}, svg);
  } else {
    const g = el('g', {class: 'grid'}, svg);
    for (let x = 50; x < W; x += 50) el('line', {x1: x, y1: 0, x2: x, y2: H}, g);
    for (let y = 40; y < H; y += 50) el('line', {x1: 0, y1: y, x2: W, y2: y}, g);
  }
  const devs = visibleDevices();
  const pos = positions();
  const rp = pos.relay;
  const maxRel = Math.max(1, ...devs.map(d => d.relayed_24h));

  if (!devs.length) {
    el('text', {x: W / 2, y: H - 60, class: 'empty'}, svg).textContent =
      S.d ? 'Todavía no se ha oído ningún dispositivo' : 'Esperando datos de la Raspberry…';
  }

  // Enlaces dispositivo ↔ relay
  const links = el('g', {}, svg);
  devs.forEach(d => {
    const p = pos[d.addr];
    const st = devStatus(d, now);
    const w = 2 + 10 * Math.log10(1 + d.relayed_24h) / Math.log10(1 + maxRel);
    const path = `M${p[0]},${p[1]} L${rp[0]},${rp[1]}`;
    const ln = el('path', {d: path, class: 'link' + (st.k !== 'ok' ? ' stale' : ''), stroke: st.c,
      'stroke-width': w.toFixed(1), opacity: st.k === 'ok' ? 0.75 : 0.5}, links);
    ln.dataset.addr = d.addr;
    // Paquetes "viajando" si se ha oído en los últimos 5 minutos
    if (now - d.last_seen < 300 && d.rx_24h > 0) {
      const dirs = d.role === 'bridge' ? [path, `M${rp[0]},${rp[1]} L${p[0]},${p[1]}`] : [path];
      dirs.forEach((pp, i) => {
        const c = el('circle', {r: 4.5, class: 'flow'}, links);
        el('animateMotion', {dur: (2.2 + (d.addr.charCodeAt(0) % 5) * 0.25) + 's', repeatCount: 'indefinite',
          path: pp, begin: (i * 1.1) + 's'}, c);
      });
    }
    if (d.relayed_24h > 0) {
      const mx = (p[0] * 0.55 + rp[0] * 0.45), my = (p[1] * 0.55 + rp[1] * 0.45) - 8;
      el('text', {x: mx, y: my, class: 'badge'}, links).textContent = '↻ ' + nf(d.relayed_24h);
    }
  });

  // Relay
  const relayOk = S.online && !S.alerts.some(a => ['deaf', 'radio', 'relay_down'].includes(a.k));
  const rc = !S.d ? 'var(--mut)' : !S.online ? 'var(--bad)' : relayOk ? 'var(--gold)' : 'var(--warn)';
  const rg = node('relay', rp, 38, rc, 'relay', 'Relay', S.d ? (S.online ? 'recibidos hoy ' + nf(S.today.rx) : 'sin conexión') : '', svg);
  if (relayOk && now - (S.d?.relay?.last_rx_at || 0) < 120) {
    const pc = el('circle', {cx: 0, cy: 0, r: 40, fill: 'none', stroke: rc, 'stroke-width': 2}, rg);
    el('animate', {attributeName: 'r', from: 40, to: 70, dur: '2.4s', repeatCount: 'indefinite'}, pc);
    el('animate', {attributeName: 'opacity', from: 0.6, to: 0, dur: '2.4s', repeatCount: 'indefinite'}, pc);
  }

  devs.forEach(d => {
    const st = devStatus(d, now);
    const sub = d.role === 'bridge' ? (d.rssi_avg != null ? nf(d.rssi_avg) + ' dBm · ' : '') + ago(d.last_seen, now)
      : st.t + (d.conn_pct != null ? ' · ' + d.conn_pct + ' %' : '') + (d.rssi_avg != null ? ' · ' + nf(d.rssi_avg) + ' dBm' : '');
    node(d.addr, pos[d.addr], d.role === 'bridge' ? 34 : 28, st.c, d.role, (helped(d) ? '★ ' : '') + d.label + (d.mute ? ' 🔕' : ''), sub, svg);
  });
  const wrap = svg.parentElement;
  if (!wrap.dataset.centered && wrap.scrollWidth > wrap.clientWidth) {
    wrap.dataset.centered = 1;
    wrap.scrollLeft = (wrap.scrollWidth * rp[0] / W) - wrap.clientWidth / 2;
  }
  $('maphint').textContent = editing ? 'Arrastra los puntos a su sitio (por ejemplo, encima del plano) y pulsa «Guardar posiciones».'
    : devs.length ? 'Toca un dispositivo para ver sus datos y ponerle nombre.' : '';
}

function node(id, p, r, color, role, label, sub, svg) {
  const g = el('g', {class: 'node' + (sel === id ? ' sel' : ''), transform: `translate(${p[0].toFixed(1)},${p[1].toFixed(1)})`}, svg);
  g.dataset.id = id;
  el('circle', {r: r + 7, class: 'halo', stroke: color}, g);
  el('circle', {r, class: 'body', stroke: color}, g);
  const s = r / 20;
  el('path', {d: ICONS[role] || ICONS.unknown, class: 'ic', transform: `translate(${-12 * s},${-12 * s}) scale(${s})`}, g);
  el('text', {y: r + 22}, g).textContent = label.length > 26 ? label.slice(0, 25) + '…' : label;
  if (sub) el('text', {y: r + 39, class: 'sub'}, g).textContent = sub;
  g.addEventListener('pointerdown', ev => onNodeDown(ev, id, g));
  g.addEventListener('click', () => { if (!editing && !g.dataset.moved) selectDevice(id); });
  return g;
}

function svgPoint(ev) {
  const svg = $('mapsvg');
  const pt = svg.createSVGPoint();
  pt.x = ev.clientX; pt.y = ev.clientY;
  return pt.matrixTransform(svg.getScreenCTM().inverse());
}

function onNodeDown(ev, id, g) {
  if (!editing) return;
  ev.preventDefault();
  g.setPointerCapture(ev.pointerId);
  const start = svgPoint(ev);
  const pos = positions()[id];
  drag = {id, g, dx: pos[0] - start.x, dy: pos[1] - start.y};
  g.onpointermove = e => {
    const p = svgPoint(e);
    const x = Math.max(20, Math.min(W - 20, p.x + drag.dx)), y = Math.max(20, Math.min(H - 50, p.y + drag.dy));
    editPos[id] = [x, y];
    g.setAttribute('transform', `translate(${x.toFixed(1)},${y.toFixed(1)})`);
    redrawLinks();
  };
  g.onpointerup = () => { g.onpointermove = null; drag = null; renderMap(); };
}

function redrawLinks() {
  const pos = positions();
  document.querySelectorAll('#mapsvg .link').forEach(l => {
    const p = pos[l.dataset.addr];
    if (p) l.setAttribute('d', `M${p[0]},${p[1]} L${pos.relay[0]},${pos.relay[1]}`);
  });
}

$('edit').onclick = () => {
  editing = true; editPos = {};
  $('edit').classList.add('hide'); $('savepos').classList.remove('hide'); $('cancelpos').classList.remove('hide');
  renderMap();
};
$('cancelpos').onclick = () => { editing = false; editPos = {}; endEdit(); };
$('savepos').onclick = async () => {
  // Se guardan todas las posiciones visibles (también las calculadas), para que no se muevan solas.
  const all = positions();
  const r = await api('positions', {positions: all});
  if (r.ok) { editing = false; editPos = {}; await refresh(); }
  endEdit();
};
function endEdit() {
  $('edit').classList.remove('hide'); $('savepos').classList.add('hide'); $('cancelpos').classList.add('hide');
  renderMap();
}
$('showhidden').onchange = () => { renderMap(); renderDevList(); };

// ------------------------------------------------------------------ lista y ficha de dispositivo
function renderDevList() {
  const now = S.d?.relay?.time || S.now;
  const devs = visibleDevices();
  $('devlist').innerHTML = devs.length ? `<tr><th>Dispositivo</th><th>Tipo</th><th>Oído</th><th>Conexión 24 h</th><th>Entregados 24 h</th><th>Señal</th><th class="n">Reenviados 24 h</th><th class="n">Total</th></tr>` +
    devs.map(d => {
      const st = devStatus(d, now);
      return `<tr data-a="${esc(d.addr)}"><td><span class="dot" style="--c:${st.c}"></span>${esc(d.label)}${d.mute ? ' 🔕' : ''}${d.hidden ? ' <span class="mut">(oculto)</span>' : ''}${d.ghost ? ' <span class="mut">(señal suelta)</span>' : ''}${d.foreign ? ' <span class="mut">· ajeno, red ' + esc(d.pan.toUpperCase()) + '</span>' : ''}</td>
        <td>${esc(S.roles[d.role] || d.role)}</td><td>${esc(ago(d.last_seen, now))}</td>
        <td>${d.role === 'bridge' || d.conn_pct == null ? '-' : esc(d.conn_pct + ' % (' + st.t + ')')}</td>
        <td>${(x => d.role === 'bridge' || !x ? '-' : esc(x.pct + ' % · ' + nf(x.rep, 1) + ' rep.'))(exStats(d.dn_msgs_24h, d.dn_tx_24h, d.dn_ok_24h))}</td><td>${esc(rssiTxt(d.rssi_avg))}</td>
        <td class="n">${nf(d.relayed_24h)}</td><td class="n">${nf(d.relayed_total)}</td></tr>`;
    }).join('') + (n => n && !$('showhidden').checked ? `<tr><td colspan="8" class="mut">${n} aparato(s) sin nombre oculto(s): de otras redes (vecinos o tramas que llegaron con errores) o casi nunca oídos. «Mostrar ocultos» los enseña; si uno ajeno te interesa, ponle nombre y se quedará a la vista.</td></tr>` : '')(S.devices.filter(stray).length)
    : '<tr><td class="mut">Ninguno todavía.</td></tr>';
  $('devlist').querySelectorAll('tr[data-a]').forEach(tr => tr.onclick = () => { selectDevice(tr.dataset.a); $('devpanel').scrollIntoView({behavior: 'smooth', block: 'nearest'}); });
}

function selectDevice(id) {
  sel = sel === id ? null : id;
  renderMap();
  renderDevPanel(true);
}

async function renderDevPanel(loadChart) {
  const p = $('devpanel');
  if (!sel) { p.classList.add('hide'); return; }
  p.classList.remove('hide');
  const now = S.d?.relay?.time || S.now;
  if (sel === 'relay') {
    const r = S.d?.relay;
    p.innerHTML = `<div class="devhead"><h2>Relay (Raspberry)</h2><button class="btn sec small" id="dpclose">Cerrar</button></div>
      <p class="mut">Escucha a todos los dispositivos y reenvía sus mensajes para que lleguen más lejos. Detalles en la pestaña Estado.</p>
      <table class="kv"><tr><td>Recibidos hoy</td><td>${nf(S.today.rx)}</td></tr><tr><td>Reenviados hoy</td><td>${nf(S.today.relayed)}</td></tr>
      <tr><td>Último paquete</td><td>${esc(ago(r?.last_rx_at, now))}</td></tr><tr><td>Dispositivos oídos</td><td>${S.devices.length}</td></tr></table>`;
    $('dpclose').onclick = () => selectDevice('relay');
    return;
  }
  const d = S.devices.find(x => x.addr === sel);
  if (!d) { sel = null; p.classList.add('hide'); return; }
  if (!loadChart && p.contains(document.activeElement)) return; // no pisar lo que se está escribiendo
  const st = devStatus(d, now);
  p.innerHTML = `<div class="devhead"><div><h2>${esc(d.label)}</h2><span class="pill ${st.k === 'ok' ? '' : st.k === 'warn' ? 'warn' : 'bad'}">${esc(st.t)}</span>
      <span class="mut"> dirección ${esc(d.addr.toUpperCase())}${d.pan ? ' · red ' + esc(d.pan.toUpperCase()) : ''}</span></div>
      <button class="btn sec small" id="dpclose">Cerrar</button></div>
    <div class="devform">
      <label>Nombre<input id="dn" maxlength="40" placeholder="p. ej. Válvula dormitorio" value="${esc(d.name)}"></label>
      <label>Tipo<select id="dr">${Object.entries(S.roles).map(([k, v]) => `<option value="${k}" ${k === d.role ? 'selected' : ''}>${esc(v)}</option>`).join('')}</select></label>
      <button class="btn" id="dsave">Guardar</button>
    </div>
    ${d.foreign ? `<p class="note">Este aparato <b>no es de tu instalación Tado</b>: emite en otra red (${esc(d.pan.toUpperCase())}; la tuya es ${esc((S.home_pans || []).join('/').toUpperCase() || '-')}).
      ${S.d?.relay?.settings?.isolate_foreign === false ? 'El aislamiento está desactivado en Ajustes, así que el relay sí reenvía sus mensajes.' : 'El relay está aislándolo: no reenvía nada suyo.'}
      Suele ser de un vecino o de otro aparato de 868 MHz (alarma, timbre, mando, enchufe). La señal y las horas a las que se le oye ayudan a saber qué es; puedes ponerle nombre y ocultarlo.</p>` : ''}
    ${d.ghost ? '<p class="mut">Señal suelta: ' + (+d.rx_total ? 'solo se ha oído ' + (d.rx_total + d.to_total) + ' vez/veces' : 'nunca se le ha oído emitir, solo aparece como destino de tramas que seguramente llegaron con errores') + '. No se muestra en el mapa.</p>' : ''}
    <label class="inline"><input type="checkbox" id="dh" ${d.hidden ? 'checked' : ''}> Ocultar del mapa (por ejemplo, si es de un vecino)</label>
    ${d.role === 'bridge' ? '' : `<label class="inline"><input type="checkbox" id="dmute" ${d.mute ? 'checked' : ''}> 🔕 Sin avisos de conexión
      <span class="mut">(no te avisa si deja de oírse; útil para los que están lejos y la pierden de vez en cuando)</span></label>`}
    ${d.role === 'bridge' ? '' : `<label class="inline"><input type="checkbox" id="dhelp" ${helped(d) ? 'checked' : ''}> ★ Ayudar a este aparato
      <span class="mut">(si marcas alguno, el relay solo reenvía lo que va a ellos o viene de ellos; ${helpList().length ? 'ahora: ' + helpList().length + ' marcado(s)' : 'ahora ayuda a todos'})</span></label>`}
    <div class="grid" style="margin-top:12px">
      <table class="kv">
        <tr><td>Oído por última vez</td><td>${esc(ago(d.last_seen, now))}</td></tr>
        <tr><td>Visto por primera vez</td><td>${esc(fmtTime(d.first_seen))}</td></tr>
        <tr><td>Señal media</td><td>${esc(rssiTxt(d.rssi_avg))} <span class="mut">${esc(rssiQ(d.rssi_avg))}</span></td></tr>
        <tr><td>Última señal</td><td>${esc(rssiTxt(d.rssi_last))}</td></tr>
      </table>
      <table class="kv">
        <tr><td>Mensajes oídos (24 h / total)</td><td>${nf(d.rx_24h)} / ${nf(d.rx_total)}</td></tr>
        <tr><td>Reenviados (24 h / total)</td><td>${nf(d.relayed_24h)} / ${nf(d.relayed_total)}</td></tr>
        <tr><td>Llamadas del puente (24 h / total)</td><td>${nf(d.called_24h)} / ${nf(d.to_total)}</td></tr>
        <tr><td>Última llamada del puente</td><td>${esc(d.last_to ? ago(d.last_to, now) : '-')}</td></tr>
        <tr><td>Conexión (24 h)</td><td>${d.conn_pct == null ? '-' : esc(connTxt(d) + ' en que lo llamó el puente (' + d.hours_called + ' h)')}</td></tr>
        ${d.role === 'bridge' ? '' : `<tr><td>Contesta en</td><td>${d.lat_ms == null ? '-' : esc(nf(d.lat_ms, 1) + ' ms tras el mensaje')}</td></tr>
        <tr><td>Copias del relay (24 h)</td><td>${esc((a => `${a.saved} salvados · ${a.direct} sobraban · ${a.cancel} cancelados · ${a.noack} sin respuesta`)(attrOf(d)))}</td></tr>
        <tr><td>Mensajes del puente (24 h)</td><td>${esc(exTxt(exStats(d.dn_msgs_24h, d.dn_tx_24h, d.dn_ok_24h)))}</td></tr>
        <tr><td>Mensajes al puente (24 h)</td><td>${esc(exTxt(exStats(d.up_msgs_24h, d.up_tx_24h, d.up_ok_24h)))}</td></tr>
        <tr><td>Dato de sus acuses <span class="mut">(¿señal? sin confirmar)</span></td><td>${d.ack_q_24h == null ? '-' : nf(d.ack_q_24h)}</td></tr>`}
      </table>
    </div>
    <div class="k" style="margin-top:8px">Últimas 48 horas</div>
    <div class="spark" id="dspark"></div><div class="legend"><span style="--c:var(--c-rx)">oídos</span><span style="--c:var(--c-rel)">reenviados</span><span style="--c:var(--c-temp)">señal (dBm)</span></div>
    <div id="dlinks" class="mut" style="margin-top:8px"></div>
    <p style="margin-top:14px"><button class="btn sec small" id="dforget">Olvidar este dispositivo</button></p>`;
  $('dpclose').onclick = () => selectDevice(d.addr);
  if ($('dmute')) $('dmute').onchange = async () => {
    const r = await api('device_save', {addr: d.addr, name: $('dn').value, role: $('dr').value, hidden: $('dh').checked, mute: $('dmute').checked});
    if (r.ok) await refresh();
  };
  $('dsave').onclick = async () => {
    const r = await api('device_save', {addr: d.addr, name: $('dn').value, role: $('dr').value, hidden: $('dh').checked,
      ...($('dmute') ? {mute: $('dmute').checked} : {})});
    if (r.ok) { await refresh(); renderDevPanel(true); }
  };
  if ($('dhelp')) $('dhelp').onchange = async () => {
    const set = new Set(helpList());
    $('dhelp').checked ? set.add(d.addr) : set.delete(d.addr);
    const id = await sendCmd('settings', {help_addrs: [...set]});
    if (id) $('dhelp').parentElement.querySelector('.mut').textContent = '(enviado; se aplica en menos de 30 s)';
  };
  $('dforget').onclick = async () => {
    if (!confirm('¿Olvidar ' + d.label + '? Se borra su historial. Si vuelve a oírse, aparecerá como nuevo.')) return;
    await api('device_save', {addr: d.addr, name: '', role: 'unknown', forget: true});
    sel = null; await refresh();
  };
  const r = await api('device&addr=' + encodeURIComponent(d.addr));
  if (!r.ok || sel !== d.addr) return;
  drawDeviceChart($('dspark'), r.hours);
  const name = a => { const x = S.devices.find(z => z.addr === a); return a === 'ffff' ? 'todos (difusión)' : x ? x.label : a.toUpperCase(); };
  $('dlinks').innerHTML = r.links.length ? 'Conversaciones que oye el relay: ' + r.links.map(l =>
    `${esc(name(l.src))} → ${esc(name(l.dst))} (${nf(l.rx)})`).join(' · ') : '';
}

function drawDeviceChart(box, rows) {
  const w = 600, h = 110, pad = 4;
  const max = Math.max(1, ...rows.map(r => r.rx));
  const bw = (w - pad * 2) / rows.length;
  let s = `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">`;
  rows.forEach((r, i) => {
    const x = pad + i * bw;
    const hr = (h - 20) * r.rx / max, hl = (h - 20) * r.relayed / max;
    s += `<rect x="${x + 1}" y="${h - 14 - hr}" width="${bw - 2}" height="${hr}" fill="var(--c-rx)" opacity=".55"/>`;
    s += `<rect x="${x + 1}" y="${h - 14 - hl}" width="${bw - 2}" height="${hl}" fill="var(--c-rel)"/>`;
  });
  const pts = rows.map((r, i) => r.rssi == null ? null : [pad + (i + .5) * bw, (h - 14) - (h - 24) * (r.rssi + 105) / 65]).filter(Boolean);
  if (pts.length > 1) s += `<polyline points="${pts.map(p => p.join(',')).join(' ')}" fill="none" stroke="var(--c-temp)" stroke-width="1.6"/>`;
  [0, 24, 47].forEach(i => s += `<text x="${i === 47 ? w - pad : pad + i * bw}" y="${h - 2}" text-anchor="${i === 47 ? 'end' : 'start'}">${fmtHour(rows[i].t)}</text>`);
  box.innerHTML = s + '</svg>';
}

// ================================================================== ESTADO
function renderNow() {
  const d = S.d, r = d?.relay, sys = d?.system || {}, now = S.now;
  const rt = r?.time || now;
  if (r) {
    const silence = rt - (r.last_rx_at || r.started_at);
    $('lastrx').textContent = r.last_rx_at ? dur(silence) : 'nunca';
    $('lastrx').className = 'v ' + (silence < 300 ? 'good' : silence < 1800 ? 'warnc' : 'badc');
    $('lastrxtxt').textContent = r.last_packet_rssi != null ? 'señal ' + nf(r.last_packet_rssi) + ' dBm' : '';
    $('duty').textContent = nf(r.duty.pct_last_hour, 2) + ' %';
    $('dutytxt').textContent = r.settings?.duty_unlimited ? 'SIN LÍMITE (modo pruebas)'
      : 'límite ' + nf(r.settings?.duty_limit_pct ?? 0.9, 2) + ' % · llamadas hasta ' + nf((r.settings?.duty_limit_pct ?? 0.9) * (r.settings?.calls_share_pct ?? 50) / 100, 2) + ' %';
    $('up').textContent = r.uptime.replace(/ \d+s$/, '');
    $('uptxt').textContent = 'relay · Raspberry ' + (sys.uptime_s ? dur(sys.uptime_s) : '-');
  } else {
    ['lastrx', 'duty', 'up'].forEach(k => $(k).textContent = '-');
    $('lastrxtxt').textContent = d ? (d.relay_error || 'el relay no responde') : '';
  }
  $('trel').textContent = nf(S.today.relayed);
  $('treltxt').textContent = 'de ' + nf(S.today.rx) + ' recibidos';

  const c = r?.counters || {};
  const fcs = r?.fcs?.valid_ratio;
  const kv = (rows) => rows.filter(x => x).map(([k, v, cls]) => `<tr><td>${esc(k)}</td><td class="${cls || ''}">${esc(v)}</td></tr>`).join('');
  $('relaykv').innerHTML = r ? kv([
    ['Servicio', (d.service?.ActiveState || '?') + (d.service?.NRestarts > 0 ? ' · ' + d.service.NRestarts + ' reinicios' : ''), d.service?.ActiveState === 'active' ? 'good' : 'badc'],
    ['Radio', r.radio_state, ['RX', 'RX_END', 'RX_RST'].includes(r.radio_state) ? 'good' : 'warnc'],
    ['Estado', r.settings?.paused ? 'en pausa (no reenvía)' : 'reenviando', r.settings?.paused ? 'warnc' : ''],
    ['Frecuencia', nf(r.radio_config.frequency_hz / 1e6, 3) + ' MHz · ' + nf(r.radio_config.data_rate_baud / 1000, 1) + ' kBd'],
    ['Chip', r.chip || '-'],
    ['Tramas con FCS válido', fcs == null ? '-' : nf(fcs * 100) + ' % de ' + r.fcs.sample],
    ['Redes (PAN) oídas', Object.entries(r.pans || {}).map(([k, v]) => k.toUpperCase() + ' (' + nf(v) + ')').join(', ') || '-'],
    ['Recuperaciones de la radio', nf((c.recoveries || 0) + (c.reinits || 0)), (c.recoveries || 0) + (c.reinits || 0) ? 'warnc' : ''],
    ['Errores', nf(c.errors || 0), c.errors ? 'warnc' : ''],
    r.last_error && ['Último error', r.last_error + ' (' + ago(r.last_error_at, rt) + ')'],
  ]) : `<tr><td class="badc">${esc(d ? (d.relay_error || 'Sin datos del relay') : 'Sin datos')}</td></tr>`;

  const thr = sys.throttled;
  $('syskv').innerHTML = d ? kv([
    ['Modelo', sys.model || '-'],
    ['Temperatura', sys.cpu_temp_c != null ? nf(sys.cpu_temp_c, 1) + ' °C' : '-', sys.cpu_temp_c >= 70 ? 'warnc' : ''],
    ['Alimentación', !thr ? '-' : thr.undervoltage_now ? 'BAJO VOLTAJE ahora' : thr.undervoltage_since_boot ? 'bajo voltaje desde el arranque' : 'correcta',
      !thr ? '' : thr.undervoltage_now ? 'badc' : thr.undervoltage_since_boot ? 'warnc' : 'good'],
    ['WiFi', sys.wifi ? (sys.wifi.ssid ? sys.wifi.ssid + ' · ' : '') + nf(sys.wifi.dbm) + ' dBm' : '-'],
    ['IP en casa', sys.ip || '-'],
    ['Carga · memoria · disco', [sys.load1 != null ? nf(sys.load1, 2) : '-', sys.mem_used_pct != null ? nf(sys.mem_used_pct) + ' %' : '-', sys.disk_used_pct != null ? nf(sys.disk_used_pct) + ' %' : '-'].join(' · ')],
    ['Sistema', sys.os || '-'],
    ['Versión', (d.agent_version ? 'v' + d.agent_version : '') + (sys.git ? ' · ' + sys.git : '')],
  ]) : '';
  const t = S.today;
  $('todaykv').innerHTML = kv([
    ['Recibidos', nf(t.rx)], ['Reenviados', nf(t.relayed)], ['Repetidos (ya reenviados)', nf(t.dup)],
    ['Descartados por filtros', nf(t.skipped)], ['Ruido o tramas dañadas', nf(t.invalid)],
    ['Perdidos (radio)', nf(t.lost), t.lost ? 'warnc' : ''], ['Recuperaciones', nf(t.recoveries), t.recoveries ? 'warnc' : ''],
  ]);

  const paused = !!r?.settings?.paused;
  $('pausebtn').textContent = paused ? 'Reanudar reenvío' : 'Pausar reenvío';
  document.querySelectorAll('[data-cmd], #pausebtn').forEach(b => b.disabled = !S.d);

  const stName = {pending: 'en cola', sent: 'enviada', done: 'hecha', failed: 'falló', expired: 'caducada', lost: 'sin respuesta'};
  const stCls = {pending: 'off', sent: 'off', done: '', failed: 'bad', expired: 'bad', lost: 'bad'};
  $('cmds').innerHTML = S.commands.map(c => `<tr><td class="t">${esc(fmtTime(c.ts))}</td><td class="ev">${esc(c.name)}${c.origin === 'telegram' ? ' <span class="mut">(Telegram)</span>' : ''}
      <br><span class="mut">${esc(c.msg || '')}</span></td>
      <td><span class="pill ${stCls[c.status]}">${stName[c.status] || c.status}</span>${c.has_output ? ` <a href="#" data-out="${c.id}">ver</a>` : ''}</td></tr>`).join('');
  $('cmds').querySelectorAll('[data-out]').forEach(a => a.onclick = e => { e.preventDefault(); showOutput(+a.dataset.out); });

  // Formulario de ajustes del relay: se rellena solo si no se está tocando
  if (r?.settings && !$('now').contains(document.activeElement)) {
    const st = r.settings;
    $('s_duty').value = st.duty_limit_pct;
    $('s_calls').value = st.calls_share_pct ?? 50;
    $('s_nolimit').checked = !!st.duty_unlimited;
    $('s_rssi').value = st.rssi_skip_dbm ?? '';
    $('s_fcs').value = st.fcs_mode;
    $('s_reinit').value = Math.round(st.no_rx_reinit_s / 60);
    $('s_acks').checked = !!st.relay_acks;
    $('s_bcast').checked = st.help_broadcasts !== false;
    $('s_regen').checked = st.regen_bursts !== false;
    $('s_foreign').checked = st.isolate_foreign !== false;
    $('s_ab').checked = !!st.ab_test;
    $('s_lot').checked = !!st.lottery_test;
    $('s_retry').checked = !!st.retry_only;
    const hl = st.help_addrs || [];
    $('s_help').textContent = hl.length ? 'Solo para: ' + hl.map(a => (S.devices.find(x => x.addr === a)?.label) || a.toUpperCase()).join(', ')
      : 'A todos los aparatos. Para ayudar solo a algunos, márcalos con ★ en su ficha del mapa.';
    const pans = Object.keys(r.pans || {});
    (st.pan_ids || []).forEach(p => { if (!pans.includes(p)) pans.push(p); });
    $('s_pan').innerHTML = '<option value="">Todas</option>' + pans.map(p => `<option value="${esc(p)}">${esc(p.toUpperCase())}${r.pans[p] ? ' (' + nf(r.pans[p]) + ' tramas)' : ''}</option>`).join('');
    $('s_pan').value = st.pan_ids?.[0] || '';
  }
}

async function sendCmd(type, args) {
  const r = await api('command', {type, args});
  if (!r.ok) { alert(r.error || 'No se ha podido enviar'); return null; }
  fastUntil = Date.now() + 120000;
  await refresh(); schedule();
  return r.id;
}

document.querySelectorAll('[data-cmd]').forEach(b => b.onclick = async () => {
  const t = b.dataset.cmd;
  const ask = {restart_relay: '¿Reiniciar el relay? Deja de reenviar unos segundos.',
    reboot: '¿Reiniciar la Raspberry? Tardará un minuto en volver.',
    update: '¿Actualizar el software desde GitHub y reiniciar el relay?'}[t];
  if (ask && !confirm(ask)) return;
  const id = await sendCmd(t, t === 'logs' ? {lines: 150, ...(b.dataset.unit ? {unit: b.dataset.unit} : {})} : {});
  if (id && t === 'logs') waitOutput(id);
});
$('pausebtn').onclick = () => sendCmd('settings', {paused: !S.d?.relay?.settings?.paused});

async function waitOutput(id) {
  $('cmdout').classList.remove('hide');
  $('cmdout').textContent = 'Esperando a la Raspberry…';
  for (let i = 0; i < 30; i++) {
    await new Promise(res => setTimeout(res, 3000));
    const r = await api('cmd&id=' + id);
    if (r.ok && ['done', 'failed', 'expired', 'lost'].includes(r.cmd.status)) { showOutput(id, r.cmd); return; }
  }
}

async function showOutput(id, c) {
  if (!c) { const r = await api('cmd&id=' + id); c = r.cmd; }
  $('cmdout').classList.remove('hide');
  $('cmdout').textContent = (c.msg ? c.msg + '\n\n' : '') + (c.output || '(sin salida)');
}

$('s_save').onclick = async () => {
  const args = {
    duty_limit_pct: parseFloat($('s_duty').value),
    calls_share_pct: parseInt($('s_calls').value, 10),
    duty_unlimited: $('s_nolimit').checked,
    rssi_skip_dbm: $('s_rssi').value === '' ? null : parseFloat($('s_rssi').value),
    pan_ids: $('s_pan').value ? [$('s_pan').value] : [],
    fcs_mode: $('s_fcs').value,
    no_rx_reinit_s: Math.round(parseFloat($('s_reinit').value) * 60),
    relay_acks: $('s_acks').checked,
    help_broadcasts: $('s_bcast').checked,
    regen_bursts: $('s_regen').checked,
    isolate_foreign: $('s_foreign').checked,
    ab_test: $('s_ab').checked,
    lottery_test: $('s_lot').checked,
    retry_only: $('s_retry').checked,
  };
  const id = await sendCmd('settings', args);
  $('s_msg').textContent = id ? 'Enviado: se aplica en menos de 30 s.' : '';
  document.activeElement.blur();
};

// ================================================================== HISTORIAL
let range = '24h';
document.querySelectorAll('[data-r]').forEach(b => b.onclick = () => {
  range = b.dataset.r;
  document.querySelectorAll('[data-r]').forEach(x => x.classList.toggle('on', x === b));
  loadHist();
});

async function loadHist() {
  const r = await api('history&r=' + range);
  if (!r.ok) return;
  const rows = r.rows;
  const lab = t => range === '30d' ? new Date(t * 1000).toLocaleDateString('es-ES', {day: '2-digit', month: '2-digit'})
    : range === '7d' ? new Date(t * 1000).toLocaleString('es-ES', {weekday: 'short', hour: '2-digit'}) : fmtHour(t);
  barChart($('hchart'), rows, [
    {k: 'rx', c: 'var(--c-rx)', n: 'recibidos'}, {k: 'relayed', c: 'var(--c-rel)', n: 'reenviados'},
    {k: 'dup', c: 'var(--c-dup)', n: 'repetidos'}, {k: 'lost', c: 'var(--c-bad)', n: 'perdidos'},
  ], lab, $('htip'));
  $('hleg').innerHTML = '<span style="--c:var(--c-rx)">recibidos</span><span style="--c:var(--c-rel)">reenviados</span><span style="--c:var(--c-bad)">perdidos</span><span class="mut">toca una barra para ver el detalle</span>';
  healthChart($('hchart2'), rows, lab);
  $('hleg2').innerHTML = '<span style="--c:var(--c-on)">conectada</span><span style="--c:var(--gold)">emisión (% hora)</span><span style="--c:var(--c-bad)">recuperaciones / errores</span>';
}

function barChart(box, rows, series, lab, tip) {
  const w = 900, h = 280, l = 44, b = 22, t = 10;
  const max = niceMax(Math.max(1, ...rows.map(r => r.rx)));
  const bw = (w - l - 6) / rows.length;
  const y = v => t + (h - t - b) * (1 - v / max);
  let s = `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">`;
  for (let i = 0; i <= 4; i++) {
    const v = max * i / 4;
    s += `<line x1="${l}" x2="${w}" y1="${y(v)}" y2="${y(v)}" stroke="var(--line2)"/><text x="${l - 6}" y="${y(v) + 4}" text-anchor="end">${nf(v)}</text>`;
  }
  rows.forEach((r, i) => {
    const x = l + i * bw;
    const sub = (bw - 2) / 2;
    s += `<rect x="${x + 1}" y="${y(r.rx)}" width="${sub}" height="${y(0) - y(r.rx)}" fill="var(--c-rx)" opacity=".8"/>`;
    s += `<rect x="${x + 1 + sub}" y="${y(r.relayed)}" width="${sub}" height="${y(0) - y(r.relayed)}" fill="var(--c-rel)"/>`;
    if (r.lost) s += `<rect x="${x + 1}" y="${y(0) - 3}" width="${bw - 2}" height="3" fill="var(--c-bad)"/>`;
  });
  const every = Math.ceil(rows.length / 8);
  rows.forEach((r, i) => { if (i % every === 0) s += `<text x="${l + i * bw + 2}" y="${h - 5}">${esc(lab(r.t))}</text>`; });
  s += `<rect id="hover" x="0" y="${t}" width="${bw}" height="${h - t - b}" fill="#fff" opacity="0"/></svg>`;
  box.innerHTML = s;
  const svg = box.firstChild;
  const move = ev => {
    const rect = svg.getBoundingClientRect();
    const px = (ev.clientX - rect.left) / rect.width * w;
    const i = Math.floor((px - l) / bw);
    if (i < 0 || i >= rows.length) { tip.classList.add('hide'); return; }
    const r = rows[i];
    svg.querySelector('#hover').setAttribute('x', l + i * bw);
    svg.querySelector('#hover').setAttribute('opacity', '.06');
    tip.innerHTML = `<b>${esc(lab(r.t))}</b><br>` + series.map(sr => `<i style="--c:${sr.c}"></i>${sr.n}: ${nf(r[sr.k])}`).join('<br>')
      + (r.invalid ? `<br><span class="mut">ruido/dañadas: ${nf(r.invalid)}</span>` : '');
    tip.classList.remove('hide');
    const left = ev.clientX - rect.left;
    tip.style.left = (left > rect.width / 2 ? left - tip.offsetWidth - 12 : left + 12) + 'px';
  };
  svg.onpointermove = move; svg.onpointerdown = move;
  svg.onpointerleave = () => { tip.classList.add('hide'); svg.querySelector('#hover').setAttribute('opacity', '0'); };
}

function healthChart(box, rows, lab) {
  const w = 900, h = 150, l = 44, b = 22, t = 8;
  const bw = (w - l - 6) / rows.length;
  const dmax = Math.max(1, ...rows.map(r => r.duty || 0));
  let s = `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">`;
  rows.forEach((r, i) => {
    const x = l + i * bw, hh = (h - t - b) * r.online;
    s += `<rect x="${x + 1}" y="${h - b - hh}" width="${bw - 2}" height="${hh}" fill="var(--c-on)" opacity=".35"/>`;
    if (r.recoveries || r.errors) s += `<circle cx="${x + bw / 2}" cy="${t + 8}" r="4" fill="var(--c-bad)"><title>${r.recoveries} recuperaciones, ${r.errors} errores</title></circle>`;
  });
  const pts = rows.map((r, i) => r.duty == null ? null : [l + (i + .5) * bw, h - b - (h - t - b - 10) * r.duty / dmax]).filter(Boolean);
  if (pts.length > 1) s += `<polyline points="${pts.map(p => p.join(',')).join(' ')}" fill="none" stroke="var(--gold)" stroke-width="2"/>`;
  s += `<text x="${l - 6}" y="${t + 12}" text-anchor="end">${nf(dmax, 2)}%</text>`;
  const every = Math.ceil(rows.length / 8);
  rows.forEach((r, i) => { if (i % every === 0) s += `<text x="${l + i * bw + 2}" y="${h - 5}">${esc(lab(r.t))}</text>`; });
  box.innerHTML = s + '</svg>';
}

function niceMax(v) {
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
  return v;
}

function renderEvents() {
  if (!S) return;
  const col = {warn: 'warnc', ok: 'good', info: ''};
  $('events').innerHTML = S.events.map(e => `<tr><td class="t">${esc(fmtTime(e.ts))}</td><td class="ev ${col[e.level] || ''}">${esc(e.text)}</td></tr>`).join('')
    || '<tr><td class="mut">Sin sucesos.</td></tr>';
}

// ================================================================== AJUSTES
let cfgInit = false;
function renderCfg() {
  const tg = S.telegram;
  const box = $('tgbox');
  if (!box.contains(document.activeElement)) {
    if (!tg.token_set) {
      box.innerHTML = `<p>Recibe en el móvil un mensaje cuando algo falle, y pregunta el estado con <code>/estado</code>.</p>
        <ol class="tgsteps"><li>En Telegram abre <a href="https://t.me/BotFather" target="_blank" rel="noopener">@BotFather</a> y escribe <code>/newbot</code>.</li>
        <li>Ponle un nombre (por ejemplo «Relay Tado casa») y un usuario que acabe en <code>bot</code>.</li>
        <li>BotFather te da un <b>token</b> (números, dos puntos y letras). Pégalo aquí:</li></ol>
        <div class="actions"><input id="tgtok" placeholder="123456789:AA…" style="flex:1;min-width:220px" autocomplete="off"><button class="btn" id="tgsave">Guardar</button></div>
        <p id="tgmsg" class="err"></p>`;
      $('tgsave').onclick = () => tgAction({action: 'token', token: $('tgtok').value.trim()});
    } else if (!tg.linked) {
      box.innerHTML = `<p>Bot <b>@${esc(tg.bot)}</b> configurado. Ahora:</p>
        <ol class="tgsteps"><li>Abre <a href="https://t.me/${esc(tg.bot)}" target="_blank" rel="noopener">t.me/${esc(tg.bot)}</a> en el móvil y pulsa <b>Iniciar</b>.</li>
        <li>Vuelve aquí y pulsa:</li></ol>
        <div class="actions"><button class="btn" id="tglink">Ya está, vincular</button><button class="btn sec" id="tgrm">Quitar bot</button></div><p id="tgmsg" class="err"></p>`;
      $('tglink').onclick = () => tgAction({action: 'link'});
      $('tgrm').onclick = () => tgAction({action: 'remove'});
    } else {
      box.innerHTML = `<p class="good">Avisos activos en Telegram con <b>@${esc(tg.bot)}</b>${tg.chat ? ' (' + esc(tg.chat) + ')' : ''}.</p>
        <p class="mut">En el chat del bot: /estado, /dispositivos, /reiniciar, /pausar, /reanudar.</p>
        <label class="inline"><input type="checkbox" id="tgen" ${tg.enabled ? 'checked' : ''}> Enviar avisos</label>
        <div class="actions"><button class="btn sec" id="tgtest">Enviar prueba</button><button class="btn sec" id="tgrm">Desvincular</button></div><p id="tgmsg" class="mut"></p>`;
      $('tgen').onchange = () => tgAction({action: 'enabled', enabled: $('tgen').checked});
      $('tgtest').onclick = () => tgAction({action: 'test'}, 'Enviado: mira Telegram.');
      $('tgrm').onclick = () => { if (confirm('¿Dejar de enviar avisos a Telegram?')) tgAction({action: 'remove'}); };
    }
  }
  if (!cfgInit) {
    cfgInit = true;
    const a = S.alert_cfg;
    $('a_offline').value = a.offline_min; $('a_norx').value = a.no_rx_min; $('a_dev').value = a.device_missing_h; $('a_temp').value = a.temp_c;
    $('planop').value = S.plan_opacity;
  }
}

async function tgAction(body, okText) {
  const msg = $('tgmsg');
  if (msg) { msg.className = 'mut'; msg.textContent = 'Un momento…'; }
  const r = await api('telegram', body);
  if (!r.ok) { if ($('tgmsg')) { $('tgmsg').className = 'err'; $('tgmsg').textContent = r.error || 'No ha funcionado'; } return; }
  document.activeElement.blur();
  await refresh();
  if (okText && $('tgmsg')) $('tgmsg').textContent = okText;
  if (r.webhook === false && $('tgmsg')) $('tgmsg').textContent = 'Vinculado. Las órdenes por chat no funcionarán hasta que la web tenga HTTPS (' + (r.webhook_error || '') + ').';
}

$('a_save').onclick = async () => {
  const r = await api('alerts', {offline_min: +$('a_offline').value, no_rx_min: +$('a_norx').value,
    device_missing_h: +$('a_dev').value, temp_c: +$('a_temp').value});
  $('a_msg').textContent = r.ok ? 'Guardado.' : (r.error || 'Error');
};

$('planfile').onchange = async () => {
  const f = $('planfile').files[0];
  if (!f) return;
  const fd = new FormData();
  fd.append('plan', f);
  const r = await api('plan_upload', fd, true);
  if (!r.ok) { alert(r.error); return; }
  S.planV = Date.now();
  await refresh();
  alert('Plano guardado. En la pestaña Mapa pulsa «Mover» para colocar cada dispositivo en su sitio.');
};
$('plandel').onclick = async () => { await api('plan_delete', {}); await refresh(); };
$('planop').oninput = () => { const img = document.querySelector('#mapsvg image'); if (img) img.setAttribute('opacity', $('planop').value); };
$('planop').onchange = async () => { await api('positions', {positions: {}, plan_opacity: +$('planop').value}); S.plan_opacity = +$('planop').value; };

$('newtok').onclick = async () => {
  if (!confirm('La Raspberry dejará de enviar datos hasta que pongas la clave nueva en /etc/tadaa/agent.json. ¿Seguir?')) return;
  const r = await api('token', {});
  if (r.ok) $('tokout').textContent = r.token;
};
$('pchg').onclick = async () => {
  const r = await api('password', {old: $('pold').value, new: $('pnew').value});
  $('pmsg').textContent = r.ok ? 'Cambiada.' : r.error;
  $('pmsg').className = r.ok ? 'good' : 'err';
};

// ------------------------------------------------------------------ arranque
refresh().then(schedule);
document.addEventListener('visibilitychange', () => { if (!document.hidden) { refresh(); schedule(); } });
