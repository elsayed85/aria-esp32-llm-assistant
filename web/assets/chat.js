/* The transcript drawer and the big subtitle over the orb.

   Two views of the same turn: the drawer keeps the history (your line, then Aria's typed in),
   while the subtitle shows the current exchange large and briefly, so you can read a reply
   from across the room without opening anything. */
import { $ } from "./util.js";
import { post } from "./net.js";

const YOU_HOLD = 3200; // your line is brief — you just said it
const REPLY_BASE = 3600,
  REPLY_PER_CHAR = 45,
  REPLY_MAX = 11000;
const CROSSFADE = 200,
  CLEAR_AFTER = 520;
const TYPE_CHARS = 2,
  TYPE_MS = 14; // reply typing speed

let speechTimer,
  speechSwap,
  typingEl = null,
  liveBub = null; // the bubble currently being streamed into, if any

export function scrollConvo() {
  const c = $("convo");
  c.scrollTop = c.scrollHeight;
}

/** Append an empty bubble and return it. */
function openBubble(cls) {
  const e = $("empty");
  if (e) e.remove();
  hideTyping();
  const d = document.createElement("div");
  d.className = "row " + cls;
  d.innerHTML =
    cls === "you" ? '<div class="av u">U</div>' : '<div class="av a">A</div>';
  const bub = document.createElement("div");
  bub.className = "bub";
  d.appendChild(bub);
  $("convo").appendChild(d);
  return bub;
}

/* A fragment of the reply, as the model generates it. Real streaming, so the text appears at
   the pace it is actually being written — which is also why it does NOT use typeInto: animating
   text that has already arrived would only add lag on top of the real thing. */
export function replyDelta(text) {
  if (!liveBub) liveBub = openBubble("aria");
  liveBub.textContent += text;
  scrollConvo();
}

/** The bubble in the transcript. Aria's is typed in; yours appears at once. */
export function bubble(who, text, cls) {
  // A streamed reply already has its bubble on screen — finish it with the authoritative text
  // rather than adding a second copy. The last few characters never arrive as a delta (they sit
  // below the coalescing threshold), so this is also what completes it.
  if (cls === "aria" && liveBub) {
    liveBub.textContent = text;
    liveBub = null;
    scrollConvo();
    return;
  }
  // A new user line means any half-streamed reply above it is orphaned — drop the handle so the
  // next reply opens its own bubble instead of back-filling one that now sits in the wrong place.
  if (cls === "you") liveBub = null;
  const bub = openBubble(cls);
  if (cls === "aria") typeInto(bub, text);
  else {
    bub.textContent = text;
    scrollConvo();
  }
}

function typeInto(el, text) {
  let i = 0;
  el.textContent = "";
  (function step() {
    if (i < text.length) {
      i = Math.min(text.length, i + TYPE_CHARS);
      el.textContent = text.slice(0, i);
      scrollConvo();
      setTimeout(step, TYPE_MS);
    }
  })();
}

/** The "…" bubble while it thinks, so the drawer isn't silent mid-turn. */
export function showTyping() {
  hideTyping();
  const e = $("empty");
  if (e) e.remove();
  typingEl = document.createElement("div");
  typingEl.className = "row aria typing";
  typingEl.innerHTML =
    '<div class="av a">A</div><div class="bub"><i></i><i></i><i></i></div>';
  $("convo").appendChild(typingEl);
  scrollConvo();
}

export function hideTyping() {
  if (typingEl) {
    typingEl.remove();
    typingEl = null;
  }
}

/** The large subtitle. Replies linger in proportion to their length; a caption already up
    (your line) fades out first so the reply crossfades in rather than swapping abruptly. */
export function flashSpeech(text, who) {
  const el = $("speech");
  clearTimeout(speechTimer);
  clearTimeout(speechSwap);
  const hold =
    who === "you"
      ? YOU_HOLD
      : Math.min(REPLY_MAX, REPLY_BASE + text.length * REPLY_PER_CHAR);
  const show = () => {
    el.className = "speech show" + (who === "you" ? " you" : "");
    el.textContent = who === "you" ? "“" + text + "”" : text;
    speechTimer = setTimeout(() => {
      el.classList.remove("show"); // fade out, then clear so nothing lingers
      speechSwap = setTimeout(() => {
        if (!el.classList.contains("show")) el.textContent = "";
      }, CLEAR_AFTER);
    }, hold);
  };
  if (el.classList.contains("show") && el.textContent) {
    el.classList.remove("show");
    speechSwap = setTimeout(show, CROSSFADE);
  } else show();
}

export function clearMem() {
  post("/api/reset_memory", {});
  $("convo").innerHTML = '<div class="empty" id="empty">✦ Chat cleared.</div>';
}
