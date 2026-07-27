/* The state contract — the single source of truth, injected by the server as
   window.__STATES__ (from server/states.py, the same file the firmware ring fragment is
   generated from). The caption, dot colour, animation flag, aurora tint and 2D-fallback
   gradient are all DERIVED from it, so adding or changing a state propagates everywhere
   automatically and the dashboard matches the device ring exactly. No hand-maintained
   per-state tables. */
export const STATES = window.__STATES__ || {};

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
