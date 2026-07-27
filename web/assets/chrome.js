/* The chrome around the orb: drawers, the type-to-ask composer, and the auto-hide reveal.

   The dashboard is meant to look like a device, not an app, so everything folds away: the
   chrome fades out a few seconds after you stop moving, and comes back on any input. */
import { post } from "./net.js";
import { toast } from "./toast.js";
import { $ } from "./util.js";

const HIDE_MS = 3600;
let hideTimer,
  composerMode = "ask";

/* ---------- drawers ---------- */
export function openDrawer(which) {
  closeDrawers(true);
  $(which === "chat" ? "drawerChat" : "drawerCfg").classList.add("open");
  document.body.classList.add("ui-open");
}

export function closeDrawers(keepOpenClass) {
  $("drawerChat").classList.remove("open");
  $("drawerCfg").classList.remove("open");
  if (!keepOpenClass) document.body.classList.remove("ui-open");
}

/* ---------- composer ---------- */
export function toggleType(force) {
  const w = $("composerWrap");
  const show = force === undefined ? w.hidden : force;
  w.hidden = !show;
  if (show) {
    document.body.classList.add("ui-open");
    $("composerInput").focus();
  } else if (
    !$("drawerChat").classList.contains("open") &&
    !$("drawerCfg").classList.contains("open")
  ) {
    document.body.classList.remove("ui-open");
  }
}

/** Ask (an LLM turn) or Say (spoken verbatim) — the mode buttons pick the endpoint. */
export function sendComposer() {
  const el = $("composerInput"),
    t = el.value.trim();
  if (!t) return;
  post(composerMode === "ask" ? "/api/ask" : "/api/say", { text: t });
  el.value = "";
  el.focus();
}

/* ---------- chrome reveal ---------- */
export function poke() {
  document.body.classList.add("active");
  clearTimeout(hideTimer);
  hideTimer = setTimeout(
    () => document.body.classList.remove("active"),
    HIDE_MS,
  );
}

/* ---------- audio upload ---------- */
export function pickAudio() {
  $("audioFile").click();
}

export async function uploadAudio(input) {
  const f = input.files[0];
  if (!f) return;
  input.value = "";
  const ext = (f.name.split(".").pop() || "bin").toLowerCase();
  toast("Playing " + f.name + "…", true);
  try {
    const r = await fetch(
      "/api/play_audio?ext=" +
        encodeURIComponent(ext) +
        "&name=" +
        encodeURIComponent(f.name),
      {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream" },
        body: await f.arrayBuffer(),
      },
    );
    if (!r.ok) throw new Error("HTTP " + r.status);
  } catch (e) {
    toast("Play failed: " + e.message);
  }
}

export function playTone() {
  post("/api/tone", { freq: 880, ms: 400 });
}

/* ---------- bindings ---------- */
export function bindChrome() {
  document.addEventListener("mousemove", poke);
  document.addEventListener("touchstart", poke, { passive: true });
  document.addEventListener("keydown", poke);

  $("mode").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    composerMode = b.dataset.m;
    [...$("mode").children].forEach((x) =>
      x.setAttribute("aria-pressed", x === b),
    );
    $("composerInput").placeholder =
      composerMode === "ask"
        ? "Ask Claude anything…"
        : "Type text for Aria to say aloud…";
  });

  $("ipchip").onclick = () => {
    const ip = $("ipval").textContent;
    if (ip && ip !== "—") {
      navigator.clipboard?.writeText(ip);
      toast("Copied " + ip, true);
    }
  };
}
