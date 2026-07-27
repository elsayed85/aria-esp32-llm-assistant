# Deploy — making Aria reliable & usable anywhere

**Goal:** plug the board into any USB power on any 2.4 GHz WiFi (home, café, iPhone
hotspot), and it *just works* — laptop off, you anywhere, reliable. This doc is the
plan of record for getting there.

> Status: **proposal / not yet built.** Today's setup (Mac server + same-LAN) is in
> [SERVER.md](SERVER.md) / [RUNBOOK.md](RUNBOOK.md). This is where we're going.

---

## 1. Why it's coupled today (the root cause)

The "same network + laptop on" requirement isn't arbitrary — it falls out of **one
design choice: the server dials the board.**

- `server/device/client.py` opens a TCP connection **to** the board's IP (`192.168.178.117:8888`
  from `config/device.yaml`); the board just `listen()`s on `:8888` (`firmware/voice_server.py`).
- **Server → board** means the server must reach the board's LAN IP → **same LAN required.**
- The board is **2.4 GHz-only MicroPython** and can't run a VPN/Tailscale, so you can't
  tunnel *to* it either.
- Separately, the **brain-host needs internet** (it makes the Claude/Whisper/TTS calls;
  the board never touches the cloud directly).

So there are only two ways out:
- **(A)** keep board + brain on *whatever* LAN is around (a hotspot), or
- **(B)** invert the direction so the *board dials out* to a brain on the internet.

The three tiers below are one of those two. Tier 3 (B) is the end state.

---

## 2. The three tiers

### Tier 1 — iPhone hotspot + laptop (works today, smallest change)
Both the board and the Mac join your iPhone Personal Hotspot. Phone gives internet
(APIs work) and they share one small LAN (server reaches board). **You still carry the
laptop, but you're mobile.** Blocked today by:
- Firmware joins a **single hard-coded SSID** (`firmware/wifi_config.py`) → needs a
  **list of known networks** it tries in order (home FRITZ *or* iPhone hotspot).
- The board IP **changes** on the hotspot (Apple uses `172.20.10.x`), so the fixed
  `board_ip` in `config/device.yaml` is wrong → give the board an **mDNS name** (`aria.local`) and point
  `BoardClient` at that (`board.set_target()` already exists; a 14-host subnet scan is a
  trivial fallback).
- On the phone: **"Maximize Compatibility" ON** so the hotspot broadcasts 2.4 GHz.

### Tier 2 — tiny always-on brain you carry (drops the laptop)
Same architecture, but the brain runs headless on a **Raspberry Pi / mini-PC** instead
of the Mac. Board + Pi both on the hotspot, both off one powerbank → a self-contained
appliance. Still same-LAN + internet, but **no laptop.** Reuses Tier 1's multi-net + mDNS.

### Tier 3 — cloud/home brain, board dials home (true anywhere) ← **the target**
The board opens an **outbound persistent secure WebSocket** to an always-on brain on the
internet; the same command protocol rides that one pipe. Outbound-only works through
every NAT/hotspot/café firewall → **any WiFi, no laptop, no same-LAN.**

---

## 3. Recommended architecture (Tier 3)

**The board dials home over a single persistent secure WebSocket to an always-on brain
on a Raspberry Pi at your house, published to the internet by a Cloudflare Tunnel — with
reconnect / heartbeat / watchdog hardening on both ends.**

```
[ ESP32-S3 ]  --outbound WSS (dials out)-->  [ Cloudflare edge ]  --tunnel-->  [ Pi at home: brain ]  --API-->  Claude/OpenAI
 any café/hotspot WiFi                         TLS + auth                        python -m server, always-on     (the latency floor)
 no laptop, no same-LAN                                                          systemd Restart=always
```

### Why each choice
- **Invert the transport (board dials out).** The one thing that actually delivers
  "anywhere." The board keeps the exact protocol (`REC`/`PLAY`/`STATE`/`BTNGET`), just
  over **one persistent pipe**: control = text frames, streamed audio = binary frames,
  same socket.
- **Brain on a Pi at home + Cloudflare Tunnel — not a rented VM.**
  - **Free**, and **no open firewall ports** (the tunnel dials out from the Pi too);
    Cloudflare gives you `wss://aria.yourdomain` with TLS handled.
  - **API keys stay on your hardware.**
  - **Latency is fine** — the floor is the LLM (2-5 s) + Whisper/TTS; a home hop adds
    tens of ms.
  - The Pi is also the **always-on host**, so the laptop is retired for good.
  - *Alternative:* a small cloud VM (~$5/mo) if home internet is flaky or you don't want
    a box at home — **same architecture, just move the brain there.** Nothing else changes.
