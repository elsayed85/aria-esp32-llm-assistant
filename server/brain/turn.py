"""One interaction turn: listen → think → speak.

This is the pipeline hub, so it has many collaborators by nature — every stage of a turn
touches the mic, the LLM, the voice, the device and the browser. What it does *not* own is
any global state: which activity holds the device comes from the floor, and whether a turn
was stopped comes from that activity's lease.

Two listening modes, for a real reason:

* :meth:`listen` — hands-free (the dashboard orb, call mode). Prefers Gemini Live "ears":
  speech-aware VAD plus transcription in one, so room noise doesn't trigger a turn.
* :meth:`listen_ptt` — press-to-talk. The press IS the start signal, so it uses the
  board's own energy VAD and starts capturing immediately. Gemini's session setup added
  enough lag that button turns missed the first words.
"""
import asyncio

from server import session as sess
from server.audio.dsp import wav_levels
from server.audio.scratch import discard, scratch

LISTEN_MAX_SECS = 15
VAD_SILENCE_MS = 1300         # trailing silence before a hands-free turn is finished
EARS_SILENCE_MS = 700         # Gemini commits faster, so it needs less
VAD_START_TIMEOUT_MS = 6000   # give up waiting for speech to begin
PTT_SILENCE_MS = 1200
PTT_MIN_SECS = 0.4            # below this, nothing was really captured
VIZ_FPS = 30


