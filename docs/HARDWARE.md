# Hardware — Waveshare ESP32-S3-AUDIO-Board

## Chip & memory
- **ESP32-S3R8** (Xtensa LX7 dual-core, up to 240 MHz), **8 MB octal PSRAM** (enabled),
  **16 MB flash**. WiFi **2.4 GHz only** (b/g/n) + BT5 LE.
- MAC: `a0:f2:62:e3:59:c0`. Runs **MicroPython 1.28.0** (SPIRAM_OCT build) — we flashed it.
- Native **USB-Serial/JTAG** (VID `0x303A` PID `0x1001`) → esptool/mpremote auto-reset, no BOOT-button
  needed for flashing. Serial port on macOS: **`/dev/cu.usbmodem101`** (re-enumerates a few seconds
  after any reset; the trailing digits can change, check `ls /dev/cu.usbmodem*`).

## Audio
- **ES8311** — mono DAC / codec (speaker out). I2C `0x18`.
- **ES7210** — 4-channel ADC (the **dual-mic array**; board advertises HW noise-reduction + echo
  cancellation). I2C `0x40`. We run it stereo (2 mics), gain register **14** (higher = louder;
  the mic is quiet so we also normalize digitally on the server).
- ⚠️ **There is a third wired channel we don't read.** The schematic feeds `ADC_MIC3_P/N` from the
  **PA output** into the ES7210 — a hardware **echo reference**, which is what the advertised echo
  cancellation is actually built on. Reaching it needs a **4-channel TDM** read, and MicroPython's
  `machine.I2S` only offers `MONO`/`STEREO`, so it is **unreachable from MicroPython** — see
  `docs/ESP-IDF-ASSESSMENT.md`.
- **NS4150B** speaker amp — **enabled via the TCA9555 expander pin EXIO8** (active-HIGH), not a GPIO.
- **Software MCLK**: `PWM(Pin(12), freq=16000*256)` runs continuously. Both codecs share **one I2S bus**
  → the board is **half-duplex** (record OR play, never both at once).

### Audio pins (I2S / I2C)
| Signal | GPIO |
|---|---|
| I2C SDA / SCL | 11 / 10 |
| I2S MCLK (PWM) | 12 |
| I2S BCLK | 13 |
| I2S LRCLK (WS) | 14 |
| I2S DIN (mic in) | 15 |
| I2S DOUT (spk out) | 16 |

## RGB ring
- **7× WS2812** on **GPIO38**.
- ⚠️ **Channel order is swapped** vs MicroPython's `neopixel` default: logical **red and green are
  reversed** (blue is fine). The firmware fixes this in one helper `_px(r,g,b) -> (g,r,b)` used at
  every write, so the rest of the code uses natural `(r,g,b)`. (This was the root cause of the long
  "red shows as green" saga — it was never a logic/deploy bug.)

## Buttons
Physical buttons **K1/K2/K3** are on the **TCA9555 I²C expander** (not GPIO); **BOOT** is GPIO0.
Read TCA9555 **input register `0x01`** (port 1), **active-LOW** (`0` = pressed), external 10 kΩ pull-ups.

| Button | Where | Bit / pin | Our function |
|---|---|---|---|
| **K1** | TCA9555 EXIO9 = P1.1 | reg `0x01` bit 1 (`0x02`) | Volume **down** |
| **K2** | TCA9555 EXIO10 = P1.2 | reg `0x01` bit 2 (`0x04`) | **Talk** (press = start; press again = stop / barge-in) |
| **K3** | TCA9555 EXIO11 = P1.3 | reg `0x01` bit 3 (`0x08`) | Volume **up** |
| **BOOT** | GPIO0 | direct, active-low | **New conversation** (clears memory) |
| **RESET** | EN / CHIP_PU | — | Hardware chip reset (not readable/programmable) |

