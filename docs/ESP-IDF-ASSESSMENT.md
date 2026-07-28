# Should the firmware move from MicroPython to ESP-IDF?

**Recommendation: not yet — but the reason is a specific, testable one, and it will change.**

Three capabilities this board has in hardware are unreachable from MicroPython. They are not
"nice to have later"; two of them are the difference between a push-to-talk gadget and something
you talk to. This is the assessment of what moving would buy, what it would cost, and what to do
in the meantime.

Sources: `refs/offical/ESP32-S3-AUDIO-Board-Demo.zip` — `ESP-IDF/esp_sr_02/` (wake word + acoustic
front end) and `ESP-IDF/factory_01/` (the board support package: `bsp_board.h`, codec init, SD, LED),
plus the board schematic. All pin facts below were read from those, not assumed.

---

## What's actually blocked, and why

### 1. The hardware echo-cancellation reference channel
The schematic wires the ES7210 with `MIC1_P/N`, `MIC2_P/N` **and `ADC_MIC3_P/N` fed from the PA
output**. That third channel is an echo reference — the speaker's own signal, handed to the ADC so
software can subtract it from what the mics hear. It is the basis of the echo cancellation the board
is advertised as having.

Reaching it needs a **4-channel TDM** read. MicroPython's `machine.I2S` accepts `format=MONO` or
`STEREO` and nothing else, so channel 3 never leaves the chip. There is no workaround at the Python
level — the constraint is in the port's I2S binding.

**What it would buy:** the device could listen *while it speaks* without hearing itself. Today
barge-in works by stopping playback first (`do_play` watches K2 per audio chunk and breaks out).
With AEC, "interrupt by talking" becomes possible instead of "interrupt by pressing".

### 2. Full duplex
Same root cause. `machine.I2S` is one direction per instance and has no slave mode, so the shared
`BCLK`/`LRCLK` lines can't be driven by two master instances — hence the half-duplex note that runs
through this whole codebase (`DeviceFloor`, the single connection, "record OR play, never both").

ESP-IDF's `i2s_std` configures both `dout` and `din` on one channel pair — `factory_01`'s
`I2S_CONFIG_DEFAULT` does exactly that, with `I2S_MODE_RX | I2S_MODE_TX` on the legacy API. So the
hardware is genuinely capable; the binding is what stops us.

**What it would buy:** overlapping listen and speak. Not just barge-in — continuous conversation
without turn-taking gaps.

### 3. On-device wake word
`esp_sr_02` runs Espressif's **WakeNet** (wake word) and **MultiNet** (a small fixed command
vocabulary) on top of the AFE, on the ESP32-S3's vector instructions, entirely offline. There is no
MicroPython binding for `esp_sr` at all.

**What it would buy:** no button. "Hey Aria" instead of finding and holding K2 — and the wake word
runs with the Mac asleep, so the board could wake the whole system.

⚠️ Note `esp_sr_02` as shipped is configured for **Chinese** (`esp_srmodel_filter(models,
ESP_MN_PREFIX, ESP_MN_CHINESE)`). English WakeNet/MultiNet models exist and it's a build-config
change, but the demo is not a drop-in English wake word.

Also note the demo disables two AFE stages it doesn't need — `afe_config->ns_init = false` and
`vad_init = false`. We'd want both **on**, which is more DSP than the demo exercises.

---

## What it would cost

**The whole firmware.** `firmware/voice_server.py` is ~1,300 lines of Python that encode a lot of
hard-won, measured knowledge — the WiFi power-save finding (110 ms → a few ms), the strongest-BSSID
scan (26 dB better link), the short-reply padding workaround, the accept-backlog fix, the swapped
WS2812 channel order, the K2 tap-vs-hold state machine, the ring state contract. None of that is
*lost* — it's all documented — but every line of it gets rewritten in C. That is the bulk of the
work, and none of it is the interesting part.

**The deploy story regresses, hard.** We just built `PUSH` + a boot supervisor: a verified
firmware deploy over WiFi in ~9 s with automatic rollback on a bad build. ESP-IDF replaces that with
a toolchain, a build, and `idf.py flash` over USB. OTA is possible (`esp_https_ota`, and
`esp32.Partition` exists on the MicroPython side too) but it's a real subsystem, not thirty lines.

**The REPL goes away.** Right now a wedged board can be inspected live. That is worth a lot during
exactly the kind of DSP work this migration is *for*.

**Iteration speed.** Editing one Python file and pushing it in 9 s versus a C build cycle. For
audio tuning — where you change a gain constant and listen — this compounds badly.

---

## Why "not yet"

The three blocked capabilities all serve one goal: **conversation without turn-taking**. That is a
genuinely better product. But the current latency budget means AEC and full duplex would not yet be
felt, because the gaps in a turn are not currently caused by the half-duplex device:

- the button press itself is noticed up to **1.2 s** late (`ButtonWatcher.IDLE_POLL`);
- transcription starts only **after** the recording ends;
- the LLM reply is generated in full before any audio is synthesised (`llm.py` calls
  `messages.create` without streaming);
- only then does the first TTS chunk get made, and the board pre-buffers 0.4 s of it.

Removing the half-duplex constraint while those four remain would shave the smallest term. **Fix the
pipeline first, then re-measure.** If turn latency is down near a second and the remaining
complaint is "I have to press a button" or "it hears itself", the migration has earned itself.

## What to do in the meantime
1. Land the pipeline latency work (streaming LLM → sentence-level TTS, long-poll buttons, streaming
   STT). Cheaper, bigger, and it doesn't touch the firmware.
2. Keep the door open: no new firmware feature should assume MicroPython semantics in the
   *protocol*. The line protocol is already the right abstraction — `handle_line()` means a C
   rewrite has an exact spec to reimplement, and the server wouldn't need to change.
3. If wake word alone becomes the priority, consider a **hybrid**: ESP-IDF wake-word detection is
   the one piece that could plausibly justify its own build, and a small always-listening detector
   that just latches an event is a far smaller rewrite than moving the whole server.

## Revisit when
- turn latency is under ~1.5 s and turn-taking is the dominant remaining complaint; **or**
- "talk over it to interrupt" or "no button at all" becomes a requirement rather than a wish; **or**
- English WakeNet/MultiNet is confirmed working on this board with the AFE's NS and VAD enabled.
