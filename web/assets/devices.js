/* The device picker: which board this dashboard drives.

   The WiFi board is the one that's actually controlled; USB entries are listed (greyed) because
   seeing your board enumerate over USB is how you tell a flashing problem from a network one.
   The choice is remembered in localStorage, and the spoken greeting is fired once per browser
   session — not once per page load — so a refresh doesn't make it say hello again. */
import { closeDrawers, poke } from "./chrome.js";
import { setCallUI } from "./interact.js";
import { showPlayer } from "./music.js";
import { getj, post } from "./net.js";
import { sizeAll } from "./orb.js";
import { refreshAll } from "./telemetry.js";
import { ui } from "./ui.js";
import { $, esc } from "./util.js";

let devices = [],
  selected = null;

export async function loadDevices() {
  $("devlist").innerHTML =
    '<div class="empty" style="padding:10px;color:var(--muted)">Scanning…</div>';
  try {
    const d = await getj("/api/devices");
    devices = d.devices || [];
    const saved = localStorage.getItem("deviceId");
    selected =
      devices.find((x) => x.id === saved && x.kind === "wifi") ||
      devices.find((x) => x.default && x.online) ||
      devices.find((x) => x.kind === "wifi" && x.online) ||
      devices.find((x) => x.kind === "wifi") ||
      null;
    renderDevices();
  } catch (e) {
    $("devlist").innerHTML =
      '<div class="empty" style="color:#ff9a9a">Could not reach the dashboard server.</div>';
  }
}

function renderDevices() {
  const list = $("devlist");
  list.innerHTML = "";
  devices.forEach((d) => {
    const el = document.createElement("div");
    el.className =
      "dev" +
      (d === selected ? " sel" : "") +
      (d.online ? "" : " off") +
      (d.kind === "usb" ? " disabled" : "");
    el.innerHTML =
      '<div class="dev-ic">' +
      (d.kind === "wifi" ? "📡" : "🔌") +
      "</div>" +
      '<div class="dev-main"><div class="dev-name">' +
      esc(d.name) +
      "</div>" +
      '<div class="dev-addr">' +
      esc(d.addr) +
      "</div></div>" +
      '<div class="dev-st"><span class="dot"></span>' +
      (d.online ? "online" : "offline") +
      "</div>";
    if (d.kind === "usb") {
      el.title =
        "USB is for flashing/serial — the dashboard talks to the board over WiFi.";
    } else {
      el.onclick = () => {
        selected = d;
        localStorage.setItem("deviceId", d.id);
        renderDevices();
      };
    }
    list.appendChild(el);
  });
  const ok = selected && selected.kind === "wifi" && selected.online;
  $("pkConnect").disabled = !ok;
  $("pkConnect").textContent = ok
    ? "Connect"
    : selected && !selected.online
      ? "Device offline"
      : "Select a device";
}

/** Can the orb be used right now? (used by the boot path to auto-connect) */
export function haveOnlineBoard() {
  return !!(selected && selected.kind === "wifi" && selected.online);
}

export function doConnect() {
  startSession();
}

export function startSession() {
  if (!selected || selected.kind !== "wifi") return;
  $("picker").classList.add("hidden");
  document.body.classList.add("ready");
  $("hdrSub").textContent = selected.addr;
  post("/api/select", { ip: selected.ip, port: selected.port });
  if (!sessionStorage.getItem("greeted")) {
    // greet once per session
    post("/api/connect");
    sessionStorage.setItem("greeted", "1");
  }
  refreshAll();
  poke();
  sizeAll();
  showPlayer();
}

export function showPicker() {
  ui.inCall = false;
  setCallUI(false);
  closeDrawers();
  $("picker").classList.remove("hidden");
  loadDevices();
}

export function disconnectDevice() {
  if (ui.inCall) {
    ui.inCall = false;
    setCallUI(false);
  }
  closeDrawers();
  sessionStorage.removeItem("greeted");
  post("/api/disconnect");
  setTimeout(showPicker, 350); // let the spoken sign-off start before the picker covers it
}
