# ESP32-S3-AUDIO-Board first-run demo
# 1) Animate the 7-LED WS2812 RGB ring (GPIO38) so you can SEE it.
# 2) Scan the I2C bus (SDA=GPIO11, SCL=GPIO10) to prove the audio chips are alive.
import time
from machine import Pin, I2C
import neopixel

NUM = 7          # 7 RGB LEDs on the ring
LED_PIN = 38     # WS2812 data
SDA_PIN = 11
SCL_PIN = 10

np = neopixel.NeoPixel(Pin(LED_PIN), NUM)


def wheel(pos):
    pos &= 255
    if pos < 85:
        return (pos * 3, 255 - pos * 3, 0)
    if pos < 170:
        pos -= 85
        return (255 - pos * 3, 0, pos * 3)
    pos -= 170
    return (0, pos * 3, 255 - pos * 3)


def dim(c, b):
    return (int(c[0] * b), int(c[1] * b), int(c[2] * b))


print("Lighting the RGB ring (rainbow for ~5s)...")
t_end = time.ticks_add(time.ticks_ms(), 5000)
j = 0
while time.ticks_diff(t_end, time.ticks_ms()) > 0:
    for i in range(NUM):
        np[i] = dim(wheel(i * 36 + j), 0.25)   # 0.25 = comfortable brightness
    np.write()
    time.sleep_ms(40)
    j += 8

# Leave a steady soft blue so the ring stays ON as confirmation
for i in range(NUM):
    np[i] = (0, 8, 30)
np.write()
print("Ring set to steady dim blue (should stay ON now).")

print("\nScanning I2C bus (SDA=GPIO11, SCL=GPIO10)...")
i2c = I2C(0, scl=Pin(SCL_PIN), sda=Pin(SDA_PIN), freq=100000)
found = i2c.scan()
names = {
    0x18: "ES8311   -> speaker codec / DAC",
    0x40: "ES7210   -> microphone ADC",
    0x20: "TCA9555  -> I/O expander (amp enable, etc.)",
    0x51: "PCF85063 -> real-time clock",
}
if not found:
    print("  No I2C devices found.")
else:
    for a in found:
        print("  0x%02X  %s" % (a, names.get(a, "unknown device")))
print("\nDone. %d I2C device(s) found." % len(found))
