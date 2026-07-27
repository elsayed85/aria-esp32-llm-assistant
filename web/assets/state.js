/* The caption pill and the background aurora: what the device is doing, in one word.

   Every state the server can be in is surfaced — only true rest (idle) shows the calm
   "Ready" — and the colours come from the contract, so the pill dot always matches the
   device's ring. */
import { ANIM, AURA, CAP, DOTC } from './contract.js';
import { hideTyping, showTyping } from './chat.js';
import { ui } from './ui.js';
import { $, esc } from './util.js';

const THINKS = ['thinking', 'tool'];     // states where the transcript shows a "…" bubble

export function setState(s) {
  if (s === ui.state) return;      // the server heartbeats the same state — nothing to redraw
  ui.state = s;
  const capEl = $('cap');
  capEl.dataset.state = s;
  const [cap] = CAP[s] || [s];
  const anim = ANIM[s] || false;
  capEl.style.setProperty('--dot', DOTC[s] || '#8ab4ff');
  capEl.classList.toggle('show', true);
  capEl.innerHTML = '<i class="dot"></i><b>' + esc(cap) + (anim ? '<span class="dots"></span>' : '') + '</b>';
  if (s === 'success' && window.__orbBounce) window.__orbBounce();   // a happy little bounce
  ui.busy = (s !== 'idle');
  const [a, b] = AURA[s] || AURA.idle;
  $('aurora').style.setProperty('--auraA', a);
  $('aurora').style.setProperty('--auraB', b);
  if (THINKS.includes(s)) showTyping(); else hideTyping();
}
