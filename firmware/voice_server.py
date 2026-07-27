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
# MCLK (GPIO12) runs continuously; both codecs share one I2S bus (turn-based).
import gc
import json
import math
import network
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


def render_state(phase):
    # Colours + auto-revert come from the generated contract (STATE_RGB / REVERT_MS).
    # If the contract file is missing, `col` is None and we fall through to the calm
    # idle rainbow — degraded but safe, never a crash.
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
    else:                                     # idle / unknown -> calm rainbow
        idle_anim((phase // 8) % NUM_LEDS)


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
    try:
        rssi = wlan.status("rssi")
    except Exception:
        rssi = None
    return json.dumps({"ip": wlan.ifconfig()[0], "rssi": rssi,
                       "freemem": gc.mem_free(),
                       "uptime_ms": time.ticks_diff(time.ticks_ms(), BOOT_MS)})


def cmd_scan():
    return json.dumps(["0x%02X" % a for a in i2c.scan()])


def cmd_rtc():
    d = i2c.readfrom_mem(PCF85063_ADDR, 0x04, 7)
    bcd = lambda x: (x >> 4) * 10 + (x & 0x0F)
    return json.dumps({"time": "%02d:%02d:%02d" % (bcd(d[2] & 0x3F), bcd(d[1] & 0x7F), bcd(d[0] & 0x7F)),
                       "date": "20%02d-%02d-%02d" % (bcd(d[6]), bcd(d[5] & 0x1F), bcd(d[3] & 0x3F))})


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
    p1 = i2c.readfrom_mem(TCA9555_ADDR, 0x01, 1)[0]
    cur = {"k1": int(not (p1 & 0x02)), "k2": int(not (p1 & 0x04)),
           "k3": int(not (p1 & 0x08)), "boot": int(not boot_btn.value())}
    for k in ("k1", "k3", "boot"):
        if cur[k] and not _btn_prev[k]:            # rising edge
            if k == "k1":
                set_vol(vol - 10); _btn_latched = "k1"    # applied on-board; latched so the dashboard reflects it
            elif k == "k3":
                set_vol(vol + 10); _btn_latched = "k3"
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


def readline(conn):
    b = b""
    while b"\n" not in b and len(b) < 64:
        c = conn.recv(1)
        if not c:
            break
        b += c
    return b.decode().strip()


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
    try:
        best = None
        for net in wlan.scan():
            if net[0] == ssid.encode() and (best is None or net[3] > best[3]):
                best = net
        if best:
            print("WIFI best radio %s at %d dBm ch%d" % (
                ":".join("%02x" % b for b in best[1]), best[3], best[2]))
            return best[1]
    except Exception as e:
        print("WIFI scan failed, letting the driver choose:", e)
    return None


def wifi_connect():
    """Join WiFi, retrying forever with capped exponential backoff. Replaces the old
    connect-once-or-SystemExit, which silently killed the board on any drop."""
    wlan.active(True)
    if wlan.isconnected():                 # already up (a soft reset keeps the association)
        _no_power_save()
    backoff = WIFI_BACKOFF_START_MS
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
            break
        set_leds(30, 0, 0)                     # dim red while retrying
        print("WIFI retry in %dms" % backoff)
        b = 0
        while b < backoff:
            time.sleep_ms(250); b += 250; _feed_wdt()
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

idle_phase = 0
last_beat = time.ticks_ms()
while True:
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
        _feed_wdt()
        if not wlan.isconnected():  # WiFi dropped post-boot -> rejoin instead of wedging
            print("WIFI dropped, reconnecting")
            wifi_connect()
        continue
    _feed_wdt()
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
        if op == "REC":
            do_record(conn, int(p[1]) if len(p) > 1 else 4,
                      beep=(len(p) < 3 or p[2] != "0"))   # "REC <secs> 0" = no 'go' beep (call mode)
        elif op == "PLAY":
            do_play(conn)
        elif op == "LED":
            if len(p) >= 4:
                set_leds(int(p[1]), int(p[2]), int(p[3]))
            else:
                set_leds(0, 0, 0)
            reply(conn, "OK")
        elif op == "MOOD":
            if len(p) >= 4:
                mood = (int(p[1]), int(p[2]), int(p[3])); apply_mood()
            else:
                mood = None
            reply(conn, "OK")
        elif op == "MOODOFF":
            mood = None; reply(conn, "OK")
        elif op == "BRIGHT":
            bright = max(0, min(100, int(p[1]))) / 100.0
            apply_mood(); reply(conn, "OK")
        elif op == "TONE":
            do_tone(int(p[1]), int(p[2])); reply(conn, "OK")
        elif op == "VOL":
            set_vol(int(p[1])); reply(conn, "OK")
        elif op == "GAIN":
            es7210_set_gain(int(p[1])); reply(conn, "OK")
        elif op == "STATUS":
            reply(conn, cmd_status())
        elif op == "SCAN":
            reply(conn, cmd_scan())
        elif op == "RTC":
            reply(conn, cmd_rtc())
        elif op == "BTN":
            reply(conn, cmd_btn())
        elif op == "BTNGET":
            b = _btn_latched
            _btn_latched = None
            reply(conn, json.dumps({"btn": b, "vol": vol}))
        elif op == "STATE":
            s = p[1].lower() if len(p) > 1 else "idle"
            # Only accept states the contract knows (BOARD_STATES). An unknown name is
            # ignored (keep current) instead of blanking the ring to rainbow. If the
            # generated contract is absent, accept anything (old behaviour).
            if (not BOARD_STATES) or (s in BOARD_STATES):
                ui_state = s
                state_since = time.ticks_ms()
            reply(conn, "OK")
        else:
            reply(conn, "ERR unknown")
    except Exception as e:
        print("ERR", e)
        try:
            reply(conn, "ERR %s" % e)
        except Exception:
            pass
    finally:
        conn.close()
