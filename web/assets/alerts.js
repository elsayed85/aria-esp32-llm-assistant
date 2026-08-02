/* Timers, alarms and reminders — the pending set, counting down.

   The server has owned all of this for a while (server/alerts.py persists them, and
   /api/alerts lists, cancels, dismisses and snoozes them) and pushes the whole set on every
   change. Nothing rendered it: a timer set by voice was announced once as a toast and then
   lived entirely off-screen, which left the ⏰ Device alarm tile — a tile about the *backup*
   copy in the RTC, armed only for alerts more than a couple of minutes out — as the closest
   thing to a timer display. Reading "none" there while a timer ran perfectly well is what this
   panel is here to stop.

   Countdowns tick locally from the moment the push arrived, the same way the clock and uptime
   tiles do, so the panel stays live without asking the server every second. */
import { post } from './net.js';
import { fmtUptime } from './telemetry.js';
import { toast } from './toast.js';
import { $, esc } from './util.js';

let items = [];          // the last pushed set
let anchor = 0;          // performance.now() when it arrived — countdowns run from here
let ringing = new Set(); // ids already toasted, so a re-push doesn't re-announce them

/** The pushed set: render it, and announce anything newly ringing. */
export function applyAlerts(list) {
  items = list || [];
  anchor = performance.now();
  for (const a of items) {
    if (a.ringing && !ringing.has(a.id)) toast('⏰ ' + (a.label || 'Timer'), true);
  }
  ringing = new Set(items.filter(a => a.ringing).map(a => a.id));
  render();
}

function left(a) {
  return Math.max(0, a.remaining - (performance.now() - anchor) / 1000);
}

function render() {
  const el = $('alerts');
  if (!el) return;
  if (!items.length) {
    el.innerHTML = '<div class="alempty">Nothing set — ask Aria for a timer.</div>';
    return;
  }
  el.innerHTML = items.map(a => a.ringing
    ? '<div class="alrow ring"><span class="ali">🔔</span>'
      + '<span class="alt">' + esc(a.label || 'Timer') + '</span>'
      + '<span class="alc">ringing</span>'
      + '<button class="alb" data-snooze="' + a.id + '" title="Snooze 5 minutes">+5m</button>'
      // Stop is the same route as cancel: it silences THIS one (server/api/alerts.py) rather
      // than every alert, which is the same scoped-stop rule the device buttons follow.
      + '<button class="alb stop" data-cancel="' + a.id + '" title="Stop">■</button></div>'
    : '<div class="alrow"><span class="ali">⏱</span>'
      + '<span class="alt">' + esc(a.label || 'Timer') + '</span>'
      + '<span class="alc" data-id="' + a.id + '">' + fmtUptime(left(a) * 1000) + '</span>'
      + '<button class="alb" data-cancel="' + a.id + '" title="Cancel">✕</button></div>'
  ).join('');
}

/* One delegated handler, so re-rendering the rows every second can't leak listeners. */
function bind() {
  const el = $('alerts');
  if (!el) return;
  el.onclick = (e) => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.cancel) post('/api/alerts/' + b.dataset.cancel + '/cancel');
    else if (b.dataset.snooze) post('/api/alerts/snooze', {minutes: 5});
  };
}

/* Tick the numbers in place rather than re-rendering: a full redraw every second would fight
   the click you are in the middle of making. A row that hits zero is left showing 0s until the
   server says it is ringing — it owns that transition, not us. */
function tick() {
  if (!items.length) return;
  for (const a of items) {
    if (a.ringing) continue;
    const cell = document.querySelector('#alerts .alc[data-id="' + a.id + '"]');
    if (cell) cell.textContent = fmtUptime(left(a) * 1000);
  }
}

export function bindAlerts() {
  bind();
  render();
  setInterval(tick, 1000);
}
