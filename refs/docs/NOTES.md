# Technical Notes & References — ESP32-S3-AUDIO-Board

Everything discovered while building the voice assistant, so the project can be
continued or rebuilt. See `../../README.md` for usage.

## Board identity
- **Chip:** ESP32-S3R8 (QFN56, rev v0.2), dual-core LX7 @240MHz, **8MB octal PSRAM**, **16MB flash**.
- **MAC:** `a0:f2:62:e3:59:c0`.
- **USB:** native **USB-Serial/JTAG** (VID `0x303A`, PID `0x1001`, "USB JTAG_serial debug unit").
  `esptool` auto-resets into download mode — no BOOT button. Port on this Mac: `/dev/cu.usbmodem1101`.
- **Audio chips:** ES8311 (speaker codec/DAC, I2C `0x18`), ES7210 (4-ch mic ADC, I2C `0x40`).
- **Also on board:** TCA9555 I/O expander (`0x20`), PCF85063 RTC (`0x51`), 7× WS2812 RGB, TF-card slot, camera + LCD headers.

## Pin map
```
I2C   SDA=11  SCL=10
I2S   MCLK=12  BCLK=13  LRCLK=14  DOUT(spk)=16  DIN(mic)=15
RGB   GPIO38  (WS2812, 7 LEDs)
SD    CLK=40  CMD=42  D0=41
Amp enable = TCA9555 pin 8 (port1 bit0), active-HIGH  [I2C, NOT a GPIO]
Buttons    = TCA9555 pins 9/10/11 (10 = "Assist"), active-low inputs
```

## Firmware (MicroPython)
- Flashed **MicroPython 1.28.0, SPIRAM_OCT** build (enables the 8MB octal PSRAM).
- Download index: https://micropython.org/download/ESP32_GENERIC_S3/
- Exact bin (saved in `../firmware/`): `ESP32_GENERIC_S3-SPIRAM_OCT-20260406-v1.28.0.bin`
- Flash procedure:
  ```bash
  .venv/bin/esptool.py --chip esp32s3 --port /dev/cu.usbmodem1101 erase_flash
  .venv/bin/esptool.py --chip esp32s3 --port /dev/cu.usbmodem1101 write_flash -z 0x0 <firmware.bin>
  ```
  After flashing, the USB port re-enumerates (~2-4s) before the REPL responds.

## Toolchain (all in `../../.venv/`)
- `esptool` 4.12 — flashing. `mpremote` 1.28 — run/copy code + REPL.
- `anthropic` 0.117 — Claude API. `openai` 2.46 — Whisper STT + TTS.
- Run a script on the board:  `mpremote connect /dev/cu.usbmodem1101 run <file>.py`
- Copy a file to the board:   `mpremote connect /dev/cu.usbmodem1101 fs cp <file> :<file>`

## Audio chain — how it was built (staged, each stage gated on real output)
1. **Tone (Milestone 0):** amp-enable (TCA9555) + ES8311 init + software MCLK + I2S TX → a beep. See `../examples/tone.py`.
2. **Speak WAV (Milestone 1):** play a WAV file; fixed the clipped-tail with trailing-silence drain. See `../examples/play_wav.py`.
3. **Claude → speak (Milestone 2):** `assistant.py` + `say.sh`.
4. **WiFi streaming (Milestone 2.5):** replaced slow `mpremote fs cp` (~20s) with TCP streaming (~1.5s, plays as it arrives). See `../examples/wifi_stream.py` (playback-only precursor to `voice_server.py`).
5. **Listen (Milestone 3):** ES7210 mic capture + STT → full hands-free loop (`converse.py`).

### ES8311 (speaker) — MCLK & registers
- **Software MCLK:** `PWM(Pin(12), freq=FS*256, duty_u16=32768)` (FS=16000 → 4.096MHz). No external oscillator.
- Register init table ported from **raptor09010/Micropython-ES8311-Library**:
  https://github.com/raptor09010/Micropython-ES8311-Library  (also saved: `../drivers/es8311.py`, `../drivers/wavplayer.py`).
  NOTE: that driver hardcodes amp-enable to `Pin(9)` (author's board) — WRONG here; we drive the TCA9555 instead.
- Volume = ES8311 reg `0x32`.

### ES7210 (mics) — I2S RX & registers
- Register init **ported from ESPHome's `es7210.cpp`** (the pin map YAML doesn't contain the init; the C++ does):
  https://esphome.io/components/audio_adc/es7210/ · source: `esphome/esphome` → `components/es7210/es7210.cpp` + `es7210_const.h`
