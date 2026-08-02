/* What Aria is *doing*: the live tool calls, the pipeline steps, and the turn they belong to.

   The mirror of state.js. That module owns the mood (one state at a time, from
   server/states.py); this one owns the provenance — which tools are in flight, what each of
   them is for, and where the seconds of a turn actually went.

   Holds the model only. Three things read it and none of them write:

     satellites.js   the orbiting shapes, which need the live list every animation frame
     the caption     the plain-language line under the orb ("Checking the weather in Cairo")
     the timeline    the strip of finished turns

   The live list is a mutable exported array for the same reason ui.js is a mutable object:
   ES module bindings are read-only for importers, and the renderer has to read the current
   truth 60 times a second while the WebSocket writes it. */
import { FAMILIES, STEP } from './contract.js';
import { $, esc } from './util.js';

/** How long a finished call stays in the live list. Long enough for the satellite to play
    its exit and for the eye to register the outcome, short enough not to pile up. */
const DONE_HOLD = 1800;
/** Shortest time a call is allowed to be on screen before it may finish.

    Most of the tool set is *fast* — `remember` is a SQLite write, `set_timer` arms a
    callback, the device tools are one TCP round trip. Ten milliseconds is a real duration and
    a truthful one, but it is two frames: the satellite spawned and was absorbed before the
    eye could register that anything had happened, which reads as "the dashboard is broken"
    rather than "that was quick".

    So the *visual* is held to a perceptible minimum while the *reported* duration stays
    exactly what the server measured — the timeline still says `remember 11ms`. Nothing is
    inflated; the picture is just given long enough to be seen. */
const MIN_VISIBLE = 850;
/** Finished turns kept for the timeline. Two screens' worth; the rest is scrollback nobody
    reads on a device dashboard. */
const KEEP_TURNS = 12;
/** Below this a stage isn't worth a segment — it would render as a sliver you can't read. */
const MIN_SEGMENT_MS = 1;

/** The live model. Read every frame by the orb; never mutated from outside this module. */
export const activity = {
  /** calls currently on screen, oldest first: {id, name, family, phase, label, ok, ms} */
  tools: [],
  /** the turn in flight, or null */
  turn: null,
  /** finished turns, newest last */
  turns: [],
};

/* ---------- turns ---------- */

export function applyTurn(m) {
  if (m.phase === 'start') {
    activity.turn = { id: m.id, trigger: m.trigger || 'orb', steps: [], tools: [], at: Date.now() };
    return;
  }
  if (!activity.turn || activity.turn.id !== m.id) return;
  // Resolve anything still open. `web_search` is the reason this exists rather than being
  // defensive housekeeping: it is announced from the model's stream but executes on
  // Anthropic's side, so it never reaches the dispatcher and no `done` is ever emitted for
  // it. Without this its satellite would orbit for the rest of the session.
  for (const call of activity.tools) {
    if (call.phase !== 'done') finish(call);
  }
  activity.turns.push(activity.turn);
  if (activity.turns.length > KEEP_TURNS) activity.turns.shift();
  activity.turn = null;
  renderTimeline();
}

/* ---------- steps ---------- */

export function applyStep(m) {
  // Only closed steps carry a duration, and a duration is the only thing the timeline can
  // draw — an open step has no width yet. The `start` half still arrives and is deliberately
  // ignored here; it exists so a future live-progress bar has something to hang on.
  if (m.at !== 'end' || !activity.turn || activity.turn.id !== m.turn) return;
  const { t, turn, name, at, ms, ...meta } = m;
  activity.turn.steps.push({ name, ms: ms || 0, meta });
}

/* ---------- tools ---------- */

export function applyTool(m) {
  const found = activity.tools.find((c) => c.id === m.id);
  const call = found || { id: m.id, name: m.name, family: m.family, label: '', born: Date.now() };
  if (!found) activity.tools.push(call);
  if (m.label) call.label = m.label;

  if (m.phase !== 'done') {
    call.phase = m.phase;
    renderCaption();
    return;
  }

  // The turn's record is written now, with the true duration — it is the *picture* that gets
  // held back, never the measurement (see MIN_VISIBLE).
  call.ok = m.ok !== false;
  call.ms = m.ms;
  call.detail = m.detail || '';
  if (activity.turn) activity.turn.tools.push({ ...call });

  const owed = MIN_VISIBLE - (Date.now() - call.born);
  if (owed <= 0) {
    finish(call);
  } else {
    setTimeout(() => finish(call), owed);
  }
}

/** Let a call resolve on screen: the satellite starts its exit, the caption goes quiet. */
function finish(call) {
  call.phase = 'done';
  call.doneAt = Date.now();
  renderCaption();
}

