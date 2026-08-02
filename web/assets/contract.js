/* The two contracts, injected by the server, and everything the UI derives from them.

   window.__STATES__    what she FEELS  (server/states.py, the same file the firmware ring
                        fragment is generated from) — caption, dot colour, animation flag,
                        aurora tint, 2D-fallback gradient
   window.__ACTIVITY__  what she's DOING (server/pipeline.py) — the tool families' shapes and
                        colours, and the pipeline steps the timeline is drawn from

   Everything below is DERIVED, so adding a state or a tool family propagates everywhere
   automatically and the dashboard matches the device exactly. No hand-maintained tables. */
export const STATES = window.__STATES__ || {};
const ACTIVITY = window.__ACTIVITY__ || {};

const hex = (a) =>
  "#" + a.map((v) => Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, "0")).join("");
const lite = (a, n = 70) => a.map((v) => Math.min(255, v + n));
const rgba = (a, al) => "rgba(" + a[0] + "," + a[1] + "," + a[2] + "," + al + ")";

/** caption + subtitle, per state */
export const CAP = {};
/** the caption pill's dot colour */
export const DOTC = {};
/** does the caption animate (the trailing "…")? */
export const ANIM = {};
/** the two background aurora stops */
export const AURA = {};
/** the 2D fallback's bar gradient */
export const GRAD2 = {};

for (const [name, s] of Object.entries(STATES)) {
  CAP[name] = [s.caption, s.subtitle || ""];
  DOTC[name] = hex(s.rgb);
  ANIM[name] = !!s.animated;
  AURA[name] = [rgba(s.rgb, 0.42), rgba(lite(s.rgb), 0.34)];
  GRAD2[name] = [s.rgb, lite(s.rgb, 90)];
}

/** Tool families: `{label, verb, shape, rgb}` from the server, plus a ready-to-use `hex`
    and `glow`. `shape` names a three.js primitive — see satellites.js for the lathe. */
export const FAMILIES = {};
/** Pipeline steps: `{label, rgb, hex}`, for the timeline segments. */
export const STEP = {};

for (const [name, f] of Object.entries(ACTIVITY.families || {})) {
  FAMILIES[name] = { ...f, hex: hex(f.rgb), glow: rgba(f.rgb, 0.55) };
}
for (const [name, s] of Object.entries(ACTIVITY.steps || {})) {
  STEP[name] = { ...s, hex: hex(s.rgb) };
}
