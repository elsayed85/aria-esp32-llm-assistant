# Voice + control server for the ESP32-S3-AUDIO-Board (MicroPython).
# One WiFi TCP socket on :8888, turn-based, connection-per-command:
#   "PLAY\n" + PCM       -> speak it              (ES8311 TX, DOUT=16)
#   "REC <secs> [beep]\n" -> stream mic PCM back   (ES7210 RX, DIN=15, stereo)
#                           beep defaults 1; "REC <secs> 0" skips the 'go' beep (call mode)
#   "LED r g b\n"        -> set RGB ring (momentary)-> "OK"
#   "LED off\n"          -> ring off (momentary)    -> "OK"
#   "MOOD r g b\n"       -> hold a solid colour     -> "OK"   (survives the idle anim)
#   "MOODOFF\n"          -> resume rainbow          -> "OK"
#   "BRIGHT <0-100>\n"   -> global ring brightness  -> "OK"
#   "TONE <hz> <ms>\n"   -> beep                    -> "OK"
#   "VOL <0-100>\n"      -> speaker volume          -> "OK"
#   "GAIN <0-14>\n"      -> mic gain step           -> "OK"
#   "STATUS\n"           -> {ip,rssi,freemem,uptime_ms}
#   "SCAN\n"             -> ["0x18", ...] I2C scan
#   "RTC\n"              -> {time,date} from PCF85063
#   "BTN\n"              -> {k1,k2,k3,boot} button states (1 = pressed)
#   "BTNGET\n"           -> {btn:"k2"|"call"|"boot"|null} newest latched press, then clears it
#                           (k2 = tap talk; call = K2 held ~0.7s = start/stop a call; boot = new convo)
#   "STATE <name>\n"     -> ring state: idle/thinking/tool/connecting/ready/success/error/disconnecting/off
#   "PIX <hex>\n"        -> paint the ring per-pixel, 6 hex chars (rrggbb) per LED -> "OK"
#   "PIXOFF\n"           -> release the ring back to mood/state animations   -> "OK"
#   "TIMER <secs>\n"     -> count a pending timer down on the idle ring       -> "OK"
#                           (0 clears it; one LED per remaining minute, max 7)
#   "EXIO [pin]\n"       -> read the TCA9555: all 16 pins, or one            -> JSON
#   "EXIOSET <pin> <0|1>\n" -> drive an expander pin (switches it to output) -> "OK"
#   "EXIOMODE <pin> <in|out>\n" -> set an expander pin's direction           -> "OK"
#   "RTCSET <YYYY-MM-DD> <HH:MM:SS>\n" -> write the PCF85063 clock           -> "OK"
#   "ALARM <HH:MM> [day]\n" -> arm an on-board alarm (fires with the Mac off)   -> "OK"
#                           daily, or only on `day` of the month if given
#   "ALARMOFF\n"         -> disarm it                                        -> "OK"
#   "ALARMGET\n"         -> {armed,fired} and clears `fired`                 -> JSON
#   "PUSH <name> <len> [sha256]\n" + bytes -> write a file (over-the-air deploy) -> JSON
#   "REBOOT\n"           -> reply, then reset ~300ms later                   -> "OK"
# MCLK (GPIO12) runs continuously; both codecs share one I2S bus (turn-based).
#
# The board also *pushes*: the instant a button latches it opens a connection to the server on
# :8889 and says "ask me now", so a press isn't waiting on the next poll. See nudge_server().
#
# Every command above except PLAY/REC/PUSH is dispatched by handle_line(), which returns the
# reply as a string and never touches the socket — so the BLE fallback channel (further down)
# can serve the identical control surface when WiFi is gone.
import esp32
import gc
import json
import machine
import math
import network
import os
import socket
import struct
import time
import neopixel
from machine import Pin, I2C, I2S, PWM

try:
    import wifi_config
    SSID, PASSWORD = wifi_config.SSID, wifi_config.PASSWORD
except Exception as e:
    print("NO_WIFI_CONFIG:", e)
    raise

I2C_SCL, I2C_SDA = 10, 11
MCLK_PIN, BCLK_PIN, LRCLK_PIN = 12, 13, 14
DOUT_PIN, DIN_PIN = 16, 15
LED_PIN, NUM_LEDS = 38, 7
TCA9555_ADDR, ES8311_ADDR, ES7210_ADDR, PCF85063_ADDR = 0x20, 0x18, 0x40, 0x51
FS = 16000
PORT = 8888
PREBUFFER_BYTES = int(FS * 2 * 0.4)

# ---- TCA9555 I/O expander (generic access) ----
# Port 0 = pins 0-7, port 1 = pins 8-15. Three register pairs, indexed by port.
TCA_IN = (0x00, 0x01)      # input  (reads the pin, whatever drives it)
TCA_OUT = (0x02, 0x03)     # output latch
TCA_CFG = (0x06, 0x07)     # direction: 1 = input, 0 = output
# EXIO7 is the USB/UART mux and it must stay HIGH. Driving it low disables the native
# USB-Serial/JTAG port, which is the ONLY way firmware gets onto this board (there is no
# bootloader over WiFi), and per the schematic note it then also forces a manual entry into
# download mode before every flash. A generic write command that could do that by typo is a
# trap, so this one pin is refused. Everything else is allowed on purpose:
#   EXIO8   = speaker amp enable — clearing it mutes the speaker until the next amp init
#   EXIO9-11 = the K1/K2/K3 buttons — switching one to an output fights the switch's pull-up
#   EXIO0-6 = LCD/touch reset, SD D3, RTC INT, camera power-down and mux
#   EXIO12-15 = unused, broken out to the expansion header — the free ones
EXIO_LOCKED = (7,)

# ---- PCF85063 RTC registers ----
RTC_CTRL_1, RTC_CTRL_2 = 0x00, 0x01
RTC_SECOND = 0x04                  # 0x04-0x0A: sec, min, hour, day, weekday, month, year
RTC_SECOND_ALARM = 0x0B            # 0x0B-0x0F: sec, min, hour, day, weekday
CTRL_1_STOP = 0x20                 # 1 = clock stopped (set it while writing the time)
CTRL_2_AIE, CTRL_2_AF = 0x80, 0x40  # alarm interrupt enable / alarm flag
ALARM_OFF = 0x80                   # AEN_x: bit 7 set = ignore this field when matching

# ---- over-the-air file push ----
PUSH_MAX = 128 * 1024              # a .py file, not a filesystem image
PUSH_CHUNK = 1024

# ---- button nudge (press -> tell the server immediately) ----
# The server polls BTNGET on a back-off, up to ~1.2s when idle, so a press could sit latched for
# over a second before anything happened — the single biggest chunk of "why is it slow to react".
# Now the board opens a connection the instant a button latches and says "ask me now".
#
# The nudge deliberately carries NO payload. The latch on this board stays the single source of
# truth and BTNGET stays the only reader, so a nudge cannot double-fire a press, cannot get out of
# order with the poll, and cannot desynchronise the call's swallow logic. Lose one and the normal
# poll still finds the press a second later: strictly an improvement, no new failure mode.
NUDGE_PORT = 8889
NUDGE_TIMEOUT = 0.4               # a LAN connect; not worth blocking the 40ms loop for longer
NUDGE_BACKOFF_MS = 10000          # after a failure, stop trying for a while (no server there)
_peer = None                      # the server's IP, learned from whoever last talked to us
_nudge_blocked_until = 0


def nudge_server():
    """Tell the server a press is waiting. Best-effort and quick; never raises."""
    global _nudge_blocked_until
    if _peer is None:
        return False              # nobody has talked to us yet, so we don't know where to knock
    if time.ticks_diff(_nudge_blocked_until, time.ticks_ms()) > 0:
        return False              # a recent attempt failed; don't stall the loop again yet
    s = None
    try:
        s = socket.socket()
        s.settimeout(NUDGE_TIMEOUT)
        s.connect((_peer, NUDGE_PORT))
        s.send(b"btn\n")
        return True
    except Exception as e:
        print("nudge failed:", e)
        _nudge_blocked_until = time.ticks_add(time.ticks_ms(), NUDGE_BACKOFF_MS)
        return False
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

