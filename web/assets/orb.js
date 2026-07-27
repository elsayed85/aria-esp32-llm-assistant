/* Which orb renderer is running: the real one, or the canvas fallback.

   3D is attempted first and the fallback starts only if it throws (no WebGL, or the Three.js
   CDN is unreachable) — so a dashboard on a locked-down machine still shows a live, reactive
   device instead of a blank screen. */
import { STATES } from './contract.js';
import { COL, VIS } from './motion.js';
import * as orb2d from './orb2d.js';
import { init3D } from './orb3d.js';

let mode = null;

export function initViz() {
  // Fail loud if the hand-tuned orb maps ever miss a contract state (they must cover all).
  for (const name of Object.keys(STATES)) {
    if (!VIS[name] || !COL[name]) console.warn('orb: no VIS/COL for state', name);
  }
  init3D().then(() => { mode = '3d'; }).catch(err => {
    console.warn('[aria] 3D unavailable, using 2D fallback:', err && err.message);
    mode = '2d';
    orb2d.start();
  });
}

/** Re-measure after a layout change (the 3D renderer listens for resize itself). */
export function sizeAll() {
  if (mode === '2d') orb2d.resize();
}