- Config used: **standard I2S (Philips), 16-bit, non-TDM**, MCLK = 4.096MHz (256×16k). The ESP-IDF example uses **TDM** — avoid, `machine.I2S` can't parse it.
- 16k @ 4.096MHz coefficient (from the driver's table): adc_div=1, doubler=1, dll=1, osr=0x20, lrck_h=1, lrck_l=0 → reg `0x02`=0xC1, `0x07`=0x20, `0x04`=0x01, `0x05`=0x00.
- **Gain:** reg nibble value; 8≈24dB (too quiet here), **12≈34.5dB (used)**, 14≈37.5dB max. Set via regs `0x43`-`0x46`.
- Non-TDM (`reg 0x12`=0x00): mic1→SDOUT1 left, mic2→right. `machine.I2S` MONO reads left; we capture STEREO and downmix.
- The full ported sequence lives in `../../voice_server.py` (`es7210_init`).
- I2S RX mechanics reference: https://github.com/miketeachman/micropython-esp32-i2s-examples

### One I2S bus, turn-based
ES8311 (DOUT=16) and ES7210 (DIN=15) share BCLK/LRCLK/MCLK. `machine.I2S` is TX **or** RX per instance, so `voice_server.py` creates a TX instance to speak and an RX instance to record, one at a time, deinit between. MCLK PWM stays on the whole time.

## WiFi streaming
- Board is a TCP server on `:8888` (`voice_server.py`). Command protocol: first line `PLAY\n` (then PCM to play) or `REC <secs>\n` (board streams mic PCM back).
- **Why WiFi not USB:** raw 16-bit PCM contains `0x03`/`0x04`, which over the USB-serial REPL trigger Ctrl-C / soft-reboot. TCP carries binary cleanly, is untethered, and the same socket brings mic audio back.
- Playback **front-buffers ~0.4s** before starting, to absorb network jitter (the board here is behind a FRITZ WiFi extender, ~200ms latency).
- First TCP connect after boot can fail with "No route to host" until ARP warms — a `ping` fixes it (the Mac scripts ping first).
- **Board IP is DHCP** (`192.168.178.117` at time of writing) — stored in `../../board.conf`; update if it changes. WiFi creds in `../../secrets.py` (2.4GHz only — ESP32-S3 has no 5GHz).

## AI services (Mac side)
- **STT:** OpenAI `whisper-1` (`transcribe.py`). Alternative local option: `brew install whisper-cpp` (free, offline, Metal-accelerated) — not used since the OpenAI key was available.
- **Brain:** Anthropic `claude-opus-4-8` (`assistant.py` / `converse.py`), system prompt forces short plain-text spoken replies.
- **TTS:** OpenAI `gpt-4o-mini-tts`, voice `nova`, `response_format="wav"` (`tts.py`), then `afconvert` → 16k mono for the board.
- **All audio is 16 kHz / 16-bit / mono PCM.**

## Reference links
- Board docs: https://docs.waveshare.com/ESP32-S3-AUDIO-Board · wiki: https://www.waveshare.com/wiki/ESP32-S3-AUDIO-Board
- Machine-readable pin map + ESPHome config: https://github.com/jensenbox/waveshare-esp32-s3-audio
- ES7210 ESPHome component: https://esphome.io/components/audio_adc/es7210/
- ES8311 MicroPython driver: https://github.com/raptor09010/Micropython-ES8311-Library
- MicroPython I2S examples: https://github.com/miketeachman/micropython-esp32-i2s-examples

## refs/ contents
- `firmware/` — the MicroPython firmware images flashed to the board.
- `drivers/` — the ES8311 MicroPython driver we based the codec init on (`es8311.py`, `wavplayer.py`).
- `examples/` — milestone/superseded scripts: `demo.py` (LED ring + I2C scan — good LED reference), `tone.py` (M0), `play_wav.py` (M1, flash-based player), `wifi_stream.py` (M2.5, playback-only WiFi precursor to `voice_server.py`).
- `docs/` — this file.