# ---- resilience config (mirrors config/device.yaml on the server side) ----
WIFI_CONNECT_TIMEOUT_MS = 20000   # per WiFi connect attempt before retrying
WIFI_BACKOFF_START_MS = 1000      # first retry wait; doubles up to the cap
WIFI_BACKOFF_MAX_MS = 30000
WDT_TIMEOUT_S = 30                # hardware watchdog: auto-reboot a wedged board. ON now, as
                                  # a precaution rather than a fix: machine.I2S.readinto()
                                  # blocks with NO timeout, so a stalled mic would hang the
                                  # serve loop forever — lwIP would keep answering pings while
                                  # TCP went dead, with nothing printed and no REPL to inspect.
                                  # Safe against false fires: it is fed in the idle loop (~40ms),
                                  # in the WiFi retry waits (~250ms) and in the play/record chunk
                                  # loops, the long thinking/TTS pauses happen on the server not
                                  # here, and it is armed only after WiFi is up so the one-off
                                  # codec init can't trip it.
HEARTBEAT_MS = 60000              # one console line a minute: the last one before silence is
                                  # how you find out *when* a wedge happened.

wdt = None


def _feed_wdt():
    if wdt is not None:
        wdt.feed()


# Ring colours / auto-revert / valid state names are generated from the server's state
# contract (server/state.py -> firmware/states_gen.py, via `make check-states`). If the
# generated file isn't on the board the ring degrades to the idle rainbow, never crashes.
try:
    from states_gen import STATE_RGB, BOARD_STATES, REVERT_MS
except Exception as _e:
    print("states_gen missing, ring degraded to rainbow:", _e)
    STATE_RGB, BOARD_STATES, REVERT_MS = {}, (), {}

ES8311_INIT = [
    (0x00, 0x80), (0x01, 0x3F), (0x02, 0x00), (0x03, 0x10), (0x04, 0x10),
    (0x05, 0x00), (0x06, 0x03), (0x07, 0x00), (0x08, 0xFF), (0x09, 0x0C),
    (0x0A, 0x4C), (0x0B, 0x00), (0x0C, 0x00), (0x0D, 0x01), (0x0E, 0x02),
    (0x0F, 0x00), (0x10, 0x1F), (0x11, 0x7F), (0x12, 0x00), (0x13, 0x10),
    (0x14, 0x1A), (0x15, 0x40), (0x16, 0x24), (0x17, 0xBF), (0x18, 0x00),
    (0x19, 0x00), (0x1A, 0x00), (0x1B, 0x0A), (0x1C, 0x6A),
    (0x32, 0x9F), (0x37, 0x08), (0x44, 0x50),
]

i2c = I2C(0, scl=Pin(I2C_SCL), sda=Pin(I2C_SDA), freq=400_000)
np = neopixel.NeoPixel(Pin(LED_PIN), NUM_LEDS)
boot_btn = Pin(0, Pin.IN)   # BOOT button = GPIO0, active-low (external pull-up)


def _px(r, g, b):
    # This board's addressable LEDs use a channel order swapped vs MicroPython's GRB
    # default, so logical red and green come out reversed. Swap r<->g on every write
    # so the rest of the code can speak natural (r, g, b).
    return (g, r, b)


def set_leds(r, g, b):
    for i in range(NUM_LEDS):
        np[i] = _px(r, g, b)
    np.write()


# Persistent mood colour + global brightness (MOOD / MOODOFF / BRIGHT commands).
# When `mood` is set the idle loop holds that solid colour instead of the rainbow;
# `bright` scales every ring output (idle rainbow, speak/listen gradients, mood).
mood = None
bright = 1.0
vol = 70

# An explicit per-pixel frame (PIX): a list of up to NUM_LEDS (r,g,b) tuples, or None.
# More specific than a mood colour, so it wins while the board is idle. It deliberately does
# NOT fight the reactive gradients during PLAY/REC — those own the ring while audio flows, and
# the server couldn't send a frame mid-stream anyway (one connection, half-duplex).
pix = None

# Deferred reset (REBOOT): the idle loop resets once this deadline passes, so the reply has
# already gone out and the socket is closed. Works the same over BLE, which matters — a
# reboot you can trigger when WiFi is wedged is the whole point of the fallback channel.
_reboot_at = None

# The on-board alarm: (hour, minute) while armed, and a latch the server can collect later.
# The point of arming the RTC rather than keeping a timer here is that the alarm survives with
# the Mac switched off, and would survive deep sleep.
alarm_at = None
_alarm_fired = False
_alarm_check = 0                   # ticks_ms of the last AF poll (once a second is plenty)

# Boot-time facts worth reporting: a watchdog reboot and a yanked cable are indistinguishable
# in the logs today, which is exactly the question you ask when the board went quiet.
_RESET_CAUSE = machine.reset_cause()
_RESET_NAMES = {1: "power-on", 2: "hard", 3: "watchdog", 4: "deepsleep", 5: "soft"}
try:
    _DEV_ID = "".join("%02x" % b for b in machine.unique_id())
except Exception:
    _DEV_ID = None
_joined = {}                       # which radio we actually associated with (see _strongest_bssid)
_rejoins = 0                       # WiFi reconnects since boot


def apply_mood():
    if mood is not None:
        set_leds(int(mood[0] * bright), int(mood[1] * bright), int(mood[2] * bright))


def set_vol(v):
    global vol
    vol = max(0, min(100, v))
    i2c.writeto_mem(ES8311_ADDR, 0x32, bytes([int(255 * vol / 100)]))


def _scan_vol(prev):
    # live volume via K1 (down) / K3 (up), edge-detected; used during playback so the
    # user can adjust the current voice. prev: 0 none / 1 k1 / 3 k3.
    p1 = i2c.readfrom_mem(TCA9555_ADDR, 0x01, 1)[0]
    k1 = not (p1 & 0x02); k3 = not (p1 & 0x08)
    if k1 and prev != 1:
        set_vol(vol - 10); return 1
    if k3 and prev != 3:
        set_vol(vol + 10); return 3
    if not k1 and not k3:
        return 0
    return prev


def enable_amp():
    i2c.writeto_mem(TCA9555_ADDR, 0x03, b"\x01")
    i2c.writeto_mem(TCA9555_ADDR, 0x07, b"\xFE")


def es8311_init(vol=70):
    for reg, val in ES8311_INIT:
        i2c.writeto_mem(ES8311_ADDR, reg, bytes([val]))
        time.sleep_ms(3)
    i2c.writeto_mem(ES8311_ADDR, 0x32, bytes([int(255 * vol / 100)]))


def _e7w(reg, val):
    i2c.writeto_mem(ES7210_ADDR, reg, bytes([val]))


def _e7r(reg):
    return i2c.readfrom_mem(ES7210_ADDR, reg, 1)[0]


def _e7u(reg, mask, data):
    v = _e7r(reg)
    _e7w(reg, (v & (~mask & 0xFF)) | (mask & data))


def es7210_set_gain(g):
    for i in range(4):
        _e7u(0x43 + i, 0x10, 0x10)
        _e7u(0x43 + i, 0x0F, g)


def es7210_init(gain_reg=12):   # gain STEP (reg 0x43-0x46, 4-bit), not dB: 12 ~= 34.5 dB
    _e7w(0x00, 0xFF); _e7w(0x00, 0x32); _e7w(0x01, 0x3F)
    _e7w(0x09, 0x30); _e7w(0x0A, 0x30)
    _e7w(0x23, 0x2A); _e7w(0x22, 0x0A); _e7w(0x20, 0x0A); _e7w(0x21, 0x2A)
    _e7u(0x08, 0x01, 0x00)
    _e7w(0x40, 0xC3); _e7w(0x41, 0x70); _e7w(0x42, 0x70)
    _e7w(0x11, 0x60); _e7w(0x12, 0x00)
    regv = (_e7r(0x02) & 0x00) | 0x01 | (0x01 << 6) | (0x01 << 7)
    _e7w(0x02, regv); _e7w(0x07, 0x20); _e7w(0x04, 0x01); _e7w(0x05, 0x00)
    for i in range(4):
        _e7u(0x43 + i, 0x10, 0x00)
    _e7w(0x4B, 0xFF); _e7w(0x4C, 0xFF)
    for reg, pwr in ((0x43, 0x4B), (0x44, 0x4B), (0x45, 0x4C), (0x46, 0x4C)):
        _e7u(0x01, 0x0B, 0x00); _e7w(pwr, 0x00)
        _e7u(reg, 0x10, 0x10); _e7u(reg, 0x0F, gain_reg)
    _e7w(0x47, 0x08); _e7w(0x48, 0x08); _e7w(0x49, 0x08); _e7w(0x4A, 0x08)
    _e7w(0x06, 0x04); _e7w(0x4B, 0x0F); _e7w(0x4C, 0x0F)
    _e7w(0x00, 0x71); _e7w(0x00, 0x41)


