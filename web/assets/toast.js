/* Transient messages, bottom-right. `ok` toasts are green and short-lived; the rest are
   errors and linger, because they're usually the only explanation you get. */
import { $ } from './util.js';

const OK_MS = 1600, ERR_MS = 4200, FADE_MS = 400;

export function toast(msg, ok) {
  const d = document.createElement('div');
  d.className = 'toast';
  d.textContent = msg;
  if (ok) { d.style.borderColor = 'var(--good)'; d.style.color = '#c9ffcf'; d.style.background = 'rgba(8,20,8,.92)'; }
  $('toasts').appendChild(d);
  setTimeout(() => {
    d.style.transition = 'opacity .4s,transform .4s';
    d.style.opacity = '0';
    d.style.transform = 'translateY(8px)';
    setTimeout(() => d.remove(), FADE_MS);
  }, ok ? OK_MS : ERR_MS);
}