/** Drop calls whose exit has played out. Driven by a timer rather than the render loop so
    the caption still clears itself when the 2D fallback is running (it has no rAF loop of
    its own) and when the tab is in the background. */
function sweep() {
  const cutoff = Date.now() - DONE_HOLD;
  const before = activity.tools.length;
  activity.tools = activity.tools.filter((c) => !(c.phase === 'done' && c.doneAt < cutoff));
  if (activity.tools.length !== before) renderCaption();
}
setInterval(sweep, 300);

/* ---------- the caption under the orb ---------- */

/** The call worth talking about: the newest one still working, else the newest full stop.
    "Newest" rather than "first" because when the model asks for three tools in one round
    they all appear at once and run in order — the one that just started is the true answer
    to "what is it doing?". */
function speaking() {
  const live = activity.tools.filter((c) => c.phase !== 'done');
  const pool = live.length ? live : activity.tools;
  return pool[pool.length - 1] || null;
}

export function renderCaption() {
  const el = $('doing');
  if (!el) return;
  const call = speaking();
  if (!call) {
    el.classList.remove('show');
    return;
  }
  const family = FAMILIES[call.family] || FAMILIES.other || {};
  // The tool's own phrase when it has one; the family's sentence when it doesn't. Neither is
  // built by gluing the two together — see the note in server/pipeline.py.
  const text = call.label || family.verb || 'Working on it';
  el.style.setProperty('--tone', family.hex || 'var(--c2)');
  el.dataset.phase = call.phase;
  el.innerHTML =
    '<i class="glyph"></i><span>' +
    esc(text) +
    (call.phase === 'done' ? '' : '<span class="dots"></span>') +
    '</span>';
  el.classList.add('show');
}

/* ---------- the turn timeline ---------- */

/** One finished turn: a proportional strip of its stages, the tools it ran, and — once you
    click it — the numbers behind the strip.

    This is the part that pays for itself on a bad day: "the reply took nine seconds" is a
    complaint, and "the reply took nine seconds, seven of them in add_to_library" is a bug
    report. The bar is the glance; the expansion is the evidence. */
function turnRow(turn, index) {
  const steps = turn.steps.filter((s) => s.ms >= MIN_SEGMENT_MS);
  const total = steps.reduce((sum, s) => sum + s.ms, 0);
  if (!total) return '';
  const open = expanded.has(turn.id);

  const bar = steps
    .map((s) => {
      const step = STEP[s.name] || {};
      const note = stepNote(s);
      return (
        '<i style="flex:' + s.ms + ';background:' + (step.hex || '#7f8794') + '"' +
        ' title="' + esc((step.label || s.name) + ' · ' + fmt(s.ms) + (note ? ' · ' + note : '')) +
        '"></i>'
      );
    })
    .join('');

  // The expansion: every stage named, timed, and — where it matters — explained. The notes
  // are the whole reason this exists ("head start" is the speculative transcript paying off).
  const legend = open
    ? '<div class="tlegend">' +
      steps
        .map((s) => {
          const step = STEP[s.name] || {};
          const note = stepNote(s);
          return (
            '<div class="tleg"><i style="background:' + (step.hex || '#7f8794') + '"></i>' +
            '<span>' + esc(step.label || s.name) + '</span>' +
            (note ? '<em>' + esc(note) + '</em>' : '') +
            '<b>' + fmt(s.ms) + '</b></div>'
          );
        })
        .join('') +
      '</div>'
    : '';

  const chips = turn.tools
    .map((c) => {
      const family = FAMILIES[c.family] || {};
      const detail = open && c.detail ? '<span class="tdet">' + esc(c.detail) + '</span>' : '';
      // The tone goes inline, so a failed call has to be red *here* — an inline custom
      // property outranks the `.bad` rule in the stylesheet, and the chip would otherwise
      // keep its family colour and only whisper the failure through its text.
      const tone = c.ok ? family.hex || '#94a3b8' : '#ef4b4b';
      return (
        '<b class="tchip' + (c.ok ? '' : ' bad') + '" style="--tone:' + tone +
        '" title="' + esc(c.label || family.label || c.name) + '">' +
        '<i></i>' + esc(c.name) +
        (c.ms == null ? '' : '<u>' + fmt(c.ms) + '</u>') + detail + '</b>'
      );
    })
    .join('');

  return (
    '<div class="trow' + (open ? ' open' : '') + '" data-turn="' + turn.id + '">' +
    '<div class="tmeta">' + esc(turn.trigger) +
    '<span>' + fmt(total) + '</span></div>' +
    '<div class="tbar">' + bar + '</div>' + legend +
    (chips ? '<div class="tchips">' + chips + '</div>' : '') +
    '</div>'
  );
}