# ---- init once ----
mclk = PWM(Pin(MCLK_PIN), freq=FS * 256, duty_u16=32768)
enable_amp()
es8311_init(70)
es7210_init(14)   # step 14 = the top of the documented GAIN range (see the protocol
#                   header above), not the 12 default: the array mics are far-field and
#                   run quiet. The server still normalizes the level again before STT.
set_leds(0, 0, 0)
silence = bytearray(4096)
BOOT_MS = time.ticks_ms()


def send_all(conn, data):
    mv = memoryview(data)
    while mv:
        mv = mv[conn.send(mv):]


MIN_REPLY = 80          # bytes; see reply()


def reply(conn, s):
    """Send one control reply, padded to at least MIN_REPLY bytes.

    The padding is a workaround for a measured property of this network, not part of the
    protocol: replies shorter than ~50 bytes were silently dropped between the board and the
    Mac, while longer ones always arrived. What the evidence showed, in order:

      * the board's own send reported success every time ("send returned 25 of 25"), finished
        in 2 ms and closed the socket — while the caller waited out its timeout and got
        nothing;
      * a minimal echo server run OUTSIDE this firmware reproduced it exactly: 61, 81 and 201
        byte replies arrived, 21 and 41 byte ones did not;
      * ICMP at the same sizes had 0% loss, so the radio is not dropping frames at random;
      * TCP_NODELAY on the accepted socket changed nothing;
      * padding short replies to 64 bytes made every previously-dead command answer, 6/6.

    So STATUS (79 bytes) always worked while BTNGET (25) and every "OK" (2) never did — which
    is exactly what made the buttons, the ring and the timer panel look broken while telemetry
    seemed fine. Callers strip the line and json.loads ignores trailing space, so nothing above
    this function can tell.
    """
    if len(s) < MIN_REPLY:
        s += " " * (MIN_REPLY - len(s))
    send_all(conn, (s + "\n").encode())


# --- Sound-reactive RGB ring --------------------------------------------
# Idle (nobody talking) = a slowly-rotating dim RGB rainbow. While the device
# talks (playback) or listens (record) the ring becomes one flowing gradient
# whose brightness tracks loudness in real time — violet for speaking, green
# for listening. The web dashboard mirrors these exact colours so it looks
# like the same device.
_RAINBOW = [(255, 0, 0), (255, 90, 0), (160, 200, 0), (0, 220, 60),
            (0, 150, 220), (60, 40, 255), (190, 0, 220)]


def _cyclic_grad(a, b):
    # 7-step gradient a->b->a so it wraps seamlessly around the ring
    g = []
    for k in range(NUM_LEDS):
        f = k / NUM_LEDS * 2.0
        if f > 1.0:
            f = 2.0 - f
        g.append(tuple(int(a[j] + (b[j] - a[j]) * f) for j in range(3)))
    return g


SPEAK_GRAD = _cyclic_grad((140, 90, 250), (240, 150, 250))   # violet -> pink
REC_GRAD = _cyclic_grad((20, 200, 90), (150, 240, 170))      # green -> mint


def _peak(frame, stride=64):
    # cheap loudness 0..1 from subsampled signed high bytes
    ln = len(frame); peak = 0; i = 1
    while i < ln:
        m = frame[i]
        if m > 127:
            m = 256 - m
        if m > peak:
            peak = m
        i += stride
    lv = peak / 128.0
    return 1.0 if lv > 1.0 else lv


def _ring_grad(grad, level, phase):
    b = (0.10 + 0.90 * level) * bright
    for k in range(NUM_LEDS):
        r, g, bl = grad[(k + phase) % NUM_LEDS]
        np[k] = _px(int(r * b), int(g * b), int(bl * b))
    np.write()


def _ring_level(color, level):
    # whole ring in one colour, pulsing with loudness — used while a mood colour
    # is held so listening/speaking stays that colour instead of green/violet.
    b = (0.10 + 0.90 * level) * bright
    v = _px(int(color[0] * b), int(color[1] * b), int(color[2] * b))
    for k in range(NUM_LEDS):
        np[k] = v
    np.write()


def idle_anim(phase):
    for k in range(NUM_LEDS):
        r, g, b = _RAINBOW[(k + phase) % NUM_LEDS]
        np[k] = _px(int(r / 3 * bright), int(g / 3 * bright), int(b / 3 * bright))
    np.write()


# ---- Ring state machine -------------------------------------------------
# A named UI state drives the ring whenever nothing is actively playing/recording,
# so the device always shows it's alive — even while the Mac is thinking. The server
# sets it with "STATE <name>"; transient states (ready/success/error/disconnecting)
# auto-revert to idle. listening/speaking are driven live by do_record/do_play with
# the sound-reactive gradients (those own the ring while active).
ui_state = "idle"
state_since = time.ticks_ms()

def _paint(color, br):
    v = _px(int(color[0] * br * bright), int(color[1] * br * bright), int(color[2] * br * bright))
    for k in range(NUM_LEDS):
        np[k] = v
    np.write()


