/* How alive the orb is: the audio-reactive energy, the mood override, and the per-state
   motion recipe. Shared by both renderers (WebGL and the 2D fallback), which is why it's its
   own module and holds no drawing code.

   The level is a smoothed envelope, not the raw mic value: fast attack, slow release, so the
   orb tracks each beat instead of flickering. Each state also has an ambient floor, so it
   still breathes when nothing is coming in. */
import { ui } from "./ui.js";

const ATTACK = 0.5,
  RELEASE = 0.14;
const EVENT_HOLD = 250; // ms a `level` event keeps priority over the ambient floor

let curLevel = 0,
  lvlTarget = 0,
  lvlEventAt = 0;
export let moodRGB = null; // the mood-light colour, or null = follow the state palette
export const cursor = { x: 0, y: 0 }; // -1..1, for the parallax lean

/** A mic/level event from the server. */
export function setLevel(v) {
  lvlTarget = v;
  lvlEventAt = performance.now();
}

/** A one-off kick (a tone played, a reply landing). */
export function orbPulse(strength) {
  lvlTarget = Math.max(lvlTarget, strength || 0.9);
  lvlEventAt = performance.now();
}

export function computeLevel(now) {
  const s = ui.state;
  const ambient =
    s === "listening"
      ? 0.11
      : s === "thinking"
        ? 0.1 + 0.06 * Math.sin(now / 300)
        : s === "tool"
          ? 0.11 + 0.06 * Math.sin(now / 240)
          : s === "speaking"
            ? 0.08
            : s === "music"
              ? 0.09
              : s === "connecting"
                ? 0.09 + 0.05 * Math.sin(now / 260)
                : s === "error"
                  ? 0.13
                  : 0.05 + 0.02 * Math.sin(now / 900);
  const target =
    now - lvlEventAt < EVENT_HOLD
      ? Math.min(0.98, Math.max(lvlTarget, ambient))
      : ambient;
  curLevel += (target - curLevel) * (target > curLevel ? ATTACK : RELEASE);
  return curLevel;
}

/** The mood light, mirrored: the orb, the CSS accent colours and the ring all follow it. */
export function applyMood(rgb) {
  moodRGB = Array.isArray(rgb) && rgb.length === 3 ? rgb : null;
  const root = document.documentElement.style;
  if (moodRGB) {
    const [r, g, b] = moodRGB,
      lift = (c) => Math.min(255, c + 70);
    root.setProperty("--c1", "rgb(" + r + "," + g + "," + b + ")");
    root.setProperty(
      "--c2",
      "rgb(" + lift(r) + "," + lift(g) + "," + lift(b) + ")",
    );
    root.setProperty("--glow", "rgba(" + r + "," + g + "," + b + ",.6)");
  } else {
    root.removeProperty("--c1");
    root.removeProperty("--c2");
    root.removeProperty("--glow");
  }
}

/* Per-state motion recipe (body language).
   amp/freq/speed/bloom = core energy · rot = spin · pS/pG/pR/pP = particle
   swirl/gather/spread/pulse · sx/sy/sz = core squash-stretch. */
// prettier-ignore
export const VIS = {
  idle:      {amp:.11,freq:1.00,speed:.18,bright:.92,bloom:.55,rot:.0012, pS:.08,pG:0,  pR:1.00,pP:0,   sx:1,   sy:1,   sz:1  },
  listening: {amp:.18,freq:1.40,speed:.52,bright:1.02,bloom:.66,rot:.0018, pS:.35,pG:.10,pR:.95,pP:.05,  sx:.98, sy:1.05,sz:.98},
  thinking:  {amp:.20,freq:2.10,speed:1.10,bright:1.00,bloom:.64,rot:.006,  pS:.9, pG:.5, pR:.9, pP:0,   sx:1.03,sy:.97,sz:1.03},
  tool:      {amp:.22,freq:2.30,speed:1.35,bright:1.02,bloom:.68,rot:.008,  pS:1.0,pG:.6, pR:.88,pP:.05, sx:1.04,sy:.96,sz:1.04},
  speaking:  {amp:.24,freq:1.65,speed:.72,bright:1.08,bloom:.76,rot:.0022, pS:.30,pG:0,  pR:1.05,pP:.45, sx:1,   sy:1,   sz:1  },
  music:     {amp:.26,freq:1.55,speed:.80,bright:1.06,bloom:.74,rot:.003,  pS:.40,pG:0,  pR:1.10,pP:.55, sx:1,   sy:1,   sz:1  },
  connecting:{amp:.15,freq:1.30,speed:.60,bright:1.00,bloom:.60,rot:.004,  pS:.55,pG:.35,pR:.85,pP:0,   sx:1,   sy:1,   sz:1  },
  ready:     {amp:.15,freq:1.20,speed:.35,bright:1.00,bloom:.58,rot:.0014, pS:.12,pG:0,  pR:1.00,pP:0,   sx:1,   sy:1,   sz:1  },
  success:   {amp:.22,freq:1.20,speed:.50,bright:1.12,bloom:.80,rot:.002,  pS:.40,pG:0,  pR:1.22,pP:.30, sx:1.04,sy:1.06,sz:1.04},
  error:     {amp:.16,freq:1.70,speed:1.60,bright:.94,bloom:.50,rot:.001,  pS:.20,pG:0,  pR:1.10,pP:.10, sx:1.02,sy:.96,sz:1.02},
  disconnecting:{amp:.06,freq:1.00,speed:.20,bright:.45,bloom:.30,rot:.0006,pS:.05,pG:0, pR:.60,pP:0,   sx:.9,  sy:.9,  sz:.9 },
  off:       {amp:.02,freq:1.00,speed:.05,bright:.12,bloom:.12,rot:.0003, pS:.02,pG:0,  pR:.40,pP:0,   sx:.85, sy:.85, sz:.85},
};

/* Hand-tuned orb palette (warmer than the ring's raw RGB, which the pill uses). */
// prettier-ignore
export const COL = {
  idle:['#4aa3ff','#7fd6ff'], listening:['#22c55e','#a7f3d0'], thinking:['#f5a524','#ffe08a'],
  tool:['#f97316','#fdba74'],
  speaking:['#a78bfa','#f0abfc'], music:['#a78bfa','#c4b5fd'], connecting:['#22d3ee','#a5f3fc'],
  ready:['#22c55e','#a7f3d0'], success:['#34d399','#bbf7d0'], error:['#e23b3b','#ff7a7a'],
  disconnecting:['#64748b','#94a3b8'], off:['#1a1f2a','#2a3140'],
};

document.addEventListener(
  "mousemove",
  (e) => {
    cursor.x = (e.clientX / innerWidth) * 2 - 1;
    cursor.y = (e.clientY / innerHeight) * 2 - 1;
  },
  { passive: true },
);