The amp-enable init already sets P1.1–P1.3 as inputs, so the button register is readable with no
extra config. K1/K3 (volume) are handled entirely **on-board in real time** (even while it's speaking);
K2/BOOT are latched and fetched by the server (`BTNGET`).

## TCA9555 I/O expander (I²C `0x20`) — full map
Port 0 = input reg `0x00` / output `0x02` / config `0x06`. Port 1 = input `0x01` / output `0x03` / config `0x07`.

| EXIO | Port.bit | Function |
|---|---|---|
| 0 | P0.0 | LCD reset |
| 1 | P0.1 | Touch-panel reset |
| 2 | P0.2 | Touch-panel INT |
| 3 | P0.3 | SD card D3 (drive high to enable card) |
| 4 | P0.4 | RTC INT (PCF85063) |
| 5 | P0.5 | Camera power-down |
| 6 | P0.6 | Camera pin-mux select |
| 7 | P0.7 | ⚠️ USB/UART mux (default HIGH) — **locked in firmware, see below** |
| **8** | P1.0 | **Speaker amp enable** (active-HIGH) |
| **9/10/11** | P1.1/2/3 | **K1 / K2 / K3 buttons** |
| 12–15 | P1.4–7 | Broken out to expansion header (free) |

All 16 pins are readable/writable over the wire (`EXIO` / `EXIOSET` / `EXIOMODE`) **except pin 7**,
which the firmware refuses. Per the schematic notes: EXIO7 defaults HIGH; driving it **LOW disables
GPIO19/20's USB function** — that's the native USB-Serial/JTAG port, our *only* firmware deploy
path — and then requires entering download mode manually before every flash. Setting it HIGH
disables GPIO43/44's UART instead. One typo on a generic write command would cost the cable, so
it's the single blacklisted pin.

Three caveats on the pins that *are* writable:
- Clearing **EXIO8** mutes the speaker until the amp is re-initialised.
- Switching a **button pin (9–11)** to an output and driving it **HIGH while pressed** puts the
  expander in contention with the switch. Driving it **LOW** is safe (the switch is open), and is
  in fact a handy way to simulate a press — that's how the button-nudge path was verified without a
  finger.
- ⚠️ **`EXIOMODE <pin> out` applies whatever is already in the output register**, which is `0`
  after reset. So switching a pin to output can drive it low *immediately*, before you set a level.
  `EXIOSET` avoids this by writing the level first and the direction second; if you use `EXIOMODE`
  on its own, expect the pin to take the register's current value.

Both are recoverable; neither is stopped for you.

## Battery / power
- **LiPo connector** (2-pin) + **ETA6098** single-cell charger + **slide switch SW1** + power-path
  (runs from USB *or* battery; charges over USB). So it's **truly portable** — powerbank or its own LiPo.
- ⚠️ **Battery % is not readable by default.** The net is `BAT_ADC` on **GPIO1**, through a resistor
  divider whose **0 Ω link is unpopulated**. The schematic note is explicit: measurement is disabled
  by default, you must solder the 0 Ω, **and the camera then becomes unusable** — GPIO1 is also
  `CAM_HREF`. (The official demo's `BAT_Driver.h` says `BAT_ADC_PIN 8`; that header is shared across
  Waveshare boards and is **wrong for this one** — trust the schematic.) The official driver scales
  the reading by **×3.0**, so calibrate against a multimeter rather than assuming the ratio.
- `machine.ADC` with `read_uv()`/`atten` is present in the flashed build, so the software side is
  ready the moment the link is soldered.

## Expansion headers (present but unpopulated)
- **LCD:** CS=GPIO3, SCLK=GPIO4, MOSI=GPIO9, MISO=GPIO8, DC=GPIO7, RST=EXIO0, BL=GPIO5.
  Compatible with Waveshare 1.47"/2"/2.8"/3.5" panels. (Roadmap: status/captions screen.)
  ⚠️ The header is **dual-mode**: the schematic carries both plain SPI (`LCD_MOSI`/`LCD_MISO`) and
  **QSPI** (`LCD_SDA0`–`LCD_SDA3`) nets, which is why the official ESP-IDF example lists different
  pins (SCLK=5, MOSI=1, DC=3, CS=6) — that's the other mode/variant, not a contradiction. Check
  which one your panel needs before wiring, and note GPIO1 collides with `BAT_ADC` above.
- **Camera (DVP):** XCLK=43, PCLK=44, VSYNC=21, HREF=1, D0–D7=2,17,18,39,45,46,47,48; SCCB on the
  main I²C bus; PWDN via EXIO5. Compatible with OV2640/OV5640. (Roadmap: vision.)
- **RTC:** PCF85063, I²C `0x51` (offline clock/alarms).
- **TF/SD card slot** (local audio/music cache — roadmap).

## Other I²C addresses
ES8311 `0x18` · ES7210 `0x40` · TCA9555 `0x20` · PCF85063 RTC `0x51`. Verify live with the `SCAN` command.

## RTC — PCF85063 (I²C `0x51`)
Not just a clock: it has **alarm** registers (`0x0B`–`0x0F`) and a countdown timer, with its
interrupt wired to **EXIO4**. The firmware sets the time (`RTCSET`) and arms alarms (`ALARM`), which
is what lets a reminder **ring with the Mac switched off** — see `docs/FIRMWARE.md`. Bit 7 of each
alarm register is `AEN_x` ("ignore this field"), so an alarm can match hour+minute daily or be
pinned to a day of the month. The server pins the day, because a daily alarm nobody clears rings
again 24 h later.

The board has **no coin cell** — the RTC is powered by USB/LiPo like everything else, so the clock
survives a reset but not a full power-down. The server re-syncs it from the Mac on startup.

## What's still untapped
Verified present in the flashed MicroPython build and currently unused: `machine.SDCard` (the **TF
slot** is populated — SDMMC 1-bit on CLK=40/CMD=42/D0=41, card enabled by driving **EXIO3** high),
`deepsleep`/`lightsleep` with `wake_on_ext0/ext1`, `machine.freq`, `espnow`, `esp32.Partition`, and
`TouchPad`/`PCNT`. The camera (DVP) and LCD headers need hardware. The three capabilities that are
**blocked by MicroPython rather than by wiring** — 4-channel AEC, full duplex, on-device wake word —
are assessed in `docs/ESP-IDF-ASSESSMENT.md`.