def _comet(color, phase, decay=0.5):
    # smooth glowing trail: bright head with an exponential fade all the way round
    head = (phase // 3) % NUM_LEDS
    for k in range(NUM_LEDS):
        d = (head - k) % NUM_LEDS
        f = decay ** d
        np[k] = _px(int(color[0] * f * bright), int(color[1] * f * bright), int(color[2] * f * bright))
    np.write()


def _swell(color, phase, period=40):
    br = 0.5 - 0.5 * math.cos(2 * math.pi * (phase % period) / period)
    _paint(color, 0.15 + 0.85 * br)


def _blink(color, phase, on=6):
    _paint(color, 1.0 if (phase // on) % 2 == 0 else 0.0)


def _revert(ms, to="idle"):
    global ui_state
    if time.ticks_diff(time.ticks_ms(), state_since) > ms:
        ui_state = to


def paint_frame(frame):
    """Write an explicit list of (r, g, b), brightness-scaled like every other ring output.

    Pixels the frame doesn't mention stay dark, so a 1-LED frame is a single lit dot rather
    than a mystery — that's what makes a frame usable as a meter or a pointer.
    """
    for k in range(NUM_LEDS):
        if k < len(frame):
            r, g, b = frame[k]
            np[k] = _px(int(r * bright), int(g * bright), int(b * bright))
        else:
            np[k] = _px(0, 0, 0)
    np.write()


def paint_pix():
    paint_frame(pix)


# ---- transient overlays -------------------------------------------------
# A frame that shows for a moment and then gets out of the way, for feedback that answers a
# physical action. It sits above everything else in render_state, including a held PIX frame or
# mood colour, because it is always the most recent thing that happened.
#
# This is what the volume buttons were missing. K1/K3 have always adjusted volume on-board and
# instantly, but the only feedback was a toast in a browser that may not even be open — from
# the device's own point of view, pressing volume did nothing visible. The level now shows on
# the ring itself, which is where you are already looking when you press it.
_flash = None                      # (frame, expiry ticks) or None

VOL_MS = 1500                      # how long the volume bar lingers
ALARM_FLASH_MS = 2500              # red outlasts the three chime tones, so it's still visible
# Level colours: it should read as "how loud", not just "how many dots".
VOL_LOW = (0, 220, 60)             # green
VOL_MID = (255, 170, 0)            # amber past ~55%
VOL_HIGH = (255, 40, 0)            # red past ~85%


def flash(frame, ms):
    """Show `frame` for `ms`, then fall back to whatever the ring was doing."""
    global _flash
    _flash = (frame, time.ticks_add(time.ticks_ms(), ms))
    paint_frame(frame)


def _flash_frame():
    """The live overlay, or None once it has expired."""
    global _flash
    if _flash is None:
        return None
    frame, until = _flash
    if time.ticks_diff(time.ticks_ms(), until) >= 0:
        _flash = None
        return None
    return frame


def vol_frame(level):
    """A 7-LED bar for 0-100, coloured by how loud it is.

    Rounds up, so any non-zero volume lights at least one pixel: "quiet" and "muted" are
    different things and the ring should say which.
    """
    col = VOL_HIGH if level > 85 else (VOL_MID if level > 55 else VOL_LOW)
    lit = 0 if level <= 0 else max(1, (level * NUM_LEDS + 99) // 100)
    return [col] * min(lit, NUM_LEDS)


def show_volume():
    flash(vol_frame(vol), VOL_MS)


# A pending timer, counted down on the board from an absolute deadline. The server sends this
# once when the soonest timer changes ("TIMER 300") rather than streaming frames — the board
# already knows how to render and how to keep time, so one write covers the whole countdown and
# it keeps ticking if the Mac goes away mid-timer.
#
# It renders ONLY where the calm idle rainbow would (see render_state), which is what keeps it
# free of conflicts: a held mood colour, an explicit PIX frame, every named state animation and
# the reactive speak/listen gradients all still win. A countdown is information, not a claim on
# the ring.
timer_until = None
TIMER_WINDOW_MS = 7 * 60000        # one LED per remaining minute, so 7 LEDs = 7 minutes
TIMER_SOON = (255, 150, 0)         # amber
TIMER_NOW = (255, 40, 0)           # red in the final minute


def timer_frame():
    """The countdown arc, or None if there's nothing left to show."""
    if timer_until is None:
        return None
    left = time.ticks_diff(timer_until, time.ticks_ms())
    if left <= 0 or left > TIMER_WINDOW_MS:
        return None                # elapsed, or still too far out to be worth the ring
    # Round up, so "any time left" is at least one lit pixel and the last minute isn't dark.
    lit = min(NUM_LEDS, left // 60000 + 1)
    return [TIMER_NOW if left < 60000 else TIMER_SOON] * lit


def render_state(phase):
    # Colours + auto-revert come from the generated contract (STATE_RGB / REVERT_MS).
    # If the contract file is missing, `col` is None and we fall through to the calm
    # idle rainbow — degraded but safe, never a crash.
    overlay = _flash_frame()
    if overlay is not None:
        paint_frame(overlay); return         # the most recent physical action wins
    if pix is not None:
        paint_pix(); return                  # an explicit per-pixel frame is the most specific
    if mood is not None:
        apply_mood(); return                 # an explicit user colour wins (solid)
    s = ui_state
    col = STATE_RGB.get(s)
    if s in ("thinking", "tool", "connecting") and col:
        _comet(col, phase)
    elif s in ("ready", "success") and col:
        _swell(col, phase); _revert(REVERT_MS.get(s, 1200))
    elif s == "error" and col:
        _blink(col, phase); _revert(REVERT_MS.get(s, 1600))
    elif s == "disconnecting" and col:
        _paint(col, 0.3); _revert(REVERT_MS.get(s, 1200), "off")
    elif s == "listening":                    # instant green feedback before REC starts
        _swell(col or (34, 197, 94), phase, period=20); _revert(REVERT_MS.get(s, 6000))
    elif s == "off":
        set_leds(0, 0, 0)
    else:                                     # idle / unknown
        arc = timer_frame()                   # a running timer, if one is close enough
        if arc is not None:
            paint_frame(arc)
        else:
            idle_anim((phase // 8) % NUM_LEDS)      # otherwise the calm rainbow


def do_play(conn):
    global _btn_latched, ui_state, state_since
    audio = I2S(0, sck=Pin(BCLK_PIN), ws=Pin(LRCLK_PIN), sd=Pin(DOUT_PIN),
                mode=I2S.TX, bits=16, format=I2S.MONO, rate=FS, ibuf=40000)
    carry = b""; primed = False; prebuf = b""
    level = 0.0; tick = 0; vbprev = 0
    k2_since = None                                      # ticks_ms K2 has been held (None = up)
    try:
        while True:
            chunk = conn.recv(2048)
            if not chunk:
                break
            _feed_wdt()
            data = carry + chunk
            usable = len(data) - (len(data) & 1)
            frame, carry = data[:usable], data[usable:]
            lv = _peak(frame)
            level = lv if lv > level else level * 0.6   # fast attack, slow decay
            tick += 1
            vbprev = _scan_vol(vbprev)                   # live volume (K1/K3) while speaking
            # K2 during the reply: a sustained hold (>=HOLD_MS, even if K2 was already down
            # when playback began — e.g. held since 'thinking') hangs up the call; a quick
            # tap-and-release is a barge-in (stop speaking, listen again). Sampled per chunk
            # so we keep draining the socket instead of busy-waiting.
            k2 = not (i2c.readfrom_mem(TCA9555_ADDR, 0x01, 1)[0] & 0x04)
            if k2:
                if k2_since is None:
                    k2_since = time.ticks_ms()
                elif time.ticks_diff(time.ticks_ms(), k2_since) >= HOLD_MS:
                    _btn_latched = "call"; ui_state = "disconnecting"    # hold -> hang up
                    state_since = time.ticks_ms(); break
            elif k2_since is not None:                    # released before the hold threshold
                _btn_latched = "k2"; ui_state = "listening"             # tap -> barge-in
                state_since = time.ticks_ms(); break
            if mood is not None:
                _ring_level(mood, level)
            else:
                _ring_grad(SPEAK_GRAD, level, (tick // 3) % NUM_LEDS)
            if not primed:
                prebuf += frame
                if len(prebuf) >= PREBUFFER_BYTES:
                    audio.write(prebuf); prebuf = b""; primed = True
            elif frame:
                audio.write(frame)
        if prebuf:
            audio.write(prebuf)
        for _ in range(10):
            audio.write(silence)
    finally:
        audio.deinit()


def do_record(conn, secs, beep=True):
    global ui_state, state_since, _btn_latched
    if beep:
        do_tone(1200, 90)                    # short 'go' beep — the user talks after it
        # (call mode passes beep=0: a cue before every hands-free turn is just noise)
    audio = I2S(0, sck=Pin(BCLK_PIN), ws=Pin(LRCLK_PIN), sd=Pin(DIN_PIN),
                mode=I2S.RX, bits=16, format=I2S.STEREO, rate=FS, ibuf=40000)
    buf = bytearray(2048); mv = memoryview(buf)
    total = FS * 4 * secs
    got = 0
    level = 0.0; tick = 0

    def _talk():                             # K2 held (active-low)
        return not (i2c.readfrom_mem(TCA9555_ADDR, 0x01, 1)[0] & 0x04)

    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < 250:   # discard beep tail + let I2S settle
        audio.readinto(mv)
    bprev = _talk()                          # baseline: ignore a still-held start press
    try:
        while got < total:
            _feed_wdt()
            n = audio.readinto(mv)
            if n:
                send_all(conn, mv[:n]); got += n     # ship samples first
                lv = _peak(mv[:n])                    # then react (green ring)
                level = lv if lv > level else level * 0.6
                tick += 1
                if mood is not None:
                    _ring_level(mood, level)
                else:
                    _ring_grad(REC_GRAD, level, (tick // 3) % NUM_LEDS)
            bp = _talk()
            if bp and not bprev:             # K2 pressed while recording: tap = end turn, hold = hang up call
                kd = time.ticks_ms(); held = False
                while _talk():
                    if time.ticks_diff(time.ticks_ms(), kd) >= HOLD_MS:
                        held = True; break
                    time.sleep_ms(20)
                if held:                     # hold -> hang up the call
                    _btn_latched = "call"; ui_state = "disconnecting"
                else:                        # tap -> stop this turn, show 'thinking'
                    ui_state = "thinking"
                state_since = time.ticks_ms()
                break
            bprev = bp
    finally:
        audio.deinit()


def do_tone(freq, ms):
    audio = I2S(0, sck=Pin(BCLK_PIN), ws=Pin(LRCLK_PIN), sd=Pin(DOUT_PIN),
                mode=I2S.TX, bits=16, format=I2S.MONO, rate=FS, ibuf=8000)
    n = FS // 10
    buf = bytearray(2 * n)
    for i in range(n):
        struct.pack_into("<h", buf, 2 * i, int(12000 * math.sin(2 * math.pi * freq * i / FS)))
    for _ in range(max(1, int((ms / 1000.0) / (n / FS)))):
        audio.write(buf)
    for _ in range(4):
        audio.write(silence)
    audio.deinit()


def cmd_status():
    """How the board is, in one line.

    The first four fields are the original contract and nothing downstream may lose them. The
    rest answer questions that used to need a USB cable and a guess:

      reset    why the board last restarted. A watchdog reboot and someone unplugging it look
               identical in the console log — this is the difference between "it wedged again"
               and "the cat found the cable".
      temp_c   chip temperature; the enclosure has no ventilation to speak of.
      ap       the radio we actually associated with. The board picks the strongest BSSID at
               join time (see _strongest_bssid) and then never roams, so "which one did it
               pick, and how loud was it" explains a slow link that `rssi` alone doesn't.
      rejoins  WiFi reconnects since boot: a link that flaps looks fine in any single poll.
    """
    try:
        rssi = wlan.status("rssi")
    except Exception:
        rssi = None
    try:
        temp_c = esp32.mcu_temperature()
    except Exception:
        temp_c = None                      # not every build exposes it
    return json.dumps({"ip": wlan.ifconfig()[0], "rssi": rssi,
                       "freemem": gc.mem_free(),
                       "uptime_ms": time.ticks_diff(time.ticks_ms(), BOOT_MS),
                       "id": _DEV_ID,
                       "reset": _RESET_NAMES.get(_RESET_CAUSE, _RESET_CAUSE),
                       "temp_c": temp_c,
                       "alloc": gc.mem_alloc(),
                       "ap": _joined,
                       "rejoins": _rejoins,
                       "alarm": _alarm_str(),
                       "alarm_fired": int(_alarm_fired)})


def cmd_scan():
    return json.dumps(["0x%02X" % a for a in i2c.scan()])


def cmd_rtc():
    d = i2c.readfrom_mem(PCF85063_ADDR, 0x04, 7)
    bcd = lambda x: (x >> 4) * 10 + (x & 0x0F)
    return json.dumps({"time": "%02d:%02d:%02d" % (bcd(d[2] & 0x3F), bcd(d[1] & 0x7F), bcd(d[0] & 0x7F)),
                       "date": "20%02d-%02d-%02d" % (bcd(d[6]), bcd(d[5] & 0x1F), bcd(d[3] & 0x3F))})


# ---- TCA9555 expander: generic pin access -------------------------------
# The board's own wiring (amp enable, buttons) is handled by enable_amp/scan_buttons above.
# These are for everything else the expander reaches, including the four pins on the expansion
# header that nothing on the board uses.


def _exio_split(pin):
    """(port index, bit mask) for an expander pin, validating the number."""
    pin = int(pin)
    if not 0 <= pin <= 15:
        raise ValueError("pin %d out of range 0-15" % pin)
    if pin in EXIO_LOCKED:
        raise ValueError("pin %d is locked (USB/UART mux — it must stay high)" % pin)
    return pin >> 3, 1 << (pin & 7)


def exio_read(pin=None):
    """One pin's level, or all sixteen plus the raw port bytes."""
    if pin is None:
        p0 = i2c.readfrom_mem(TCA9555_ADDR, TCA_IN[0], 1)[0]
        p1 = i2c.readfrom_mem(TCA9555_ADDR, TCA_IN[1], 1)[0]
        both = p0 | (p1 << 8)
        return json.dumps({"p0": p0, "p1": p1,
                           "bits": [(both >> i) & 1 for i in range(16)]})
    port, mask = _exio_split(pin)
    v = i2c.readfrom_mem(TCA9555_ADDR, TCA_IN[port], 1)[0]
    return json.dumps({"pin": int(pin), "value": int(bool(v & mask))})


def exio_mode(pin, out):
    """Set one pin's direction. The config register is 1 = input, 0 = output."""
    port, mask = _exio_split(pin)
    cfg = i2c.readfrom_mem(TCA9555_ADDR, TCA_CFG[port], 1)[0]
    cfg = (cfg & ~mask) if out else (cfg | mask)
    i2c.writeto_mem(TCA9555_ADDR, TCA_CFG[port], bytes([cfg & 0xFF]))


def exio_write(pin, level):
    """Drive a pin, switching it to output first so one command is enough to see a result."""
    port, mask = _exio_split(pin)
    out = i2c.readfrom_mem(TCA9555_ADDR, TCA_OUT[port], 1)[0]
    out = (out | mask) if level else (out & ~mask)
    i2c.writeto_mem(TCA9555_ADDR, TCA_OUT[port], bytes([out & 0xFF]))
    exio_mode(pin, True)


# ---- PCF85063: writing the clock, and an alarm that outlives the Mac ----


def _bcd(n):
    return ((n // 10) << 4) | (n % 10)


def _weekday(y, m, d):
    """Day of week, 0 = Sunday, which is what the PCF85063 register expects."""
    t = (0, 3, 2, 5, 0, 3, 5, 1, 4, 6, 2, 4)
    if m < 3:
        y -= 1
    return (y + y // 4 - y // 100 + y // 400 + t[m - 1] + d) % 7


def rtc_set(date_s, time_s):
    """Write the RTC from "YYYY-MM-DD" + "HH:MM:SS".

    The year register holds 0-99 and the epoch is a software convention: this keeps the 20xx
    reading that cmd_rtc has always used, so a write and a read round-trip. The datasheet wants
    the clock stopped while the time registers are written, otherwise a carry landing mid-write
    can corrupt the value.
    """
    y, mo, d = [int(x) for x in date_s.split("-")]
    hh, mi, ss = [int(x) for x in (time_s.split(":") + ["0", "0"])[:3]]
    c1 = i2c.readfrom_mem(PCF85063_ADDR, RTC_CTRL_1, 1)[0]
    i2c.writeto_mem(PCF85063_ADDR, RTC_CTRL_1, bytes([c1 | CTRL_1_STOP]))
    i2c.writeto_mem(PCF85063_ADDR, RTC_SECOND,
                    bytes([_bcd(ss), _bcd(mi), _bcd(hh), _bcd(d),
                           _weekday(y, mo, d), _bcd(mo), _bcd(y % 100)]))
    i2c.writeto_mem(PCF85063_ADDR, RTC_CTRL_1, bytes([c1 & ~CTRL_1_STOP & 0xFF]))


def _alarm_str():
    """The armed alarm as "HH:MM", or "HH:MM on DD" when it's pinned to a date."""
    if alarm_at is None:
        return None
    hh, mi, day = alarm_at
    return "%02d:%02d" % (hh, mi) if day is None else "%02d:%02d on %d" % (hh, mi, day)


def alarm_set(hh, mi, day=None):
    """Arm an alarm at hh:mi — on `day` of the month, or every day if day is None.

    Bit 7 of each alarm register is AEN_x and means "ignore this field when matching", so
    leaving it set on the second/day/weekday registers gives a daily hour+minute match. Passing
    a day is what the server uses when it mirrors a one-off reminder: a daily alarm would ring
    again 24 hours later if nobody was around to clear it, and matching the date can't.

    The alarm lives in the RTC, not in this loop, which is the whole point — it still fires with
    the Mac switched off, and the interrupt is wired to EXIO4 so it could wake the board from
    deep sleep later.
    """
    global alarm_at, _alarm_fired
    i2c.writeto_mem(PCF85063_ADDR, RTC_SECOND_ALARM,
                    bytes([ALARM_OFF, _bcd(mi), _bcd(hh),
                           ALARM_OFF if day is None else _bcd(int(day)), ALARM_OFF]))
    c2 = i2c.readfrom_mem(PCF85063_ADDR, RTC_CTRL_2, 1)[0]
    # AF is cleared by writing a 0 to it; AIE enables the interrupt.
    i2c.writeto_mem(PCF85063_ADDR, RTC_CTRL_2,
                    bytes([((c2 | CTRL_2_AIE) & ~CTRL_2_AF) & 0xFF]))
    alarm_at = (hh, mi, day)
    _alarm_fired = False


def alarm_clear():
    global alarm_at, _alarm_fired
    i2c.writeto_mem(PCF85063_ADDR, RTC_SECOND_ALARM,
                    bytes([ALARM_OFF] * 5))
    c2 = i2c.readfrom_mem(PCF85063_ADDR, RTC_CTRL_2, 1)[0]
    i2c.writeto_mem(PCF85063_ADDR, RTC_CTRL_2,
                    bytes([(c2 & ~CTRL_2_AIE & ~CTRL_2_AF) & 0xFF]))
    alarm_at = None
    _alarm_fired = False


def poll_alarm():
    """Has the RTC's alarm flag come up? Chime locally and latch it for the server.

    Polling the flag over I2C rather than the EXIO4 interrupt line keeps this to one register
    read a second and works the same either way. The local chime is the part that matters: if
    the Mac is off there is nobody to tell, so the board has to be the alarm itself.
    """
    global _alarm_fired, _alarm_check
    if alarm_at is None:
        return
    now = time.ticks_ms()
    if time.ticks_diff(now, _alarm_check) < 1000:
        return
    _alarm_check = now
    try:
        c2 = i2c.readfrom_mem(PCF85063_ADDR, RTC_CTRL_2, 1)[0]
        if not (c2 & CTRL_2_AF):
            return
        i2c.writeto_mem(PCF85063_ADDR, RTC_CTRL_2, bytes([(c2 & ~CTRL_2_AF) & 0xFF]))
    except Exception as e:
        print("ALARM poll failed:", e)
        return
    _alarm_fired = True
    print("ALARM fired at", _alarm_str())
    # Ring it *and* show it. With the Mac off there is no toast, no caption and no spoken
    # label — the chime and the ring are the entire notification, so the ring pulses red in
    # step with the three tones rather than sitting on whatever it was showing before.
    for i, (hz, ms) in enumerate(((988, 200), (1319, 200), (988, 260))):
        flash([(255, 30, 0)] * NUM_LEDS if i % 2 == 0 else [(90, 10, 0)] * NUM_LEDS,
              ALARM_FLASH_MS)
        do_tone(hz, ms)
    flash([(255, 30, 0)] * NUM_LEDS, ALARM_FLASH_MS)


# ---- over-the-air file push ---------------------------------------------


def do_push(conn, name, nbytes, want_sha=None):
    """Receive `nbytes` raw bytes and land them as `name`, atomically-ish.

    This is the missing half of a device with no bootloader over WiFi: until now every firmware
    change needed the USB cable. The safety is all in the ordering — bytes go to a temp file,
    the length (and hash, if given) is checked, and only then does the real file get replaced,
    with the previous copy kept as `.bak`. A push that dies halfway leaves the running firmware
    untouched.

    It deliberately does NOT reboot. Push what you need, then send REBOOT once, so a two-file
    deploy can't restart the board between the two halves.
    """
    if "/" in name or name.startswith("."):
        raise ValueError("name must be a plain filename")
    if name == "main.py":
        # The supervisor is the thing that recovers a bad push. Replacing it over the air has no
        # net: if the new one raises, nothing runs and nothing can put the old one back, so the
        # board is USB-only again — exactly the situation PUSH exists to avoid. Deploy it with
        # `make deploy` over the cable, where a human is watching.
        raise ValueError("main.py is the boot supervisor: deploy it over USB, not PUSH")
    if not 0 < nbytes <= PUSH_MAX:
        raise ValueError("length %d out of range 1-%d" % (nbytes, PUSH_MAX))
    tmp = name + ".new"
    got = 0
    sha = None
    if want_sha:
        import hashlib
        sha = hashlib.sha256()
    with open(tmp, "wb") as f:
        while got < nbytes:
            chunk = conn.recv(min(PUSH_CHUNK, nbytes - got))
            if not chunk:
                break
            f.write(chunk)
            if sha:
                sha.update(chunk)
            got += len(chunk)
            _feed_wdt()
    if got != nbytes:
        os.remove(tmp)
        raise ValueError("short push: %d of %d bytes" % (got, nbytes))
    if sha:
        have = "".join("%02x" % b for b in sha.digest())
        if have != want_sha.lower():
            os.remove(tmp)
            raise ValueError("hash mismatch: %s" % have)
    try:
        os.remove(name + ".bak")
    except OSError:
        pass
    try:
        os.rename(name, name + ".bak")
    except OSError:
        pass                        # no previous copy: a brand new file
    os.rename(tmp, name)
    print("PUSH %s %d bytes" % (name, got))
    return json.dumps({"ok": 1, "name": name, "len": got})


def cmd_btn():
    # K1/K2/K3 on TCA9555 input port 1 (reg 0x01), bits 1/2/3, active-LOW (0 = pressed).
    p1 = i2c.readfrom_mem(TCA9555_ADDR, 0x01, 1)[0]
    return json.dumps({"k1": int(not (p1 & 0x02)), "k2": int(not (p1 & 0x04)),
                       "k3": int(not (p1 & 0x08)), "boot": int(not boot_btn.value())})


# Latched button events: the idle loop scans the buttons locally every ~40ms (fast,
# reliable, no wifi round-trip) and latches the newest press. The server fetches it
# with BTNGET (which clears the latch), so a press is never missed even if polls are
# slow/infrequent — and the ring keeps animating in the same loop.
_btn_prev = {"k1": 0, "k2": 0, "k3": 0, "boot": 0}
_btn_latched = None
HOLD_MS = 700          # K2 held this long = "call" (start/stop a call); shorter = a tap ("k2")
_k2_down = None        # ticks_ms when K2 was pressed (None = released) — for tap-vs-hold
_k2_fired = False      # this K2 press already latched "call" (so release won't also fire a tap)


def scan_buttons():
    global _btn_latched, ui_state, state_since, _k2_down, _k2_fired
    was_latched = _btn_latched         # so a NEW latch nudges and an uncollected one doesn't
    p1 = i2c.readfrom_mem(TCA9555_ADDR, 0x01, 1)[0]
    cur = {"k1": int(not (p1 & 0x02)), "k2": int(not (p1 & 0x04)),
           "k3": int(not (p1 & 0x08)), "boot": int(not boot_btn.value())}
    for k in ("k1", "k3", "boot"):
        if cur[k] and not _btn_prev[k]:            # rising edge
            if k == "k1":
                set_vol(vol - 10); _btn_latched = "k1"    # applied on-board; latched so the dashboard reflects it
                show_volume()                             # and shown on the ring, right here
            elif k == "k3":
                set_vol(vol + 10); _btn_latched = "k3"
                show_volume()
            else:                                  # boot -> latch (server = new conversation)
                _btn_latched = "boot"
        _btn_prev[k] = cur[k]
    # K2 = tap (one talk turn) vs hold (start/stop a call). We can't tell which on press,
    # so latch "call" once the hold threshold is crossed, else latch "k2" on release. Green
    # still shows instantly on press either way; a hold flips to the cyan "connecting" swirl.
    now = time.ticks_ms()
    if cur["k2"] and not _btn_prev["k2"]:                      # pressed
        _k2_down = now; _k2_fired = False
        ui_state = "listening"; state_since = now             # instant green feedback
    elif cur["k2"] and _k2_down is not None and not _k2_fired \
            and time.ticks_diff(now, _k2_down) >= HOLD_MS:     # held long enough -> call toggle
        _btn_latched = "call"; _k2_fired = True
        ui_state = "connecting"; state_since = now
    elif not cur["k2"] and _btn_prev["k2"]:                    # released
        if not _k2_fired:                                      # short tap -> single talk turn
            _btn_latched = "k2"
        _k2_down = None
    _btn_prev["k2"] = cur["k2"]
    if _btn_latched is not None and _btn_latched != was_latched:
        nudge_server()             # a press just landed: don't wait to be asked


def readline(conn):
    # One byte at a time on purpose: PUSH sends its payload straight after the newline, so this
    # must not read a single byte past it. The cap is a sanity bound, not a protocol limit — it
    # allows the longest real command (PUSH with a 64-char sha256).
    b = b""
    while b"\n" not in b and len(b) < 160:
        c = conn.recv(1)
        if not c:
            break
        b += c
    return b.decode().strip()


def parse_pix(hexs):
    """"rrggbb" per LED -> a list of (r, g, b).

    Hex rather than decimal triples because the whole ring has to fit in one short line: 7
    pixels is 42 characters this way and 60-odd as numbers, and short replies/commands are
    what this link handles reliably.
    """
    if not hexs or len(hexs) % 6:
        raise ValueError("PIX needs 6 hex chars (rrggbb) per LED")
    n = len(hexs) // 6
    if n > NUM_LEDS:
        raise ValueError("PIX takes at most %d pixels" % NUM_LEDS)
    return [(int(hexs[i * 6:i * 6 + 2], 16),
             int(hexs[i * 6 + 2:i * 6 + 4], 16),
             int(hexs[i * 6 + 4:i * 6 + 6], 16)) for i in range(n)]


def handle_line(p, op):
    """Dispatch one control command and return its reply as a string.

    Everything that isn't an audio stream or a file upload goes through here, and nothing here
    touches the socket — which is what lets the BLE fallback serve the same commands verbatim
    when WiFi is gone. Exceptions propagate to the caller, which turns them into "ERR ...".
    """
    global mood, bright, pix, ui_state, state_since, _btn_latched, _reboot_at
    global _alarm_fired, timer_until

    if op == "LED":
        if len(p) >= 4:
            set_leds(int(p[1]), int(p[2]), int(p[3]))
        else:
            set_leds(0, 0, 0)
        return "OK"
    if op == "MOOD":
        mood = (int(p[1]), int(p[2]), int(p[3])) if len(p) >= 4 else None
        apply_mood()
        return "OK"
    if op == "MOODOFF":
        mood = None
        return "OK"
    if op == "BRIGHT":
        bright = max(0, min(100, int(p[1]))) / 100.0
        apply_mood()
        return "OK"
    if op == "PIX":
        pix = parse_pix(p[1] if len(p) > 1 else "")
        paint_pix()
        return "OK"
    if op == "PIXOFF":
        pix = None
        return "OK"
    if op == "TIMER":
        secs = int(p[1]) if len(p) > 1 else 0
        timer_until = time.ticks_add(time.ticks_ms(), secs * 1000) if secs > 0 else None
        return "OK"
    if op == "TONE":
        do_tone(int(p[1]), int(p[2]))
        return "OK"
    if op == "VOL":
        set_vol(int(p[1]))
        return "OK"
    if op == "GAIN":
        es7210_set_gain(int(p[1]))
        return "OK"
    if op == "STATUS":
        return cmd_status()
    if op == "SCAN":
        return cmd_scan()
    if op == "RTC":
        return cmd_rtc()
    if op == "RTCSET":
        rtc_set(p[1], p[2])
        return "OK"
    if op == "ALARM":
        hh, mi = [int(x) for x in p[1].split(":")]
        alarm_set(hh, mi, int(p[2]) if len(p) > 2 else None)
        return "OK"
    if op == "ALARMOFF":
        alarm_clear()
        return "OK"
    if op == "ALARMGET":
        fired = _alarm_fired
        _alarm_fired = False
        return json.dumps({"armed": _alarm_str(), "fired": int(fired)})
    if op == "EXIO":
        return exio_read(p[1] if len(p) > 1 else None)
    if op == "EXIOSET":
        exio_write(p[1], int(p[2]))
        return "OK"
    if op == "EXIOMODE":
        exio_mode(p[1], p[2].lower().startswith("out"))
        return "OK"
    if op == "BTN":
        return cmd_btn()
    if op == "BTNGET":
        b = _btn_latched
        _btn_latched = None
        return json.dumps({"btn": b, "vol": vol})
    if op == "STATE":
        s = p[1].lower() if len(p) > 1 else "idle"
        # Only accept states the contract knows (BOARD_STATES). An unknown name is
        # ignored (keep current) instead of blanking the ring to rainbow. If the
        # generated contract is absent, accept anything (old behaviour).
        if (not BOARD_STATES) or (s in BOARD_STATES):
            ui_state = s
            state_since = time.ticks_ms()
        return "OK"
    if op == "REBOOT":
        # Deferred so this reply actually leaves the board first. The idle loop does the reset.
        _reboot_at = time.ticks_add(time.ticks_ms(), 300)
        return "OK"
    return "ERR unknown"


# ---- BLE fallback control channel ---------------------------------------
# When WiFi is gone the board is currently unreachable full stop: no dashboard, no commands,
# nothing but the three buttons. That is also exactly when you most want to ask it what
# happened or tell it to reboot. So: a Nordic-UART-style GATT service carrying the same line
# protocol handle_line() serves over TCP.
#
# It is started ONLY after WiFi has been down for a while, and stopped the moment WiFi is back.
# That is deliberate. This firmware turns WiFi power-save off to get the round trip from 110 ms
# to a few ms, and BLE shares the one 2.4 GHz radio — running both permanently would spend that
# hard-won latency on a channel nobody uses while WiFi is healthy. Degraded path only.
#
# The IRQ handler does nothing but buffer: dispatching there would run I2C and blocking I2S
# writes inside the BLE stack's callback. The idle loop drains the buffer instead, which it
# already visits every ~40 ms.
BLE_AFTER_MS = 30000               # WiFi down this long -> bring BLE up
BLE_NAME = "aria-board"
BLE_MTU = 20                       # default ATT MTU (23) minus the 3-byte notify header

_ble = None
_ble_conn = None
_ble_tx = None
_ble_rx_buf = ""
_ble_inbox = []


def _ble_irq(event, data):
    global _ble_conn, _ble_rx_buf
    if event == 1:                                     # _IRQ_CENTRAL_CONNECT
        _ble_conn = data[0]
        print("BLE connected")
    elif event == 2:                                   # _IRQ_CENTRAL_DISCONNECT
        _ble_conn = None
        _ble_rx_buf = ""
        print("BLE disconnected")
        try:
            _ble_advertise()                           # be findable again
        except Exception as e:
            print("BLE re-advertise failed:", e)
    elif event == 3:                                   # _IRQ_GATTS_WRITE
        try:
            _ble_rx_buf += _ble.gatts_read(data[1]).decode()
        except Exception:
            return
        while "\n" in _ble_rx_buf:
            line, _ble_rx_buf = _ble_rx_buf.split("\n", 1)
            _ble_inbox.append(line.strip())


def _ble_advertise():
    payload = bytearray(b"\x02\x01\x06")               # flags: LE general discoverable
    name = BLE_NAME.encode()
    payload += bytes((len(name) + 1, 0x09)) + name     # complete local name
    _ble.gap_advertise(500000, adv_data=payload)


def ble_start():
    """Bring the fallback channel up. Never fatal: WiFi retrying matters more than this."""
    global _ble, _ble_tx
    if _ble is not None:
        return
    import bluetooth
    _ble = bluetooth.BLE()
    _ble.active(True)
    _ble.irq(_ble_irq)
    uart = (bluetooth.UUID("6E400001-B5A3-F393-E0A9-E50E24DCCA9E"),
            ((bluetooth.UUID("6E400002-B5A3-F393-E0A9-E50E24DCCA9E"), bluetooth.FLAG_WRITE),
             (bluetooth.UUID("6E400003-B5A3-F393-E0A9-E50E24DCCA9E"), bluetooth.FLAG_NOTIFY)))
    _, _ble_tx = _ble.gatts_register_services((uart,))[0]
    _ble_advertise()
    print("BLE up as '%s' (WiFi fallback)" % BLE_NAME)


def ble_stop():
    """Give the radio back to WiFi."""
    global _ble, _ble_conn, _ble_tx, _ble_rx_buf
    if _ble is None:
        return
    try:
        _ble.active(False)
    except Exception as e:
        print("BLE down failed:", e)
    _ble = _ble_conn = _ble_tx = None
    _ble_rx_buf = ""
    del _ble_inbox[:]
    print("BLE down (WiFi is back)")


def ble_pump():
    """Run any commands that arrived over BLE, from the safety of the main loop."""
    if not _ble_inbox:
        return
    line = _ble_inbox.pop(0)
    p = line.split()
    op = p[0].upper() if p else ""
    print("BLE CMD", repr(line))
    try:
        out = handle_line(p, op)
    except Exception as e:
        out = "ERR %s" % e
    if _ble_conn is None or _ble_tx is None:
        return
    data = (out + "\n").encode()
    for i in range(0, len(data), BLE_MTU):
        try:
            _ble.gatts_notify(_ble_conn, _ble_tx, data[i:i + BLE_MTU])
        except Exception as e:
            print("BLE notify failed:", e)
            return


# ---- WiFi (reconnect-forever; a post-boot drop must never wedge the board) ----
wlan = network.WLAN(network.STA_IF)


def _no_power_save():
    """Turn WiFi power-save OFF, which is what makes the link usable at all.

    MicroPython defaults to PM_PERFORMANCE: the radio sleeps between the AP's beacons and
    only wakes ~every 100 ms. Measured from the Mac, that put a **110 ms floor** under every
    packet, so a single command — connect, request, reply, close — cost several beacon waits,
    and a retransmission pushed it into seconds. Commands were taking 0.5-23 s and the 20 s
    client timeout was being hit regularly. With PM_NONE the same round trip is a few ms.

    The cost is idle current (a few tens of mA), which is the right trade for a device that
    has to answer instantly and is USB-powered most of the time.
    """
    try:
        wlan.config(pm=network.WLAN.PM_NONE)
        print("WIFI power-save off")
    except Exception as e:                     # older build without the constant: not fatal
        print("WIFI power-save unchanged:", e)


def _strongest_bssid(ssid):
    """The MAC of the strongest radio broadcasting `ssid`, or None if we can't tell.

    A FRITZ mesh (base + repeater) broadcasts ONE SSID from two radios, and MicroPython's
    connect() takes whichever the driver happens to find first and never roams. Measured here:
    two radios on the same SSID *and* the same channel, one at -67 dBm in the same room and one
    at -93 dBm across the flat — and the board had latched onto the far one. At -93 dBm every
    command became seconds of retries and the dashboard reported timeouts.

    Scanning costs ~2 s at boot (and on a rejoin), which buys a 26 dB better link.
    """
    global _joined
    try:
        best = None
        for net in wlan.scan():
            if net[0] == ssid.encode() and (best is None or net[3] > best[3]):
                best = net
        if best:
            mac = ":".join("%02x" % b for b in best[1])
            print("WIFI best radio %s at %d dBm ch%d" % (mac, best[3], best[2]))
            # Remembered for STATUS: the driver won't tell us which radio we ended up on, and
            # "which one did it pick" is the question a slow link raises on a mesh.
            _joined = {"bssid": mac, "ch": best[2], "dbm": best[3]}
            return best[1]
    except Exception as e:
        print("WIFI scan failed, letting the driver choose:", e)
    _joined = {}
    return None


def wifi_connect():
    """Join WiFi, retrying forever with capped exponential backoff. Replaces the old
    connect-once-or-SystemExit, which silently killed the board on any drop."""
    wlan.active(True)
    if wlan.isconnected():                 # already up (a soft reset keeps the association)
        _no_power_save()
    backoff = WIFI_BACKOFF_START_MS
    down_since = time.ticks_ms()
    while not wlan.isconnected():
        print("Connecting to WiFi:", SSID)
        bssid = _strongest_bssid(SSID)
        try:
            if bssid:
                wlan.connect(SSID, PASSWORD, bssid=bssid)
            else:
                wlan.connect(SSID, PASSWORD)
        except OSError as e:
            print("wifi connect err", e)
            try:
                wlan.connect(SSID, PASSWORD)      # some ports reject the bssid kwarg
            except OSError as e2:
                print("wifi connect err (no bssid)", e2)
        t = 0
        while not wlan.isconnected() and t < WIFI_CONNECT_TIMEOUT_MS:
            time.sleep_ms(250); t += 250; _feed_wdt()
        if wlan.isconnected():
            _no_power_save()               # must be re-applied after every (re)join
            ble_stop()                     # WiFi wins the radio back
            break
        set_leds(30, 0, 0)                     # dim red while retrying
        print("WIFI retry in %dms" % backoff)
        if time.ticks_diff(time.ticks_ms(), down_since) > BLE_AFTER_MS:
            try:
                ble_start()                # long enough to call it an outage
            except Exception as e:
                print("BLE start failed:", e)
        b = 0
        while b < backoff:
            time.sleep_ms(250); b += 250; _feed_wdt()
            ble_pump()                     # serve the fallback channel while WiFi retries —
            #                                otherwise it would only answer once WiFi returned,
            #                                which is precisely when it isn't needed
            if _reboot_at is not None and time.ticks_diff(time.ticks_ms(), _reboot_at) >= 0:
                print("REBOOT requested (BLE)")   # the main loop can't reach us in here
                machine.reset()
        backoff = min(backoff * 2, WIFI_BACKOFF_MAX_MS)
    return wlan.ifconfig()[0]


ip = wifi_connect()
print("WIFI_OK IP=%s PORT=%d" % (ip, PORT))
set_leds(0, 0, 6)   # dim blue = idle/ready

# ---- optional hardware watchdog (auto-reboot a wedged board). OFF by default. ----
if WDT_TIMEOUT_S > 0:
    from machine import WDT
    wdt = WDT(timeout=WDT_TIMEOUT_S * 1000)

srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("0.0.0.0", PORT))
# Backlog of 2, not 1: the server closes its side the moment it has the reply, but this
# board is still finishing its own close when the next command's SYN arrives — and with a
# backlog of 1 that SYN was simply dropped, so the caller waited out its whole timeout for a
# command the board never saw. One slot of slack removed most of those.
srv.listen(2)
srv.settimeout(0.04)   # wake often so the idle rainbow can animate between connections
print("LISTENING on %s:%d" % (ip, PORT))

# Tell the boot supervisor (main.py) that this build works. Getting as far as a listening
# socket is the only honest definition of healthy, and clearing the counter here is what stops
# a future crash from being blamed on the current firmware and rolled back.
try:
    os.remove("boot_fail")
except OSError:
    pass

idle_phase = 0
last_beat = time.ticks_ms()
while True:
    if _reboot_at is not None and time.ticks_diff(time.ticks_ms(), _reboot_at) >= 0:
        print("REBOOT requested")
        machine.reset()
    if time.ticks_diff(time.ticks_ms(), last_beat) > HEARTBEAT_MS:
        last_beat = time.ticks_ms()
        try:
            print("ALIVE up=%ds rssi=%s mem=%d" % (time.ticks_diff(time.ticks_ms(), BOOT_MS) // 1000,
                                                   wlan.status("rssi"), gc.mem_free()))
        except Exception:
            pass
    try:
        conn, addr = srv.accept()
    except OSError:                 # accept timeout -> scan buttons + render the ring state
        scan_buttons()
        idle_phase += 1
        render_state(idle_phase)
        poll_alarm()                # self-throttled to one register read a second
        _feed_wdt()
        if not wlan.isconnected():  # WiFi dropped post-boot -> rejoin instead of wedging
            print("WIFI dropped, reconnecting")
            _rejoins += 1
            wifi_connect()
        continue
    _feed_wdt()
    _peer = addr[0]                 # remember who talks to us, so presses can be pushed back
    conn.settimeout(8)              # bounded: a dead/slow client can't wedge the board
    # NO setsockopt(TCP_NODELAY) here. It was tried and it BROKE the protocol: this build
    # accepts the call but small replies then never leave the board — BTNGET (~30 B), RTC
    # (~45 B) and every "OK" vanished while STATUS (~90 B) still arrived, because only the
    # bigger ones were pushed out. The board read the command, printed it, and answered into
    # a void, so every caller sat there until its timeout. Nagle is not the problem worth
    # solving here anyway: replies are one small write followed immediately by a close.
    try:
        cmd = readline(conn)
        p = cmd.split()
        op = p[0].upper() if p else ""
        print("CMD", repr(cmd))
        # The three that own the socket themselves — a PCM stream each way, and a file upload.
        # Everything else is one line in, one line out, so it lives in handle_line() and the
        # BLE fallback gets it for free.
        if op == "REC":
            do_record(conn, int(p[1]) if len(p) > 1 else 4,
                      beep=(len(p) < 3 or p[2] != "0"))   # "REC <secs> 0" = no 'go' beep (call mode)
        elif op == "PLAY":
            do_play(conn)
        elif op == "PUSH":
            reply(conn, do_push(conn, p[1], int(p[2]),
                                p[3] if len(p) > 3 else None))
        else:
            reply(conn, handle_line(p, op))
    except Exception as e:
        print("ERR", e)
        try:
            reply(conn, "ERR %s" % e)
        except Exception:
            pass
    finally:
        conn.close()
