/* The device tiles: signal, memory, uptime, the on-board clock, and the I2C scan.

   The server pushes a snapshot every few seconds; between pushes the clock and uptime tick
   locally, so the panel looks live without polling a weak-WiFi board. */
import { post } from './net.js';
import { orbPulse } from './motion.js';
import { setCallUI } from './interact.js';
import { ui } from './ui.js';
import { $ } from './util.js';

const MEM_POINTS = 16;                 // sparkline history length
const memHistory = [];
let uptimeBase = 0, uptimeAt = 0, clockBase = null, clockAt = 0;

/* ---------- signal ---------- */
export function updateSignal(rssi) {
  if (rssi == null) {
    $('t_rssi').innerHTML = '<small>offline</small>';
    [...$('t_bars').children].forEach(b => b.classList.remove('on'));
    return;
  }
  $('t_rssi').innerHTML = rssi + ' <small>dBm</small>';
  const q = Math.max(0, Math.min(100, Math.round(2 * (rssi + 100))));
  const on = q >= 75 ? 4 : q >= 50 ? 3 : q >= 28 ? 2 : q >= 8 ? 1 : 0;
  const color = rssi >= -60 ? 'var(--good)' : rssi >= -75 ? 'var(--warning)' : 'var(--critical)';
  [...$('t_bars').children].forEach((b, i) => {
    b.classList.toggle('on', i < on);
    if (i < on) b.style.setProperty('--sig', color); else b.style.removeProperty('--sig');
  });
}

/* ---------- uptime + sparkline ---------- */
export function fmtUptime(ms) {
  let s = Math.floor(ms / 1000);
  const d = (s / 86400) | 0; s %= 86400;
  const h = (s / 3600) | 0; s %= 3600;
  const m = (s / 60) | 0;
  return d ? d + 'd ' + h + 'h' : h ? h + 'h ' + m + 'm' : m ? m + 'm ' + (s % 60) + 's' : s + 's';
}

function sparkline(id, arr) {
  const svg = $(id);
  if (arr.length < 2) { svg.innerHTML = ''; return; }
  const w = 120, h = 24, pad = 3, min = Math.min(...arr), max = Math.max(...arr), rng = (max - min) || 1;
  const pts = arr.map((v, i) => (pad + i / (arr.length - 1) * (w - 2 * pad)).toFixed(1) + ','
                              + (h - pad - (v - min) / rng * (h - 2 * pad)).toFixed(1));
  const l = pts[pts.length - 1].split(',');
  svg.innerHTML = '<polyline fill="none" stroke="#3987e5" stroke-width="2" stroke-linecap="round" '
                + 'stroke-linejoin="round" points="' + pts.join(' ') + '"/>'
                + '<circle cx="' + l[0] + '" cy="' + l[1] + '" r="2.5" fill="#6aa8ff"/>';
}

function setUptime(ms) {
  uptimeBase = ms;
  uptimeAt = performance.now();
  $('t_up').textContent = fmtUptime(ms);
}

/* ---------- the pushed snapshots ---------- */
export function applyStatus(s) {
  // Self-heal: if the server says no call is active but our UI still shows one (a missed
  // call=false event, or a device-side hang-up during a WS hiccup), clear it. This never
  // turns a call ON — the poller only runs when there isn't one.
  if (s && s.call === false && ui.inCall) { ui.inCall = false; setCallUI(false); }
  if (s && s.connected !== false && s.ip) {
    $('ipval').textContent = s.ip;
    updateSignal(s.rssi);
    const mb = s.freemem / 1048576;
    $('t_mem').innerHTML = mb.toFixed(2) + ' <small>MB</small>';
    memHistory.push(mb);
    if (memHistory.length > MEM_POINTS) memHistory.shift();
    sparkline('sp_mem', memHistory);
    if (s.uptime_ms != null) setUptime(s.uptime_ms);
    applyDiagnostics(s);
  } else {
    updateSignal(null);
    $('ipval').textContent = 'unreachable';
    uptimeAt = 0;
  }
}