/** Which turns are showing their numbers. Survives a re-render, so a row you opened doesn't
    snap shut the moment the next turn lands. */
const expanded = new Set();

/** The one-word reason a stage was unusually fast or slow — the interesting metadata only. */
function stepNote(s) {
  const meta = s.meta || {};
  if (meta.speculative) return 'head start';
  if (meta.early) return 'early clip';
  if (meta.failed) return 'failed over';
  if (meta.cut) return 'interrupted';
  if (meta.via) return meta.via;
  return '';
}

const fmt = (ms) => (ms >= 1000 ? (ms / 1000).toFixed(1) + 's' : Math.round(ms) + 'ms');

export function renderTimeline() {
  const el = $('timeline');
  if (!el) return;
  const rows = activity.turns.slice().reverse().map(turnRow).filter(Boolean).join('');
  el.innerHTML = rows || '<div class="empty">Turns appear here as they happen.</div>';
  // The panel earns its place on screen by having something in it — before the first turn
  // there is nothing to say, and an empty box beside the orb is just furniture.
  const panel = $('tl');
  if (panel) panel.hidden = !rows;
}

/** Minimise to the title bar, or restore. */
export function toggleTimeline(min) {
  const el = $('tl');
  if (!el) return;
  const now = min === undefined ? el.dataset.min !== '1' : !!min;
  el.dataset.min = now ? '1' : '0';
  const btn = $('tlmin');
  if (btn) {
    btn.textContent = now ? '+' : '–';
    btn.title = now ? 'Restore' : 'Minimise';
  }
}

/** Click a turn to show the numbers behind its bar. */
function bindRows() {
  const el = $('timeline');
  if (!el) return;
  el.addEventListener('click', (e) => {
    const row = e.target.closest('.trow');
    if (!row) return;
    const id = Number(row.dataset.turn);
    if (expanded.has(id)) expanded.delete(id);
    else expanded.add(id);
    renderTimeline();
  });
}

/** Drag the panel by its header.

    Pointer events rather than mouse events so it works from a trackpad, a touchscreen and a
    stylus with one code path; capture, so a fast drag that outruns the cursor doesn't drop
    the panel somewhere random. Kept inside the viewport on release — a panel dragged off the
    edge is a panel you can't get back without knowing to clear localStorage. */
function bindDrag() {
  const panel = $('tl');
  const head = $('tlhead');
  if (!panel || !head) return;
  let from = null;

  head.addEventListener('pointerdown', (e) => {
    if (e.target.closest('.tlbtn')) return;         // the minimise button is not a handle
    const box = panel.getBoundingClientRect();
    from = { x: e.clientX, y: e.clientY, left: box.left, top: box.top };
    head.setPointerCapture(e.pointerId);
    panel.classList.add('dragging');
  });

  head.addEventListener('pointermove', (e) => {
    if (!from) return;
    place(from.left + (e.clientX - from.x), from.top + (e.clientY - from.y));
  });

  const end = (e) => {
    if (!from) return;
    from = null;
    panel.classList.remove('dragging');
    if (head.hasPointerCapture?.(e.pointerId)) head.releasePointerCapture(e.pointerId);
    store();
  };
  head.addEventListener('pointerup', end);
  head.addEventListener('pointercancel', end);

  function place(left, top) {
    const box = panel.getBoundingClientRect();
    const x = Math.max(8, Math.min(innerWidth - box.width - 8, left));
    const y = Math.max(8, Math.min(innerHeight - 40, top));
    panel.style.left = x + 'px';
    panel.style.top = y + 'px';
    panel.style.bottom = 'auto';
  }

  function store() {
    try {
      localStorage.setItem('aria.tl', JSON.stringify({ left: panel.style.left,
                                                       top: panel.style.top }));
    } catch (_) { /* private mode: the panel just won't remember. Not worth failing over. */ }
  }

  try {
    const saved = JSON.parse(localStorage.getItem('aria.tl') || 'null');
    if (saved && saved.left) place(parseFloat(saved.left), parseFloat(saved.top));
  } catch (_) { /* ignore a corrupt entry and use the default corner */ }

  // A window that shrank below the remembered position would strand the panel off-screen.
  addEventListener('resize', () => {
    if (panel.style.left) place(parseFloat(panel.style.left), parseFloat(panel.style.top));
  });
}

export function bindTimeline() {
  bindRows();
  bindDrag();
}
