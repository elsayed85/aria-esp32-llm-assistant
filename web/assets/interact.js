/* The orb as a button — the browser's mirror of the device's K2.

     tap   → one turn (listen → reply → Ready); tap again while listening = "I'm done"
     hold  → hands-free call mode, until you hold again / press End

   Space does the same thing, with the same tap/hold distinction, so the whole dashboard is
   usable from the keyboard. */
import { toggleType } from "./chrome.js";
import { post } from "./net.js";
import { setState } from "./state.js";
import { ui } from "./ui.js";
import { $ } from "./util.js";

const HOLD_MS = 550;
let holdTimer = null,
  held = false;

/** Is the orb live? (a device is connected and the picker is closed) */
export function orbReady() {
  return (
    document.body.classList.contains("ready") &&
    $("picker").classList.contains("hidden")
  );
}

export function singleTurn() {
  if (!orbReady()) return;
  if (ui.state === "listening") {
    post("/api/stop_listening", {});
    return;
  } // tap = "send it now"
  if (ui.inCall) return; // mid-call but not listening → ignore the tap
  if (ui.state !== "idle" && ui.state !== "ready") return; // a turn is already running
  post("/api/converse", {}); // fire-and-forget; states arrive over the WS
}

export function startCall() {
  if (!orbReady() || ui.inCall) return;
  post("/api/call/start", {}); // server-driven: the WS 'call' event flips the UI on
}

export function endCall() {
  post("/api/call/end", {});
  ui.inCall = false;
  setCallUI(false);
}

/* ---------- tap vs hold ---------- */
export function orbDown() {
  if (!orbReady()) return;
  held = false;
  clearTimeout(holdTimer);
  holdTimer = setTimeout(() => {
    held = true;
    startCall();
  }, HOLD_MS);
}

export function orbUp() {
  if (holdTimer) {
    clearTimeout(holdTimer);
    holdTimer = null;
  }
  if (held) {
    held = false;
    return;
  } // the hold already started a call
  singleTurn(); // otherwise it was a quick tap
}

export function orbCancel() {
  if (holdTimer) {
    clearTimeout(holdTimer);
    holdTimer = null;
  }
  held = false;
}

/** Call mode on/off: the badge, the halo, and the locked composer. */
export function setCallUI(on) {
  $("callbar").hidden = !on;
  document.body.classList.toggle("incall", on);
  $("composerInput").disabled = on;
  if (on) {
    toggleType(false);
    setState("listening");
  }
  // Call ended: always return the orb and pill to rest. The old guard (only re-set idle if
  // already idle) left the pill stuck on "Listening"/"Speaking" when you hung up mid-turn.
  // The server also emits state=idle to confirm/resync.
  else if (!ui.preview) setState("idle");
}

/* ---------- bindings ---------- */
export function bindOrb() {
  $("hit").addEventListener("pointerdown", orbDown);
  $("hit").addEventListener("pointerup", orbUp);
  $("hit").addEventListener("pointercancel", orbCancel);
  // keyboard: tap Space = one turn; hold Space = call (ignore auto-repeat while held)
  document.addEventListener("keydown", (e) => {
    if (
      e.code === "Space" &&
      !e.repeat &&
      document.body.classList.contains("ready") &&
      !/^(INPUT|TEXTAREA)$/.test(document.activeElement.tagName)
    ) {
      e.preventDefault();
      orbDown();
    }
  });
  document.addEventListener("keyup", (e) => {
    if (e.code === "Space") orbUp();
  });
}
