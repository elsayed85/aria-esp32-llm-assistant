# Milestone 0: get a tone out of the speaker.
# Validates the whole audio chain on the Waveshare ESP32-S3-AUDIO-Board:
#   amp-enable (TCA9555 pin 8) + ES8311 codec init + software MCLK + I2S TX.
import math
import struct
import time
from machine import Pin, I2C, I2S, PWM

# ---- Board pin map (from Waveshare / ESPHome config) ----
I2C_SCL = 10
I2C_SDA = 11
MCLK_PIN = 12   # software MCLK via PWM
BCLK_PIN = 13   # I2S bit clock
LRCLK_PIN = 14  # I2S word select
DOUT_PIN = 16   # I2S data -> ES8311 -> speaker
TCA9555_ADDR = 0x20
ES8311_ADDR = 0x18

FS = 16000      # sample rate; MCLK will be 256 * FS

# ES8311 power-on register sequence (validated playback config, 256*fs)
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
    # TCA9555 pin 8 = port1 bit0. Set HIGH (active-high), then set as OUTPUT.
    i2c.writeto_mem(TCA9555_ADDR, 0x03, b"\x01")  # output port1 = bit0 high
    i2c.writeto_mem(TCA9555_ADDR, 0x07, b"\xFE")  # config port1 = bit0 output
    print("amp enabled (TCA9555 pin 8 high)")


def es8311_init(volume_pct=60):
    for reg, val in ES8311_INIT:
        i2c.writeto_mem(ES8311_ADDR, reg, bytes([val]))
        time.sleep_ms(5)
    vol = int(255 * volume_pct / 100)
    i2c.writeto_mem(ES8311_ADDR, 0x32, bytes([vol]))  # DAC volume
    print("ES8311 initialised, volume", volume_pct, "%")


def make_tone(freq=1000, seconds_hint=0.25, amp=15000):
    # integer number of periods so the buffer loops cleanly (no clicks)
    n = int(FS * seconds_hint)
    n -= n % max(1, int(FS / freq))
    buf = bytearray(2 * n)
    for i in range(n):
        struct.pack_into("<h", buf, 2 * i,
                         int(amp * math.sin(2 * math.pi * freq * i / FS)))
    return buf


print("Starting MCLK PWM at", FS * 256, "Hz on GPIO", MCLK_PIN)
mclk = PWM(Pin(MCLK_PIN), freq=FS * 256, duty_u16=32768)

enable_amp()
es8311_init(volume_pct=60)

audio = I2S(0, sck=Pin(BCLK_PIN), ws=Pin(LRCLK_PIN), sd=Pin(DOUT_PIN),
            mode=I2S.TX, bits=16, format=I2S.MONO, rate=FS, ibuf=20000)

print("Playing 1kHz tone for ~3 seconds...")
tone = make_tone(freq=1000)
reps = int(3.0 / 0.25)
for _ in range(reps):
    audio.write(tone)

audio.deinit()
print("Done. Did you hear a beep?")
