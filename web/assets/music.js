/* The mini-player: now-playing, the library browser, and transport.

   All of it works without the assistant — these are buttons hitting /api/music/*, so you can
   put a song on without saying a word. The card is draggable and docks to any edge, and where
   you left it survives a refresh. */
import { post } from "./net.js";
import { $, esc } from "./util.js";

const SNAP = 60; // px from an edge that triggers docking
const MARGIN = 8; // gap kept from the window edges
const STORE_KEY = "npPosV2";

let lib = [],
  libShown = [];

/* ---------- transport ---------- */
export function music(action) {
  fetch("/api/music/" + action, { method: "POST" }).catch(() => {});
}

export function musicPause() {
  music($("npPause").textContent === "►" ? "resume" : "pause");
}

/** Reveal the card (on connect) — it stays reachable from then on. */
export function showPlayer() {
  const c = $("nowcard");
  if (c && c.hidden) {
    c.hidden = false;
    applyNowPlaying({ track: null });
  }
}

/* ---------- library browser ---------- */
export async function toggleLib(force) {
  const el = $("liblist");
  const show = force !== undefined ? force : el.hidden;
  el.hidden = !show;
  if (show) {
    await loadLibrary();
    $("libFilter")?.focus();
  }
}

async function loadLibrary() {
  try {
    const j = await fetch("/api/music/library").then((r) => r.json());
    lib = j.tracks || [];
  } catch (_) {
    lib = [];
  }
  // one delegated handler, so re-rendering the rows can't leak listeners
  $("librows").onclick = (e) => {
    const b = e.target.closest(".librow");
    if (b) playTrack(libShown[+b.dataset.i]);
  };
  renderLib();
}

export function renderLib() {
  const q = ($("libFilter").value || "").toLowerCase().trim();
  libShown = lib.filter((n) => !q || n.toLowerCase().includes(q));
  $("librows").innerHTML = libShown.length
    ? libShown
        .map(
          (n, i) =>
            '<button class="librow" data-i="' +
            i +
            '">' +
            '<span class="li">♪</span><span class="lt">' +
            esc(n) +
            "</span></button>",
        )
        .join("")
    : '<div class="libempty">' +
      (lib.length
        ? "No matches"
        : "No music yet — drop audio files into the music folder") +
      "</div>";
}

export function playTrack(name) {
  if (!name) return;
  post("/api/music/play", { track: name });
  toggleLib(false);
}

export function playAll(shuffle) {
  post("/api/music/play_all", { shuffle: !!shuffle });
  toggleLib(false);
}

/* ---------- the card ---------- */
export function applyNowPlaying(m) {
  const card = $("nowcard");
  if (!card) return;
  card.hidden = false; // persistent mini-player
  if (!m.track) {
    // idle: nothing playing, still browsable
    document.body.classList.remove("playing");
    $("npTitle").textContent = "Music";
    $("npSub").textContent = "Nothing playing — tap ☰ to browse";
    $("npPause").textContent = "►";
    $("npArt").hidden = true;
    $("npArt").style.backgroundImage = "";
    card.style.setProperty("--np", "0%");
    return;
  }
  document.body.classList.add("playing");
  $("npTitle").textContent = m.title || m.track;
  const bits = [];
  if (m.artist) bits.push(m.artist);
  bits.push((m.shuffle ? "🔀 " : "") + (m.paused ? "paused" : "playing"));
  if (m.queue && m.queue.length) bits.push("+" + m.queue.length + " in queue");
  $("npSub").textContent = bits.join(" · ");
  $("npPause").textContent = m.paused ? "►" : "❚❚";
  $("npShuf").classList.toggle("on", !!m.shuffle);
  const rep = $("npRepeat");
  if (rep) rep.classList.toggle("on", m.repeat !== false);
  const art = $("npArt"); // show cover only if one exists
  if (m.art) {
    art.style.backgroundImage =
      "url('/api/music/artwork?t=" + encodeURIComponent(m.track) + "')";
    art.hidden = false;
  } else {
    art.hidden = true;
    art.style.backgroundImage = "";
  }
}

export function applyNowProgress(m) {
  if (m.total)
    $("nowcard").style.setProperty(
      "--np",
      ((100 * m.pos) / m.total).toFixed(1) + "%",
    );
}

