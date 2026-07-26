# Aria — Master Plan

_A standalone, always-available personal voice assistant for work, on the Waveshare
ESP32-S3-AUDIO-Board. Press to talk, answers via OpenAI, calls tools into your
company accounts. Runs on powerbank/battery + WiFi. No laptop needed to operate._

Last updated: 2026-07-21

---

## 1. Vision & the one hard constraint

**Goal:** a physical device you press (later: wake-word) to talk to, that answers
using an LLM and can take real actions in your work accounts (email, calendar,
Slack, internal APIs). Portable — powerbank or its own LiPo. Works anytime.

**The one constraint that shapes everything:** a real LLM cannot run on the
ESP32-S3 (8 MB RAM). The chip can only do wake-word detection and small fixed
command sets locally. So the "brain" always lives on a server reached over WiFi —
**but that server does not have to be your laptop.** The device talks directly to
the server; the laptop is not in the loop once the server runs elsewhere.

## 2. Architecture (decided)

```
[ ESP32-S3 device ]  --WiFi/HTTP-->  [ your server (brain) ]  --API-->  [ OpenAI ]
  mic + speaker                        Whisper STT                        + MCP
  7x RGB ring                          OpenAI LLM + tool loop             company
  K1/K2/K3 + BOOT                      TTS                                accounts
  battery/powerbank                    all tools + integrations
  (owns its ring feedback)             runs headless (no browser)
```

- **Device = reliable voice terminal.** On button/wake: record → send to server →
  play reply. Owns its LED ring animation for instant feedback.
- **Server = your own brain, headless.** Your existing `dashboard.py` pipeline,
  refactored to run as a background service with no browser required. Runs on the
  **Mac now** → redeploys unchanged to a **Raspberry Pi / mini-PC / cloud VM later.**
