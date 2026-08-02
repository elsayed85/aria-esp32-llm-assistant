/* The WebSocket: every change in the device's world arrives here.

   The dashboard holds no polling loop of its own — one connection carries state, audio level,
   your words, replies, telemetry, alerts and now-playing. On reconnect the server replays the
   current truth (state, call, status, rtc, alerts, now-playing), so the UI resyncs itself
   rather than waiting for something to happen. */
import { applyAlerts } from "./alerts.js";
import { applyStep, applyTool, applyTurn } from "./activity.js";
import { bubble, flashSpeech, replyDelta } from "./chat.js";
import { setCallUI } from "./interact.js";
import { applyMood, setLevel } from "./motion.js";
import { applyNowPlaying, applyNowProgress } from "./music.js";
import { setState } from "./state.js";
import { applyRtc, applyStatus, handleBoard } from "./telemetry.js";
import { toast } from "./toast.js";
import { ui } from "./ui.js";
import { $ } from "./util.js";

const BACKOFF_START = 1000,
  BACKOFF_MAX = 15000,
  BACKOFF_GROW = 1.7;
let backoff = BACKOFF_START;

export function connectWS() {
  const ws = new WebSocket(
    (location.protocol === "https:" ? "wss://" : "ws://") +
      location.host +
      "/ws",
  );

  ws.onopen = () => {
    $("live").className = "live on";
    $("connlabel").textContent = "live";
    backoff = BACKOFF_START;
  };
  ws.onclose = () => {
    $("live").className = "live off";
    $("connlabel").textContent = "reconnecting";
    // exponential backoff (capped) so a downed server isn't hammered
    setTimeout(connectWS, backoff);
    backoff = Math.min(Math.round(backoff * BACKOFF_GROW), BACKOFF_MAX);
  };
  ws.onerror = () => ws.close();

  ws.onmessage = (ev) => {
    let m;
    try {
      m = JSON.parse(ev.data);
    } catch (_) {
      return;
    }
    switch (m.t) {
      case "state":
        if (!ui.preview) setState(m.state);
        break;
      case "call":
        ui.inCall = m.active;
        setCallUI(m.active);
        break;
      case "mood":
        applyMood(m.rgb);
        break;
      case "level":
        setLevel(m.v);
        break;
      // The provenance contract (server/pipeline.py): which tool, which stage, which turn.
      // Transient by nature — unlike `state` there is nothing to replay on reconnect, since
      // a turn either is or isn't in flight when you arrive.
      case "turn":
        applyTurn(m);
        break;
      case "step":
        applyStep(m);
        break;
      case "tool":
        applyTool(m);
        break;
      case "you":
        bubble("You", m.text, "you");
        flashSpeech(m.text, "you");
        break;
      case "reply_delta":
        replyDelta(m.text);
        break;
      case "reply":
        bubble("Aria", m.text, "aria");
        flashSpeech(m.text, "aria");
        if (window.__orbBounce) window.__orbBounce();
        break;
      case "board":
        handleBoard(m.op, m.data);
        break;
      case "status":
        applyStatus(m);
        break;
      case "rtc":
        applyRtc(m);
        break;
      case "alerts":
        applyAlerts(m.items);
        break;
      case "info":
        toast(m.msg, true);
        break;
      case "error":
        toast(m.msg);
        break;
      case "nowplaying":
        applyNowPlaying(m);
        break;
      case "nowprogress":
        applyNowProgress(m);
        break;
      default:
        console.debug("unhandled WS event:", m.t, m);
    }
  };
}
