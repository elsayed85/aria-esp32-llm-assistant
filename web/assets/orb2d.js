/* The fallback orb: a reactive canvas ring, for when WebGL or the CDN isn't available.

   Same inputs as the 3D one (level, mood, state), so it reads as the same device — the bars
   follow the mood colour when one is set, the contract's per-state gradient otherwise, and a
   rainbow only if a state somehow has no entry at all. */
import { GRAD2 } from './contract.js';
import { computeLevel, moodRGB } from './motion.js';
import { ui } from './ui.js';
import { $ } from './util.js';

const BARS = 72;
const barVals = new Float32Array(BARS);
let cv = null, g2 = null, size = [0, 0], running = false;

export function resize() {
  if (!cv) return;
  const dpr = Math.min(2, devicePixelRatio || 1);
  size = [innerWidth, innerHeight];
  cv.width = innerWidth * dpr;
  cv.height = innerHeight * dpr;
  g2.setTransform(dpr, 0, 0, dpr, 0, 0);
}

/** Show the canvas and start drawing (the 3D renderer never started, or failed). */
export function start() {
  cv = $('viz');
  g2 = cv.getContext('2d');
  $('scene').hidden = true;
  cv.hidden = false;
  running = true;
  resize();
  window.addEventListener('resize', resize);
  requestAnimationFrame(draw);
}

function draw(now) {
  if (!running) return;
  const lv = computeLevel(now);
  g2.clearRect(0, 0, size[0], size[1]);
  const cx = size[0] / 2, cy = size[1] / 2, unit = Math.min(size[0], size[1]);
  const R0 = unit * 0.14, maxBar = unit * 0.075, minBar = unit * 0.006;
  const grad = GRAD2[ui.state], flow = now / 1000 * (0.35 + lv * 2.4);

  // soft core
  const cg = g2.createRadialGradient(cx, cy, 0, cx, cy, R0 * 1.5);
  const cc = moodRGB ? ('rgba(' + moodRGB[0] + ',' + moodRGB[1] + ',' + moodRGB[2] + ',')
           : grad ? ('rgba(' + grad[0][0] + ',' + grad[0][1] + ',' + grad[0][2] + ',')
           : 'rgba(120,170,255,';
  cg.addColorStop(0, cc + (0.5 + lv * 0.4) + ')');
  cg.addColorStop(1, cc + '0)');
  g2.fillStyle = cg;
  g2.beginPath(); g2.arc(cx, cy, R0 * 1.5, 0, Math.PI * 2); g2.fill();

  for (let i = 0; i < BARS; i++) {
    const wob = 0.32 + 0.68 * Math.abs(Math.sin(i * 0.55 + now / 210 + Math.cos(i * 0.13)));
    barVals[i] += (lv * wob - barVals[i]) * 0.30;
    const len = minBar + barVals[i] * maxBar;
    const a = (i / BARS) * Math.PI * 2 - Math.PI / 2, ca = Math.cos(a), sa = Math.sin(a);
    let col, glow;
    if (moodRGB) {
      const br = 0.42 + 0.58 * Math.min(1, barVals[i] * 1.3);
      col = 'rgb(' + (moodRGB[0]*br|0) + ',' + (moodRGB[1]*br|0) + ',' + (moodRGB[2]*br|0) + ')';
      glow = col;
    } else if (grad) {
      let tt = (i / BARS + flow) % 1;
      tt = tt < 0.5 ? tt * 2 : (1 - tt) * 2;
      const br = 0.42 + 0.58 * Math.min(1, barVals[i] * 1.3);
      const R = (grad[0][0] + (grad[1][0]-grad[0][0]) * tt) * br | 0,
            G = (grad[0][1] + (grad[1][1]-grad[0][1]) * tt) * br | 0,
            B = (grad[0][2] + (grad[1][2]-grad[0][2]) * tt) * br | 0;
      col = 'rgb(' + R + ',' + G + ',' + B + ')';
      glow = col;
    } else {
      const hue = (i / BARS * 360 + now / 40) % 360;
      col = 'hsl(' + hue + ',92%,' + (52 + lv * 18) + '%)';
      glow = 'hsl(' + hue + ',92%,60%)';
    }
    g2.strokeStyle = col;
    g2.lineWidth = Math.max(1.8, unit * 0.006);
    g2.lineCap = 'round';
    g2.shadowBlur = 8 + lv * 20;
    g2.shadowColor = glow;
    g2.beginPath();
    g2.moveTo(cx + ca * R0, cy + sa * R0);
    g2.lineTo(cx + ca * (R0 + len), cy + sa * (R0 + len));
    g2.stroke();
  }
  g2.shadowBlur = 0;
  requestAnimationFrame(draw);
}
