# Board-side WiFi audio server for the ESP32-S3-AUDIO-Board.
# Joins WiFi, prints its IP, then accepts TCP connections and plays the raw
# 16 kHz / 16-bit / mono PCM streamed to it — no flash write, plays as it arrives.
# Reuses the proven audio chain: TCA9555 amp-enable + ES8311 + software MCLK + I2S.
import network
import socket
import time
from machine import Pin, I2C, I2S, PWM

try:
    import secrets
    SSID, PASSWORD = secrets.SSID, secrets.PASSWORD
except Exception as e:
    print("NO_SECRETS:", e)
    raise

I2C_SCL, I2C_SDA = 10, 11
MCLK_PIN, BCLK_PIN, LRCLK_PIN, DOUT_PIN = 12, 13, 14, 16
TCA9555_ADDR, ES8311_ADDR = 0x20, 0x18
FS = 16000
PORT = 8888
PREBUFFER_BYTES = int(FS * 2 * 0.4)  # ~0.4s front-buffer to absorb network jitter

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


def enable_amp():
    i2c.writeto_mem(TCA9555_ADDR, 0x03, b"\x01")
    i2c.writeto_mem(TCA9555_ADDR, 0x07, b"\xFE")


def es8311_init(vol=70):
    for reg, val in ES8311_INIT:
        i2c.writeto_mem(ES8311_ADDR, reg, bytes([val]))
        time.sleep_ms(3)
    i2c.writeto_mem(ES8311_ADDR, 0x32, bytes([int(255 * vol / 100)]))


# --- audio: init once ---
mclk = PWM(Pin(MCLK_PIN), freq=FS * 256, duty_u16=32768)
enable_amp()
es8311_init(70)
audio = I2S(0, sck=Pin(BCLK_PIN), ws=Pin(LRCLK_PIN), sd=Pin(DOUT_PIN),
            mode=I2S.TX, bits=16, format=I2S.MONO, rate=FS, ibuf=40000)
silence = bytearray(4096)

# --- WiFi ---
wlan = network.WLAN(network.STA_IF)
wlan.active(True)
if not wlan.isconnected():
    print("Connecting to WiFi:", SSID)
    wlan.connect(SSID, PASSWORD)
    t = 0
    while not wlan.isconnected() and t < 25000:
        time.sleep_ms(250)
        t += 250
if not wlan.isconnected():
    print("WIFI_FAIL")
    raise SystemExit
ip = wlan.ifconfig()[0]
print("WIFI_OK IP=%s PORT=%d" % (ip, PORT))

# --- TCP audio server ---
srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("0.0.0.0", PORT))
srv.listen(1)
print("LISTENING on %s:%d" % (ip, PORT))

while True:
    conn, addr = srv.accept()
    print("CONN from", addr)
    carry = b""          # holds a stray odd byte between recvs (keep whole samples)
    primed = False
    prebuf = b""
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
                    audio.write(prebuf)
                    prebuf = b""
                    primed = True
            else:
                if frame:
                    audio.write(frame)
        # flush whatever didn't reach the prebuffer threshold (short clips)
        if prebuf:
            audio.write(prebuf)
        for _ in range(10):   # drain DMA so the tail isn't clipped
            audio.write(silence)
    except Exception as e:
        print("ERR", e)
    finally:
        conn.close()
        print("DONE")
