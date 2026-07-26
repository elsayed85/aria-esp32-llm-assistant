# Milestone 1 (device side): play a WAV file through the speaker.
# Reuses the confirmed audio chain: TCA9555 amp-enable + ES8311 + software MCLK + I2S.
import struct
import time
from machine import Pin, I2C, I2S, PWM

WAV_PATH = "/speech.wav"

I2C_SCL, I2C_SDA = 10, 11
MCLK_PIN, BCLK_PIN, LRCLK_PIN, DOUT_PIN = 12, 13, 14, 16
TCA9555_ADDR, ES8311_ADDR = 0x20, 0x18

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


def es8311_init(volume_pct=70):
    for reg, val in ES8311_INIT:
        i2c.writeto_mem(ES8311_ADDR, reg, bytes([val]))
        time.sleep_ms(3)
    i2c.writeto_mem(ES8311_ADDR, 0x32, bytes([int(255 * volume_pct / 100)]))


def parse_wav(f):
    hdr = f.read(12)
    if hdr[0:4] != b"RIFF" or hdr[8:12] != b"WAVE":
        raise ValueError("not a WAV file")
    channels, rate, bits, data_off, data_len = 1, 16000, 16, None, 0
    while True:
        ch = f.read(8)
        if len(ch) < 8:
            break
        cid, csize = ch[0:4], struct.unpack("<I", ch[4:8])[0]
        if cid == b"fmt ":
            fmt = f.read(csize)
            channels = struct.unpack("<H", fmt[2:4])[0]
            rate = struct.unpack("<I", fmt[4:8])[0]
            bits = struct.unpack("<H", fmt[14:16])[0]
        elif cid == b"data":
            data_off, data_len = f.tell(), csize
            break
        else:
            f.seek(csize + (csize & 1), 1)
    return channels, rate, bits, data_off, data_len


def play(path=WAV_PATH, volume_pct=70):
    f = open(path, "rb")
    channels, rate, bits, data_off, data_len = parse_wav(f)
    print("WAV: %d Hz, %d-bit, %d ch, %d bytes" % (rate, bits, channels, data_len))

    mclk = PWM(Pin(MCLK_PIN), freq=rate * 256, duty_u16=32768)
    enable_amp()
    es8311_init(volume_pct)

    audio = I2S(0, sck=Pin(BCLK_PIN), ws=Pin(LRCLK_PIN), sd=Pin(DOUT_PIN),
                mode=I2S.TX, bits=bits,
                format=I2S.MONO if channels == 1 else I2S.STEREO,
                rate=rate, ibuf=40000)

    f.seek(data_off)
    remaining = data_len
    buf = bytearray(4096)
    mv = memoryview(buf)
    print("Speaking...")
    written = 0
    while remaining > 0:
        n = f.readinto(mv)
        if n == 0:
            break
        if n > remaining:
            n = remaining
        audio.write(mv[:n])   # blocking: returns once queued to DMA
        written += n
        remaining -= n
    # Drain: push trailing silence so the last real samples clock all the way
    # out of the DMA buffer before we tear down I2S (otherwise the tail is cut).
    silence = bytearray(4096)
    for _ in range(12):
        audio.write(silence)
    time.sleep_ms(300)
    audio.deinit()
    mclk.deinit()
    f.close()
    print("Done. Played %d/%d bytes." % (written, data_len))


play()