class TurnRunner:
    """Runs turns. Holds no state of its own beyond the queued multilingual clip."""

    def __init__(self, brain, speech, stt, recorder, board, bus, states, floor,
                 listen_gate, player, ears=None, in_call=None, debug=None):
        self.brain = brain
        self.speech = speech
        self.stt = stt
        self.recorder = recorder
        self.board = board
        self.bus = bus
        self.states = states
        self.floor = floor
        self.listen_gate = listen_gate
        self.player = player
        self.ears = ears                          # Gemini Live, or None -> board VAD
        self._in_call = in_call or (lambda: False)
        self._debug = debug or (lambda msg: None)
        self._pending_speech = None               # wav queued by the speak_text tool

    # ---------- a full turn ----------
    async def respond(self, text):
        """Think, speak, then start any music the tools queued.

        Holds the floor for the WHOLE turn, LLM time included, so a typed message can't
        interleave with the call loop and corrupt the conversation history. The device only
        counts as *streaming* while audio is really playing, which is what the telemetry
        poller and the busy responses check.
        """
        async with self.floor.claim(sess.SPEECH) as lease:
            reply, delivery = await asyncio.to_thread(self.brain.reply, text)
            await self.bus.emit("reply", text=reply)
            # Stay in "thinking" while the reply's TTS generates — the device is silent
            # then. speak/speak_streaming flip to "speaking" the moment audio actually
            # starts, so the caption matches what the device is doing.
            try:
                await self.speak_streaming(lease, reply, delivery)
            except Exception as e:
                await self.bus.emit("error", msg="speak: %s" % e)
            await self.play_pending(lease)
        if self.player.queue and not self.player.running:
            # Started after releasing the floor, so the player can take it immediately.
            self.player.start()
        return reply

    # ---------- listening ----------
    def _level_reporter(self, loop):
        """Mic loudness callback: runs on a reader thread, publishes on the loop."""
        def on_level(v):
            try:
                asyncio.run_coroutine_threadsafe(
                    self.bus.emit("level", v=round(v, 3)), loop)
            except RuntimeError:
                pass                              # loop closed during shutdown
        return on_level

    async def listen(self, hangup_check=None):
        """One hands-free listening turn. Returns the transcript, or ''."""
        self.listen_gate.reset()
        in_call = self._in_call()
        await self.states.set("listening")
        loop = asyncio.get_running_loop()
        on_level = self._level_reporter(loop)

        def should_stop():
            # stop early if the user taps stop, or (in a call) if it was hung up
            return self.listen_gate.stopped or (in_call and not self._in_call())

        if self.ears is not None:
            text = await self._listen_with_ears(loop, on_level, should_stop,
                                                in_call, hangup_check)
            if text is not None:
                return text                       # None means "fell back below"
        return await self._listen_with_board_vad(on_level, should_stop, in_call)

    async def _listen_with_ears(self, loop, on_level, should_stop, in_call, hangup_check):
        """Gemini Live. Returns the transcript, or None if it failed and we should fall back."""
        try:
            text = await self.ears.listen(
                self.board, loop, on_level=on_level, should_stop=should_stop,
                max_secs=LISTEN_MAX_SECS, silence_ms=EARS_SILENCE_MS,
                # In a call, give it the device hang-up fast-path and drop the per-turn
                # 'go' beep — a cue before every hands-free turn is just noise.
                hangup_check=(hangup_check if in_call else None), beep=not in_call)
        except Exception as e:
            await self.bus.emit("error",
                                msg="gemini ears failed (%s) — using fallback VAD" % e)
            return None
        await self.bus.emit("level", v=0)
        if not text:
            return ""
        await self.states.set("thinking")
        return text

    async def _listen_with_board_vad(self, on_level, should_stop, in_call):
        """Fallback: the board's energy VAD plus Whisper."""
        wav = scratch("rec_vad")
        try:
            res = await asyncio.to_thread(
                self.recorder.record_vad, wav, LISTEN_MAX_SECS, VAD_SILENCE_MS,
                VAD_START_TIMEOUT_MS, on_level, should_stop, not in_call)
            await self.bus.emit("level", v=0)
            if not res.get("heard"):
                return ""
            await self.states.set("thinking")
            return (await asyncio.to_thread(self.stt.transcribe, wav)) or ""
        finally:
            discard(wav)

    async def listen_ptt(self):
        """Press-to-talk capture: instant start, green reactive waves, Whisper decides."""
        self.listen_gate.reset()
        await self.states.set("listening")
        on_level = self._level_reporter(asyncio.get_running_loop())
        wav = scratch("rec_ptt")
        try:
            res = await asyncio.to_thread(
                self.recorder.record_ptt, wav, LISTEN_MAX_SECS, PTT_SILENCE_MS,
                on_level, lambda: self.listen_gate.stopped)
            await self.bus.emit("level", v=0)
            if res.get("dur", 0) < PTT_MIN_SECS:      # essentially nothing captured
                return ""
            await self.states.set("thinking")
            return (await asyncio.to_thread(self.stt.transcribe, wav)) or ""
        finally:
            discard(wav)

    # ---------- speaking ----------
    async def speak(self, lease, text, delivery=None):
        wav = await asyncio.to_thread(self.speech.synth, text, delivery)
        await self.states.set("speaking")         # audio is ready — the device speaks NOW
        try:
            await self.play(lease, wav)
        finally:
            discard(wav)

    async def speak_streaming(self, lease, text, delivery=None):
        """Speak the first sentence as soon as its audio exists, while the rest is still
        generating — so time-to-first-word is one short TTS call, not the whole reply.

        Checks the lease between clips, so a barge-in or hang-up drops the remainder.
        """
        clips = self.speech.plan(text)
        if len(clips) <= 1:
            await self.speak(lease, text, delivery)
            return
        head, tail = clips
        tail_task = asyncio.create_task(
            asyncio.to_thread(self.speech.synth, tail, delivery, "_1"))
        head_wav = await asyncio.to_thread(self.speech.synth, head, delivery, "_0")
        await self.states.set("speaking")
        try:
            await self.play(lease, head_wav)      # first words out fast
        finally:
            discard(head_wav)
        if lease.stopped:
            # asyncio.to_thread can't abort the in-flight TTS call, so let it finish in the
            # background and discard its clip. Cancelling only detaches the future — the
            # thread still writes the file, which would then leak.
            tail_task.add_done_callback(
                lambda t: discard(None if t.cancelled() or t.exception() else t.result()))
            return
        tail_wav = await tail_task
        try:
            await self.play(lease, tail_wav)
        finally:
            discard(tail_wav)

    async def play(self, lease, wav, fps=VIZ_FPS, punch=False):
        """Play a WAV on the board while streaming its loudness envelope to the browser.

        Interruptible: when the LEASE is cancelled we stop the visualiser and stop feeding
        the board, which drains its buffer and falls silent. Scoped to this activity, so
        silencing a timer can't stop unrelated music.
        """
        levels = await asyncio.to_thread(wav_levels, wav, fps, punch)
        with lease.streaming():
            play_task = asyncio.create_task(
                asyncio.to_thread(self.board.play_wav, wav, lambda: lease.stopped))
            dt = 1.0 / fps
            for level in levels:
                if lease.stopped:
                    break
                await self.bus.emit("level", v=round(level, 3))
                await asyncio.sleep(dt)
            await self.bus.emit("level", v=0)
            try:
                await play_task
            except Exception as e:
                await self.bus.emit("error", msg="play: %s" % e)

    # ---------- the speak_text tool's queued clip ----------
    def queue_speech(self, path):
        """Hold a Gemini clip to play after the spoken reply (the speak_text tool)."""
        self._pending_speech = path

    @property
    def speech_pending(self):
        return self._pending_speech is not None

    async def play_pending(self, lease):
        """Play the queued multilingual clip, if there is one.

        Runs under the caller's lease — it is part of the same turn, not a new claim.
        """
        if not self._pending_speech:
            return
        path, self._pending_speech = self._pending_speech, None
        try:
            await self.bus.emit("info", msg="🗣 multilingual voice")
            await self.states.set("speaking")
            await self.play(lease, path)
        except Exception as e:
            await self.bus.emit("error", msg="speak_text: %s" % e)
        finally:
            discard(path)


__all__ = ["TurnRunner"]
