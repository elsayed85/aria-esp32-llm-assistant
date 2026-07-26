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
| 7 | P0.7 | USB/UART mux (default HIGH) |
| **8** | P1.0 | **Speaker amp enable** (active-HIGH) |
| **9/10/11** | P1.1/2/3 | **K1 / K2 / K3 buttons** |
| 12–15 | P1.4–7 | Broken out to expansion header (free) |

## Battery / power
- **LiPo connector** (2-pin) + **ETA6098** single-cell charger + **slide switch SW1** + power-path
  (runs from USB *or* battery; charges over USB). So it's **truly portable** — powerbank or its own LiPo.
- ⚠️ **Battery % is not readable by default** — the ADC divider exists but the 0 Ω link is unpopulated
  (and one option conflicts with the camera pin). Skip battery-level unless you solder the jumper.

## Expansion headers (present but unpopulated)
- **LCD (SPI):** CS=GPIO3, SCLK=GPIO4, MOSI=GPIO9, MISO=GPIO8, DC=GPIO7, RST=EXIO0, BL=GPIO5.
  Compatible with Waveshare 1.47"/2"/2.8"/3.5" panels. (Roadmap: status/captions screen.)
- **Camera (DVP):** XCLK=43, PCLK=44, VSYNC=21, HREF=1, D0–D7=2,17,18,39,45,46,47,48; SCCB on the
  main I²C bus; PWDN via EXIO5. Compatible with OV2640/OV5640. (Roadmap: vision.)
- **RTC:** PCF85063, I²C `0x51` (offline clock/alarms).
- **TF/SD card slot** (local audio/music cache — roadmap).

## Other I²C addresses
ES8311 `0x18` · ES7210 `0x40` · TCA9555 `0x20` · PCF85063 RTC `0x51`. Verify live with the `SCAN` command.
