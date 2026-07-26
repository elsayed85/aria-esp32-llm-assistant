import neopixel, machine, time
np = neopixel.NeoPixel(machine.Pin(38), 7)
# unmissable: 6 full-white strobes, then hold bright red
for _ in range(6):
    for i in range(7):
        np[i] = (255, 255, 255)
    np.write()
    time.sleep(0.5)
    for i in range(7):
        np[i] = (0, 0, 0)
    np.write()
    time.sleep(0.5)
for i in range(7):
    np[i] = (255, 0, 0)
np.write()
print("done: strobed white x6, now holding RED")