- **Reliability hardening (what makes it "work great," not just "work").**
  - **Board:** reconnect-forever with backoff (**landed** in the firmware refactor — it
    previously died after ~25 s if WiFi wasn't up, `firmware/voice_server.py`) and a
    **hardware watchdog (WDT)** so a wedged board auto-reboots (both tunable in
    `config/device.yaml` under `wifi:`); still to add: WS ping/heartbeat to catch dead
    sockets fast, and a multi-net WiFi list.
  - **Server:** `systemd Restart=always` + `After=network-online.target` (survives
    crashes/reboots unattended); auto re-register the device on reconnect; a
    last-will/disconnect signal so the dashboard shows "device offline" honestly.
  - **Auth:** per-device token + TLS. Optionally **Cloudflare Access** so *you* can open
    the dashboard UI from your phone anywhere, behind login.
- **Keep the fast brain, add streaming TTS.** Claude Haiku + Whisper stay (measured
  fastest). Bundle in **sentence-streaming TTS** so it starts speaking before the full
  reply is generated — biggest perceived-speed win, and it matters more once audio routes
  through the internet.

---

## 4. The honest risk & how to de-risk

The meaty part is **MicroPython TLS + interleaving streamed binary audio with the text
control channel on one WebSocket.** TLS on the ESP32-S3 is fine (8 MB PSRAM); the framing
is fiddly.

- **De-risk:** build & test the WS transport **in isolation first** (a throwaway
  `REC`→`PLAY` round-trip over the tunnel) before touching the rest of the firmware.
- **Fallback if flaky:** **MQTT-over-TLS for control** (`umqtt.robust` auto-reconnects,
  rock-solid) **+ a WS stream for audio only** — more robust, but two transports. Start
  single-WS; split only if testing forces it.

**Latency note:** audio that's LAN-local today (board↔Mac) will route board→café→home. A
5 s utterance ≈ 160 KB of raw 16 kHz PCM — 1-2 s over a weak hotspot at worst, and
**streaming while recording hides it.** Acceptable. (Opus compression is impractical on
MicroPython; skip it.)

---

## 5. Phased build (each phase usable on its own)

| Phase | Work | Effort | Cost |
|---|---|---|---|
| **0. Reliability now** | Multi-network WiFi + reconnect-forever + WDT + mDNS (`aria.local`). **Reconnect-forever + WDT already landed** in the firmware refactor (tunables in `config/device.yaml`); multi-net + mDNS remain. Self-heals today's LAN setup and adds iPhone-hotspot mobility. Reused by everything. | ~½ day | $0 |
| **1. WS transport spike** | Prove board↔brain over one WSS through a Cloudflare Tunnel (echo `REC`→`PLAY`). De-risks the hard part. | ~1 day | $0 (domain or free CF hostname) |
| **2. Port the protocol** | Move `REC/PLAY/STATE/BTNGET` + streamed audio onto the persistent WS; refactor `BoardClient` from "dial board" → "write to registered device." | ~1-2 days | $0 |
| **3. Deploy the brain** | Pi imaged, repo + `.env`, `systemd` service, tunnel as a service. Laptop retired. | ~½ day | Pi ~$15-60 + SD |
| **4. Polish** | Streaming TTS, device-offline UI, auth token, dashboard-from-phone via CF Access. | ~1 day | $0 |

**Total ≈ 4-6 focused days, ~$15-60 one-time, $0/mo.**

Start with **Phase 0** regardless of the final host — it's pure reliability win and every
later phase reuses it.

---

## 6. Gotchas / known constraints to carry in

- **Firmware reflash needs a USB *data* cable + reset** (cp + reset, both). No
  firmware-over-WiFi path (see [FIRMWARE.md](FIRMWARE.md)).
- **Board WiFi is 2.4 GHz only.** iPhone hotspot → "Maximize Compatibility" ON.
- **`audioop` is removed in Python 3.13** — the Pi/VM must run Python 3.11/3.12 (or vendor
  `audioop-lts`). `server/audio/dsp.py` uses it.
- **Board is single-connection / half-duplex** — keep access sequential; the persistent-WS
  model must respect this (one command in flight).
- **Weak WiFi** (board RSSI ~−75/−80 today) → the reconnect/backoff + WDT matter; better AP
  placement or a static lease helps.
- **Secrets** (`.env`: ANTHROPIC/OPENAI/GOOGLE keys) move to the Pi/VM — encrypt the SD card
  or accept the risk; never into a public repo.

---

## 7. Decisions needed to start
- A **domain** (or use a free Cloudflare `*.cfargotunnel.com` hostname to begin).
- Is a **Pi already at home**, or should we spec one? (Pi Zero 2 W suffices — heavy compute
  is the cloud APIs; Pi 4 is comfier.)
- Is **home internet reliable enough** to host the brain? If not, point Phase 3 at a ~$5/mo
  VM instead — no other change.

---

## 8. See also
- [../MASTERPLAN.md](../MASTERPLAN.md) — roadmap; this doc details Phases 1 & 3 ("no laptop"
  / "deploy off the laptop").
- [SERVER.md](SERVER.md) / [FIRMWARE.md](FIRMWARE.md) — how the brain and device work today.
- [RUNBOOK.md](RUNBOOK.md) — operating & troubleshooting the current setup.
