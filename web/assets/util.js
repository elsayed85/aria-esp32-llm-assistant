/* The two things every module needs. No imports, so anything may depend on it. */
export const $ = id => document.getElementById(id);

/** Escape text before it goes into innerHTML (device names, song titles, replies). */
export const esc = s => (s || '').replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
