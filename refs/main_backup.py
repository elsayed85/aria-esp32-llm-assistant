# Voice + control server for the ESP32-S3-AUDIO-Board (MicroPython).
# One WiFi TCP socket on :8888, turn-based, connection-per-command:
#   "PLAY\n" + PCM       -> speak it              (ES8311 TX, DOUT=16)
#   "REC <secs>\n"       -> stream mic PCM back    (ES7210 RX, DIN=15, stereo)
#   "LED r g b\n"        -> set RGB ring           -> "OK"
#   "LED off\n"          -> ring off               -> "OK"
#   "TONE <hz> <ms>\n"   -> beep                    -> "OK"
#   "VOL <0-100>\n"      -> speaker volume          -> "OK"
#   "GAIN <0-14>\n"      -> mic gain step           -> "OK"
#   "STATUS\n"           -> {ip,rssi,freemem,uptime_ms}
#   "SCAN\n"             -> ["0x18", ...] I2C scan
#   "RTC\n"              -> {time,date} from PCF85063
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


def set_leds(r, g, b):
    for i in range(NUM_LEDS):
        np[i] = (r, g, b)
    np.write()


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


def es7210_init(gain_reg=12):   # 12 ~= 34.5 dB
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
es7210_init(12)
set_leds(0, 0, 0)
silence = bytearray(4096)
BOOT_MS = time.ticks_ms()


def send_all(conn, data):
    mv = memoryview(data)
    while mv:
        mv = mv[conn.send(mv):]


def reply(conn, s):
    send_all(conn, (s + "\n").encode())


def do_play(conn):
    audio = I2S(0, sck=Pin(BCLK_PIN), ws=Pin(LRCLK_PIN), sd=Pin(DOUT_PIN),
                mode=I2S.TX, bits=16, format=I2S.MONO, rate=FS, ibuf=40000)
    carry = b""; primed = False; prebuf = b""
    try:
        while True:
            chunk = conn.recv(2048)
            if not chunk:
                break
            data = carry + chunk
            usable = len(data) - (len(data) & 1)
            frame, carry = data[:usable], data[usable:]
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


def do_record(conn, secs):
    audio = I2S(0, sck=Pin(BCLK_PIN), ws=Pin(LRCLK_PIN), sd=Pin(DIN_PIN),
                mode=I2S.RX, bits=16, format=I2S.STEREO, rate=FS, ibuf=40000)
    buf = bytearray(2048); mv = memoryview(buf)
    total = FS * 4 * secs
    got = 0
    t0 = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), t0) < 100:
        audio.readinto(mv)
    try:
        while got < total:
            n = audio.readinto(mv)
            if n:
                send_all(conn, mv[:n]); got += n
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


def readline(conn):
    b = b""
    while b"\n" not in b and len(b) < 64:
        c = conn.recv(1)
        if not c:
            break
        b += c
    return b.decode().strip()


# ---- WiFi ----
wlan = network.WLAN(network.STA_IF)
wlan.active(True)
if not wlan.isconnected():
    print("Connecting to WiFi:", SSID)
    wlan.connect(SSID, PASSWORD)
    t = 0
    while not wlan.isconnected() and t < 25000:
        time.sleep_ms(250); t += 250
if not wlan.isconnected():
    print("WIFI_FAIL"); set_leds(30, 0, 0); raise SystemExit
ip = wlan.ifconfig()[0]
print("WIFI_OK IP=%s PORT=%d" % (ip, PORT))
set_leds(0, 0, 6)   # dim blue = idle/ready

srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("0.0.0.0", PORT))
srv.listen(1)
print("LISTENING on %s:%d" % (ip, PORT))

while True:
    conn, addr = srv.accept()
    try:
        cmd = readline(conn)
        p = cmd.split()
        op = p[0].upper() if p else ""
        print("CMD", repr(cmd))
        if op == "REC":
            do_record(conn, int(p[1]) if len(p) > 1 else 4)
        elif op == "PLAY":
            do_play(conn)
        elif op == "LED":
            if len(p) >= 4:
                set_leds(int(p[1]), int(p[2]), int(p[3]))
            else:
                set_leds(0, 0, 0)
            reply(conn, "OK")
        elif op == "TONE":
            do_tone(int(p[1]), int(p[2])); reply(conn, "OK")
        elif op == "VOL":
            i2c.writeto_mem(ES8311_ADDR, 0x32, bytes([int(255 * int(p[1]) / 100)])); reply(conn, "OK")
        elif op == "GAIN":
            es7210_set_gain(int(p[1])); reply(conn, "OK")
        elif op == "STATUS":
            reply(conn, cmd_status())
        elif op == "SCAN":
            reply(conn, cmd_scan())
        elif op == "RTC":
            reply(conn, cmd_rtc())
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
