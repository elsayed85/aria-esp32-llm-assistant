/* The two fetch helpers every call goes through. */
import { toast } from './toast.js';

/** POST JSON. On failure, toast the SERVER's explanation rather than a bare status:
    the board routes answer 502/503 with an {error} body ("device is playing — controls
    paused"), which is the difference between a useful message and "HTTP 503". */
export async function post(url, body) {
  try {
    const r = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {}),
    });
    const j = await r.json().catch(() => null);
    if (!r.ok) throw new Error((j && (j.error || j.detail)) || ('HTTP ' + r.status));
    return j;
  } catch (e) { toast(e.message); }
}

export async function getj(url) {
  const r = await fetch(url);
  return await r.json();
}