- **Trigger:** the board stays passive (keeps today's serialized-hub model). Add a
  `BTN` firmware command that returns the TCA9555 button register; the always-on
  server polls it (~150 ms, edge-detect). Press K2 → server runs the existing
  `/api/converse` turn. No outbound HTTP or `urequests` on the board.
- **Providers:** the LLM vendor is a *preference, not a constraint* — the current
  Claude stack already does tool-calling and MCP inside your own server, so nothing
  about your goal requires a swap. You chose OpenAI (sensible: single vendor, since
  STT/TTS are already OpenAI), so we'll end there — but as an **isolated swap AFTER
  the features that matter work** (Phase 4), not a gate in front of them. Keep the
  working mic-VAD + Whisper STT + TTS. Company tools = LLM function tools + **MCP.**
- **Why our own server, not off-the-shelf XiaoZhi:** private company tool-calling
  needs authenticated, custom integrations that only *our* server can own. XiaoZhi's
  self-host server has no native Claude/OpenAI-tools-for-your-accounts path and is
  built around Chinese clouds. We keep full control and ~90% of the brain already built.

## 3. Root cause found: the ring "red bug" (finally)

**Every past red fix targeted the wrong layer.** With `main.py` paused and the
NeoPixels driven directly from the REPL, pure red `(90,0,0)` still showed **green**.
No server, no dashboard, no logic involved → the bug is in the **LED colour byte
order**: MicroPython's `neopixel` emits GRB, but this board's LEDs expect a
different order, so R and G are swapped (blue unaffected).

**Fix:** one `color(r,g,b)` remap helper at the single pixel-write site in the
firmware; confirm the exact permutation on-device (the 1/2/3-LED arc test) then bake
it in. After that, `set_light red` and **red-on-tool-call** just work. _(Pending: the
arc-colour reading to confirm R↔G vs another permutation.)_

## 4. Hardware capability map (this exact board)

| Peripheral | Detail | Status / plan |
|---|---|---|
| **Buttons K1/K2/K3** | TCA9555 (0x20) input reg `0x01`, bits 1/2/3, **0=pressed**, ext. pull-ups, already inputs | **Wire up (Phase 0)** — press-to-talk + vol |
| **BOOT button** | GPIO0, active-low | Secondary action (Phase 0) |
| **Battery** | LiPo connector + ETA6098 charger + slide switch SW1; power-path (USB *or* battery) | **Portable now.** Battery-% = solder mod → skip |
| **RGB ring** | 7× WS2812 on GPIO38 (GRB→remap) | Fix + reactive feedback (Phase 0) |
| **Mics** | Dual-array, ES7210 4-ch, HW noise-reduction + AEC | In use; tune gain |
| **Speaker** | ES8311 + NS4150B amp (EXIO8 enable) | In use |
| **RTC** | PCF85063 | Offline alarms/clock (Phase 5) |
| **TF/SD slot** | SD_D3 via EXIO3 | Local music/audio cache (Phase 5) |
| **LCD header** | SPI: CS=3 SCLK=4 MOSI=9 MISO=8 DC=7 RST=EXIO0 BL=5 | Optional screen (Phase 5) |
| **Camera DVP** | XCLK=43 PCLK=44 VSYNC=21 HREF=1 D0-7=2,17,18,39,45,46,47,48; SCCB on main I2C; PWDN=EXIO5 | Optional vision (Phase 5) |
| **Expansion IO** | TCA9555 EXIO12-15 on header | Future sensors |

TCA9555 map: EXIO0=LCD_RST, 1=TP_RST, 2=TP_INT, 3=SD_D3, 4=RTC_INT, 5=CAM_PWDN,
6=CAM_SEL, 7=USB/UART mux, 8=amp enable, 9/10/11=K1/K2/K3, 12-15=expansion.

## 5. Phased build plan

### Phase 0 — Fixes & buttons (fast, high value, no architecture change)
- **0.1 Ring channel fix** — `color()` remap helper; verify permutation; kills the red bug.
- **0.2 Red-on-tool-call** — hold the ring red across the think→tool→speak window
  (perceptible even for sub-second tools), restore prior state after.
- **0.3 Buttons** — expose a `BTN` firmware command returning TCA9555 reg `0x01`
  (+ GPIO0); the server polls & edge-detects (board stays passive). Verify silkscreen
  order by press-test. First mapping: **K2 = talk / stop**, K1 = volume−, K3 = volume+,
  BOOT = talk (spare).

### Phase 1 — Standalone operation (the "no laptop" milestone)
- **1.1 Headless brain** — run the server as a background service (launchd/systemd),
  no browser needed; dashboard becomes optional monitoring only.
- **1.2 Button-to-talk end-to-end** — server polls the board's `BTN` command; press K2
  → server runs the existing converse turn → device speaks. Works on powerbank with
  the laptop lid closed once the server is on an always-on host.
- **1.3 Robustness** — board static DHCP lease or mDNS name; server auto-reconnect;
  clean boot-to-ready; handle weak-WiFi (current RSSI ~−75/−80) retries.

### Phase 2 — Company tool-calling (the actual goal)
- **2.1** Add an MCP layer to the server; wire the first integration (email / calendar
  / Slack — your pick). The LLM drives the tools — works on the current stack today.
- **2.2** Auth (OAuth), safety rails (spoken confirmation before sending/deleting),
  scoping and per-tool allowlists.

### Phase 3 — Deploy off the laptop
- **3.1** Move the server to a Pi / mini-PC / cloud VM; systemd service; secrets mgmt;
  identical code. Device points at the new host. Now truly laptop-independent.

### Phase 4 — OpenAI swap (optional, isolated — deliberately last)
- A *lateral* move: same features, different vendor → it earns nothing toward the goal
  and carries regression risk (tool-loop rewrite, web-search replacement, delivery-cue
  parsing). Do it only once standalone + company tools work, as one contained change.
- **4.1** Swap the LLM call to OpenAI (function calling); convert the tool schemas;
  replace web-search; keep Whisper STT + TTS (already OpenAI) and the adaptive-voice
  cue. Pick the current best OpenAI model at build time.

### Phase 5 — Hardware upgrades (roadmap / optional)
- **Wake word** — hands-free. NOTE: real wake-word (esp-sr) is ESP-IDF/C, not
  MicroPython — needs a firmware strategy decision (dual-firmware, or port). Big item.
- **LCD screen** — status, captions, now-playing, timers.
- **Camera** — "what am I looking at?" via OpenAI vision.
- **SD music library**, **RTC offline alarms**, **expansion sensors**.

## 6. Key risks & open decisions
- **Wake word vs button:** button-to-talk ships now; true wake-word likely needs
  ESP-IDF firmware (a fork in the road for the device software). Decide at Phase 5.
- **Company-tool security:** OAuth secrets, action confirmations, blast-radius limits.
- **WiFi quality:** board on a weak extender (~−75/−80 dBm) → occasional first-connect
  misses; better AP placement or a static lease helps latency/reliability.
- **First company integration:** which account first (email / calendar / Slack / internal)?

## 7. Immediate next actions (Phase 0)
1. Get the arc-colour reading → apply the ring channel fix.
2. Add button polling + press-to-talk trigger.
3. Then Phase 1 (standalone: headless service + button-to-talk).
