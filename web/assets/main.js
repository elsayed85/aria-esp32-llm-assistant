/* Boot: wire the modules up, connect, and hand the markup its handlers.

   Load order matters only here — everything else is imported where it's used. The one
   surprising bit is `expose()`: index.html uses inline onclick/oninput attributes (this
   dashboard has no build step, by design), and those resolve against `window`, which a module's
   scope is not. So the handler surface the markup depends on is listed explicitly in one place
   rather than every function being an implicit global, which is what app.js used to be. */
import { bindAlerts } from "./alerts.js";
import {
  applyStep,
  applyTool,
  applyTurn,
  bindTimeline,
  renderTimeline,
  toggleTimeline,
} from "./activity.js";
import { clearMem } from "./chat.js";
import { FAMILIES } from "./contract.js";
import {
  bindChrome,
  closeDrawers,
  openDrawer,
  pickAudio,
  playTone,
  poke,
  sendComposer,
  toggleType,
  uploadAudio,
} from "./chrome.js";
import {
  disconnectDevice,
  doConnect,
  haveOnlineBoard,
  loadDevices,
  showPicker,
  startSession,
} from "./devices.js";
import { bindOrb, endCall } from "./interact.js";
import { setLevel } from "./motion.js";
import {
  applyNowPlaying,
  applyNowProgress,
  bindPlayer,
  music,
  musicPause,
  playAll,
  renderLib,
  toggleLib,
  toggleMin,
  updateMinLabel,
} from "./music.js";
import { initViz, sizeAll } from "./orb.js";
import { setState } from "./state.js";
import { flashSpeech } from "./chat.js";
import {
  refreshAll,
  scan,
  setGain,
  setVolume,
  sliderFill,
} from "./telemetry.js";
import { ui } from "./ui.js";
import { $ } from "./util.js";
import { connectWS } from "./ws.js";

/** The names index.html's inline handlers call. Keep this list and the markup in step. */
function expose() {
  Object.assign(window, {
    openDrawer,
    closeDrawers,
    toggleType,
    sendComposer,
    pickAudio,
    uploadAudio,
    playTone,
    clearMem,
    refreshAll,
    scan,
    sliderFill,
    setVolume,
    setGain,
    doConnect,
    loadDevices,
    showPicker,
    disconnectDevice,
    endCall,
    music,
    musicPause,
    toggleLib,
    renderLib,
    playAll,
    toggleMin,
    toggleTimeline,
  });
}

/* Preview mode — no device needed, for working on the UI:
     /?preview                     the orb at rest
     /?state=speaking              pin an emotion (any contract state)
     /?state=listening&lvl=0.6     …with a fake audio level, to see it react
     /?you=hello&say=hi+there      the live subtitle, your line then the reply
     /?np&dock=left&min=1&lib      the player card, docked / minimised / library open
     /?tools=music,info,memory     fake tool calls: satellites, caption and timeline
     /?tools=device!               trailing ! fails the call, to see the red exit  */
const PREVIEW_STATE = /(?:state=|[?&]s=)([a-z]+)/;

/** Replay a plausible turn's worth of activity events, so the tool layer can be worked on
    without a board, an API key, or the patience to say "what's the weather" forty times.
    Goes through the same applyTurn/applyTool/applyStep the WebSocket uses — nothing here is
    a second code path that could drift from the real one. */
function previewTools(spec) {
  const wanted = spec.split(",").filter(Boolean);
  applyTurn({ id: 1, phase: "start", trigger: "orb" });
  wanted.forEach((raw, i) => {
    const fails = raw.endsWith("!");
    const family = (fails ? raw.slice(0, -1) : raw).trim();
    const id = "preview-" + i;
    const label = ((FAMILIES[family] || {}).verb || "Working on it") + " (preview)";
    applyTool({ id, name: family + "_tool", family, phase: "decided" });
    setTimeout(() => applyTool({ id, name: family + "_tool", family, phase: "running", label }),
               500 + i * 700);
    setTimeout(() => {
      applyTool({ id, name: family + "_tool", family, phase: "done",
                  ok: !fails, ms: 400 + i * 350, detail: fails ? "it failed" : "done" });
      if (i === wanted.length - 1) {
        // Close the turn with a believable spread of stages, so the timeline has a row.
        [["listen", 1400], ["transcribe", 120], ["think", 2100], ["tools", 900],
         ["voice", 780], ["speak", 3200]].forEach(([name, ms]) =>
          applyStep({ turn: 1, name, at: "end", ms,
                      speculative: name === "transcribe" || undefined }));
        applyTurn({ id: 1, phase: "end" });
      }
    }, 2200 + i * 700);
  });
}

function applyPreview() {
  const q = (location.search || "") + (location.hash || "");
  if (!/preview|state=|[?&]s=/.test(q)) return false;
  ui.preview = true; // live WS states must not overwrite the pinned one
  $("picker").classList.add("hidden");
  document.body.classList.add("ready");

  const m = PREVIEW_STATE.exec(q);
  if (m) setState(m[1]);

  const lvl = /[?&]lvl=([0-9.]+)/.exec(q);
  if (lvl) {
    const val = parseFloat(lvl[1]);
    setInterval(() => setLevel(val), 60);
  }

  const tools = /[?&]tools=([a-z,!]+)/.exec(q);
  if (tools) previewTools(tools[1]);

  const you = /[?&]you=([^&]+)/.exec(q);
  if (you) flashSpeech(decodeURIComponent(you[1].replace(/\+/g, " ")), "you");
  const say = /[?&]say=([^&]+)/.exec(q);
  if (say) flashSpeech(decodeURIComponent(say[1].replace(/\+/g, " ")), "aria");

  if (/[?&#]np\b/.test(q)) {
    applyNowPlaying({
      track: "Amr Diab - Al Leila",
      title: "Al Leila",
      artist: "Amr Diab",
      art: false,
      shuffle: true,
      paused: false,
      repeat: true,
      queue: ["Song Two", "Song Three"],
    });
    applyNowProgress({ pos: 37, total: 100 });
    const card = $("nowcard");
    const dock = /[?&]dock=([a-z]+)/.exec(q);
    if (dock) {
      card.dataset.dock = dock[1];
      card.style.transform = "none";
      if (dock[1] === "left")
        card.style.cssText += ";left:8px;top:80px;right:auto;bottom:auto";
      if (dock[1] === "right") {
        card.style.cssText += ";right:8px;left:auto;top:80px;bottom:auto";
        requestAnimationFrame(() => card._npReflow?.());
      }
      if (dock[1] === "top") card.style.cssText += ";top:8px;left:50%";
      if (dock[1] === "bottom")
        card.style.cssText += ";bottom:8px;top:auto;left:50%";
    }
    if (/[?&]min=1/.test(q)) {
      card.dataset.min = "1";
      updateMinLabel(card);
    }
    if (/[?&]lib/.test(q)) toggleLib(true);
  }
  poke();
  sizeAll();
  return true;
}

/* ---------- go ---------- */
expose();
bindChrome();
bindOrb();
bindPlayer();
bindAlerts();
setState("idle");
bindTimeline();         // drag by the header, click a turn for its numbers
renderTimeline();       // the empty-state line, so the panel isn't a blank box on first load
initViz();
connectWS();

(async function boot() {
  if (applyPreview()) return;
  await loadDevices();
  if (haveOnlineBoard()) startSession();
  else showPicker();
})();

window.addEventListener("hashchange", applyPreview);
poke();
