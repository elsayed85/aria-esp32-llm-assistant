# Runbook — operating & troubleshooting

## Start everything
1. **Board**: power on (USB-C or battery). It auto-runs `main.py` → joins WiFi → listens on `:8888`.
   Idle ring = rotating rainbow.
2. **Brain (server)** on the Mac:
   ```bash
   cd /Users/you/iot
   nohup ./.venv/bin/python -u dashboard.py > /tmp/aria_dashboard.log 2>&1 &
   ```
   (Use `-u` so logs flush live.) Optional UI: `http://127.0.0.1:8000`.
3. **Use it**:
   - **One question** — tap **K2**, wait for the **beep**, talk.
   - **Call mode** — **hold K2 ~0.7 s** (ring turns cyan): now it's hands-free, just talk and it replies
     on a loop. **Hold K2 again** to hang up. Works from the device or the dashboard orb.
   - **K1 / K3** = volume down / up (live, even mid-reply). **BOOT** = new conversation.
   - The dashboard toasts what each button just did, and shows an "In call" badge during a call.

## Deploy changes
- **Firmware** (`voice_server.py`) → device: **cp + reset**, both (see [FIRMWARE.md](FIRMWARE.md)).
  ```bash
  ./.venv/bin/python -m py_compile voice_server.py
  ./.venv/bin/mpremote connect /dev/cu.usbmodem101 fs cp voice_server.py :main.py
  ./.venv/bin/mpremote connect /dev/cu.usbmodem101 reset
  ```
- **Server** (`dashboard.py`, tools, models) → **restart** the process:
  ```bash
  pkill -f dashboard.py; sleep 1
  nohup ./.venv/bin/python -u dashboard.py > /tmp/aria_dashboard.log 2>&1 &
  ```

## Health checks
```bash
ls /dev/cu.usbmodem*                                   # is the board data-cabled?
./.venv/bin/python -c "import boardctl,json; print(json.loads(boardctl.cmd('STATUS')))"   # ip/rssi/uptime
curl -s localhost:8000/ >/dev/null && echo "server up"
grep -E "\[CLAUDE\]|\[TIMING\]" /tmp/aria_dashboard.log | tail   # turn latency (needs ARIA_DEBUG=1)
```

## WiFi (the #1 source of pain)
- **Board and Mac must be on the same LAN** (`192.168.178.x`). Board IP is **`192.168.178.117`**
  (in `board.conf`); it keeps this across the FRITZ networks (same bridged subnet).
- **The Mac's network needs internet** — the LLM/STT/TTS calls run on the Mac, not the device.
  We use **`FRITZ!Box 7530 UD_EXT`** (has internet). The base `FRITZ!Box 7530 UD` had *no* internet at
  one point, which made every turn take 45-70 s (SDK retries) — that was the "it's so slow" bug.
- Board WiFi is **2.4 GHz only**. Change it in `wifi_config.py` → cp + reset. Check signal with
  `STATUS` → `rssi` (−67 good, −85+ weak/unreliable).

## Troubleshooting

**"(didn't catch that)" / bad transcription**
- Root cause was the **quiet mic** + **no timing cue**. Fixes are in place: a **"go" beep** (talk
  *after* it), capture-from-first-word, and **digital normalization** before Whisper. If it recurs:
  raise `es7210_init(...)` gain (max ~14) and/or re-check normalization in `_transcribe`. Diagnose by
  recording + playing back: `boardctl.rec_wav(4,'/tmp/m.wav')` then analyze RMS/peak — peak should be
  a healthy fraction of full-scale, not ~7%.

**Turns are very slow (30-70 s)**
- Almost always **the Mac has no/poor internet** (API retries). Check the Mac's WiFi has internet.
  A healthy turn ≈ LLM 2-5 s + TTS 1-3 s + playback (= the reply's spoken length). The LLM/STT/TTS
  clients now use a short timeout + one retry, so a truly dead uplink **fails in seconds** and Aria
  **says** "I can't reach the network right now" rather than hanging silently. `speak_text` (Gemini
  TTS) alone can take ~26 s — reserve it for non-English.
- Set `ARIA_DEBUG=1` before launching to print `[CLAUDE]`/`[TIMING]` per-turn timing to the log.

**Board unreachable (`Network is unreachable` / timeouts)**
- Mac and board on **different networks** → put the Mac back on the FRITZ LAN.
- Board **wedged** on a dropped connection (rare; the firmware now bounds this with an 8 s socket
  timeout). Recover: `./.venv/bin/mpremote connect /dev/cu.usbmodem101 reset`.
- **Contention**: the board is **single-connection**. Don't run overlapping probes while the dashboard
  is polling — you'll get timeouts. Keep board access **sequential**.

**Ring wrong colour**
- The LEDs are **R/G-swapped**; the firmware corrects this in `_px`. If colours look off after an
  edit, make sure every LED write goes through `_px`.

**Deploy "did nothing"**
- `mpremote fs cp` says "Up to date" → flash matches, but the **running** code is stale until you
  **reset**. Always cp **and** reset. And you need a **USB data cable** (not just power).

**Server changes not taking effect**
- `dashboard.py` is long-running — you must **restart** it (`pkill -f dashboard.py` then relaunch).

## Files
| File | Role |
|---|---|
| `voice_server.py` | device firmware (deployed as `:main.py`) |
| `dashboard.py` | the brain (FastAPI server) + `dashboard.html` UI |
| `boardctl.py` | serialized TCP client to the board |
| `gemini_ears.py` / `gemini_tts.py` | Gemini STT (orb/call) / multilingual TTS |
| `agent_tools.py` | keyless tools (weather/time/holidays/trains) |
| `wifi_config.py` | board WiFi credentials (deployed to board) |
| `board.conf` | board IP/port for `boardctl` |
| `.env` | ANTHROPIC / OPENAI / GOOGLE API keys |
| `docs/` | this documentation · `MASTERPLAN.md` = roadmap |

## Known cleanup / next
- Debug prints are now behind `ARIA_DEBUG=1` (off by default); dead code (`_button_volume`,
  `_current_mood`) removed; sentence-streaming TTS landed; alerts persist to `alerts.json`.
- Next speed win: true streamed TTS (feed OpenAI PCM to one persistent board `PLAY`) to drop the
  ~0.4 s inter-clip gap entirely; consider mDNS/static lease for the board.
- Roadmap (screen, camera, wake word, company tools, off-laptop deploy): see [../MASTERPLAN.md](../MASTERPLAN.md).