/* ---------- draggable + edge-dockable ---------- */
function updateMinLabel(el) {
  const b = el.querySelector(".npmin");
  if (b) b.textContent = el.dataset.min === "1" ? "⤢" : "–";
}

export function toggleMin() {
  const c = $("nowcard");
  if (!c) return;
  c.dataset.min = c.dataset.min === "1" ? "" : "1";
  updateMinLabel(c);
  requestAnimationFrame(() => {
    c._npReflow?.();
    c._npSave?.();
  });
}

/** Drag near the left/right edge → snaps vertical; near top/bottom → snaps as a bar;
    elsewhere → floats. Position, dock side and minimised state persist. */
export function makeDraggable(el, key) {
  if (!el) return;
  const place = (x, y) => {
    el.style.left = x + "px";
    el.style.top = y + "px";
    el.style.right = "auto";
    el.style.bottom = "auto";
    el.style.transform = "none";
  };
  const reflow = () => {
    // clamp / re-pin to the current dock after a size or window change
    const w = el.offsetWidth || 280,
      h = el.offsetHeight || 70,
      d = el.dataset.dock || "free";
    let x = parseFloat(el.style.left) || 0,
      y = parseFloat(el.style.top) || 0;
    if (d === "left") x = MARGIN;
    if (d === "right") x = innerWidth - w - MARGIN;
    if (d === "top") y = MARGIN;
    if (d === "bottom") y = innerHeight - h - MARGIN;
    place(
      Math.max(MARGIN, Math.min(innerWidth - w - MARGIN, x)),
      Math.max(MARGIN, Math.min(innerHeight - h - MARGIN, y)),
    );
  };
  const save = () => {
    try {
      localStorage.setItem(
        key,
        JSON.stringify({
          x: parseFloat(el.style.left) || 0,
          y: parseFloat(el.style.top) || 0,
          dock: el.dataset.dock || "free",
          min: el.dataset.min || "",
        }),
      );
    } catch (_) {}
  };
  el._npSave = save;
  el._npReflow = reflow;

  try {
    // restore where it was left
    const p = JSON.parse(localStorage.getItem(key) || "null");
    if (p) {
      if (p.dock) el.dataset.dock = p.dock;
      if (p.min) el.dataset.min = p.min;
      updateMinLabel(el);
      if (p.dock && p.dock !== "free") {
        place(p.x || MARGIN, p.y || MARGIN);
        requestAnimationFrame(reflow);
      } else if (p.x != null) place(p.x, p.y);
    }
  } catch (_) {}

  let sx,
    sy,
    ox,
    oy,
    drag = false;
  el.style.cursor = "grab";
  el.style.touchAction = "none";
  el.addEventListener("pointerdown", (e) => {
    if (e.target.closest("button, input, a")) return; // let the controls work
    const r = el.getBoundingClientRect();
    el.classList.add("dragging");
    place(r.left, r.top);
    drag = true;
    ox = r.left;
    oy = r.top;
    sx = e.clientX;
    sy = e.clientY;
    el.setPointerCapture(e.pointerId);
    el.style.cursor = "grabbing";
    e.preventDefault();
  });
  el.addEventListener("pointermove", (e) => {
    if (!drag) return;
    const w = el.offsetWidth,
      h = el.offsetHeight;
    const x = ox + (e.clientX - sx),
      y = oy + (e.clientY - sy);
    place(
      Math.max(MARGIN, Math.min(innerWidth - w - MARGIN, x)),
      Math.max(MARGIN, Math.min(innerHeight - h - MARGIN, y)),
    );
  });
  const end = () => {
    if (!drag) return;
    drag = false;
    el.style.cursor = "grab";
    const r = el.getBoundingClientRect(); // dock from where it landed
    let dock = "free";
    if (r.left <= SNAP) dock = "left";
    else if (innerWidth - r.right <= SNAP) dock = "right";
    else if (r.top <= SNAP) dock = "top";
    else if (innerHeight - r.bottom <= SNAP) dock = "bottom";
    el.dataset.dock = dock;
    el.classList.remove("dragging"); // re-enable the morph/snap animation
    requestAnimationFrame(reflow);
    save();
  };
  el.addEventListener("pointerup", end);
  el.addEventListener("pointercancel", end);
  addEventListener("resize", () => {
    if (el.style.left) reflow();
  });
}

export function bindPlayer() {
  makeDraggable($("nowcard"), STORE_KEY);
}
export { updateMinLabel };