/* The fields the firmware grew alongside per-pixel/expander control. Each answers a question
   the panel previously couldn't: why the board restarted (a watchdog reboot used to be
   indistinguishable from someone unplugging it), how warm the chip is running, and whether an
   alarm is armed on the device itself — the one that still rings if this page is closed and the
   Mac is asleep. All optional, so an older firmware just leaves them dashed. */
function applyDiagnostics(s) {
  if (s.reset) $('t_reset').textContent = 'since ' + s.reset + ' reset';
  if (s.temp_c != null) {
    $('t_temp').innerHTML = Math.round(s.temp_c) + ' <small>°C</small>';
    $('t_temp').style.color = s.temp_c >= 80 ? 'var(--critical)'
      : s.temp_c >= 65 ? 'var(--warning)' : '';
  }
  $('t_alarm').textContent = s.alarm || 'none';
  $('t_alarm').style.color = s.alarm ? 'var(--good)' : 'var(--ink-2)';
  // `alarm_fired` means it rang while nothing was listening — worth leaving on screen.
  $('t_alarmf').textContent = s.alarm_fired ? 'rang while offline' : 'on-board RTC alarm';
}

export function applyRtc(s) {
  if (!s || !s.time) return;
  const m = /(\d{1,2}):(\d{2})(?::(\d{2}))?/.exec(s.time);
  if (m) {
    clockBase = (+m[1]) * 3600 + (+m[2]) * 60 + (+(m[3] || 0));
    clockAt = performance.now();
    tickClock();
  } else {
    clockBase = null;
    $('t_rtc').textContent = s.time;
  }
  $('t_rtcd').textContent = s.date || 'on-board RTC';
}

function tickClock() {
  if (clockBase == null) return;
  const p = n => (n < 10 ? '0' : '') + n;
  const t = Math.floor(clockBase + (performance.now() - clockAt) / 1000) % 86400;
  $('t_rtc').textContent = p(t / 3600 | 0) + ':' + p(t / 60 % 60 | 0) + ':' + p(t % 60 | 0);
}

// tick locally between pushes, so the clock and uptime never look frozen
setInterval(() => {
  if (uptimeAt) $('t_up').textContent = fmtUptime(uptimeBase + (performance.now() - uptimeAt));
  tickClock();
}, 1000);

/* ---------- one-off reads ---------- */
export async function scan() {
  const s = await fetch('/api/board/scan').then(r => r.json());
  $('t_scan').textContent = (s && s.busy) ? '⏸ paused — playing music'
    : (Array.isArray(s) ? s.join('  ') : (s.raw || JSON.stringify(s)));
}

export async function refreshStatus() {
  try { applyStatus(await fetch('/api/board/status').then(r => r.json())); }
  catch (e) { updateSignal(null); }
}

export async function refreshRtc() {
  try { applyRtc(await fetch('/api/board/rtc').then(r => r.json())); } catch (e) {}
}

export async function refreshAll() {
  await refreshStatus();
  await scan();
  await refreshRtc();
}

/* ---------- board command echoes (TONE/VOL/GAIN/LED) ---------- */
export function handleBoard(op, data) {
  if (op === 'TONE') orbPulse(0.9);
  else if (op === 'VOL') { const v = parseInt(data, 10); if (!isNaN(v)) { $('vol').value = v; sliderFill($('vol')); } }
  else if (op === 'GAIN') { const g = parseInt(data, 10); if (!isNaN(g)) { $('gain').value = g; sliderFill($('gain')); } }
  /* LED echoes are cosmetic; mood events already drive the orb colour */
}

/** Paint a slider's filled track and its number label. */
export function sliderFill(el) {
  el.style.setProperty('--p', (el.value - el.min) / (el.max - el.min) * 100 + '%');
  $(el.id === 'vol' ? 'voln' : 'gainn').textContent = el.value;
}

/** The volume/gain sliders write straight to the board. */
export function setVolume(v) { post('/api/vol', {v: +v}); }
export function setGain(g) { post('/api/gain', {g: +g}); }
