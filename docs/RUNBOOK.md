# Runbook — operating & troubleshooting

## Start everything
1. **Board**: power on (USB-C or battery). It auto-runs `main.py` → joins WiFi → listens on `:8888`.
   Idle ring = rotating rainbow.
2. **Brain (server)** on the Mac:
   ```bash
   cd ~/iot
   nohup ./.venv/bin/python -u -m server > /tmp/aria_dashboard.log 2>&1 &
   ```
   (Use `-u` so logs flush live.) Foreground alternative: `make dash` (runs it and opens the UI).
   Optional UI: `http://127.0.0.1:8000`.
3. **Use it**:
   - **One question** — tap **K2**, wait for the **beep**, talk.
   - **Call mode** — **hold K2 ~0.7 s** (ring turns cyan): now it's hands-free, just talk and it replies
     on a loop. **Hold K2 again** to hang up. Works from the device or the dashboard orb.
   - **K1 / K3** = volume down / up (live, even mid-reply). **BOOT** = new conversation.
   - The dashboard toasts what each button just did, and shows an "In call" badge during a call.

## Deploy changes
- **Firmware** (`firmware/voice_server.py`) → device: **copy + reset**, both. Prefer `make deploy`
  (regenerates `states_gen.py`, copies `main.py` + `states_gen.py`, resets); see [FIRMWARE.md](FIRMWARE.md).
  ```bash
  make deploy            # or make rollback to undo
  ```
  Manual equivalent:
  ```bash
  ./.venv/bin/python -m py_compile firmware/voice_server.py firmware/states_gen.py
  ./.venv/bin/mpremote connect /dev/cu.usbmodem101 fs cp firmware/voice_server.py :main.py
  ./.venv/bin/mpremote connect /dev/cu.usbmodem101 fs cp firmware/states_gen.py :states_gen.py
  ./.venv/bin/mpremote connect /dev/cu.usbmodem101 reset
  ```
- **Server** (`config/*.yaml`, anything under `server/`, tools, models) → **restart** the process:
  ```bash
  pkill -f "python -m server"; sleep 1
  nohup ./.venv/bin/python -u -m server > /tmp/aria_dashboard.log 2>&1 &
  ```
- After changing a state in `server/states.py`, run `make check-states` to regenerate the firmware
  fragment (then `make deploy`). `make test` runs the whole test suite (no hardware needed) — the
  contract gate in it fails if the two ever disagree.

## Health checks
```bash
ls /dev/cu.usbmodem*                                   # is the board data-cabled?
curl -s localhost:8000/api/board/status                 # ip/rssi/uptime (via the server)
curl -s localhost:8000/ >/dev/null && echo "server up"
grep -E "\[CLAUDE\]|\[TIMING\]" /tmp/aria_dashboard.log | tail   # turn latency (needs ARIA_DEBUG=1)
```

## WiFi (the #1 source of pain)
- **Board and Mac must be on the same LAN** (`192.168.178.x`). Board IP is **`192.168.178.117`**
  (`board_ip` in `config/device.yaml`); it keeps this across the FRITZ networks (same bridged subnet).
- **The Mac's network needs internet** — the LLM/STT/TTS calls run on the Mac, not the device.
  We use **`FRITZ!Box 7530 UD_EXT`** (has internet). The base `FRITZ!Box 7530 UD` had *no* internet at
  one point, which made every turn take 45-70 s (SDK retries) — that was the "it's so slow" bug.
- Board WiFi is **2.4 GHz only**. Change it in `firmware/wifi_config.py` → cp + reset. Check signal with
  `STATUS` → `rssi` (−67 good, −85+ weak/unreliable).

## Troubleshooting

**"(didn't catch that)" / bad transcription**
- Root cause was the **quiet mic** + **no timing cue**. Fixes are in place: a **"go" beep** (talk
  *after* it), capture-from-first-word, and **digital normalization** before Whisper. If it recurs:
  raise `es7210_init(...)` gain (max ~14) and/or re-check normalization in `server/audio/stt.py`.
  Diagnose by recording and playing back:
  ```bash
  ./.venv/bin/python -c "
  from server.config import cfg
  from server.device import BoardClient, BoardRecorder
  b = BoardClient(cfg.device.board_ip, cfg.device.board_port, cfg.device.fs)
  print(BoardRecorder(b).record_fixed(4, '/tmp/m.wav'))"      # 4 s, no endpointing
  ```
  Then play it back (`POST /api/play_audio`, or any player) and check RMS/peak — peak should be a
  healthy fraction of full-scale, not ~7%.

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
- The server (`python -m server`) is long-running — you must **restart** it
  (`pkill -f "python -m server"` then relaunch). This also applies to `config/*.yaml` edits.

## Files you touch while operating it
The full layout is the tree in the [top-level README](../README.md#project-structure) (one copy,
not repeated here). These are the ones that matter on a bad evening:

| File | Role |
|---|---|
| `config/device.yaml` | board ip/port, audio `fs`/`hold_ms`, firmware wifi/backoff — **the IP lives here** |
| `config/server.yaml` | models, the single `home` identity, timing knobs, voice lines, `debug` |
| `prompts/system.txt` | the LLM system prompt |
| `.env` | ANTHROPIC / OPENAI / GOOGLE API keys |
| `firmware/wifi_config.py` | board WiFi credentials (deployed to the board, gitignored) |
| `firmware/voice_server.py` | device firmware (deployed as `:main.py`) |
| `firmware/states_gen.py` | generated ring contract (`make check-states`) — deploy alongside `main.py` |
| `aria.db` | SQLite state: pending timers/alarms (re-armed on restart) + long-term memories. Gitignored; delete to clear everything. |
| `/tmp/aria_dashboard.log` | the server log, if you launched it with the `nohup` line above |

## Known cleanup / next
- Debug prints are behind `ARIA_DEBUG=1` (off by default); sentence-streaming TTS landed; alerts
  persist to `aria.db`; the conversation is bounded to the last N turns (`models.history_turns`).
- Next speed win: true streamed TTS (feed OpenAI PCM to one persistent board `PLAY`) to drop the
  ~0.4 s inter-clip gap entirely; consider mDNS/static lease for the board.
- Roadmap (screen, camera, wake word, company tools, off-laptop deploy): see [../MASTERPLAN.md](../MASTERPLAN.md).
