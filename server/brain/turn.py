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
from server.brain.llm import CUE, CUE_GRACE_CHARS

#: Streamed reply fragments are coalesced to at least this many characters before being pushed
#: to the browser. The model's deltas can be a few characters each, and one WebSocket frame per
#: delta is a few hundred frames a reply for no visible benefit.
DELTA_CHARS = 20

LISTEN_MAX_SECS = 15
VAD_SILENCE_MS = 1300         # trailing silence before a hands-free turn is finished
EARS_SILENCE_MS = 700         # Gemini commits faster, so it needs less
VAD_START_TIMEOUT_MS = 6000   # give up waiting for speech to begin
PTT_SILENCE_MS = 900          # trailing silence that ends a press-to-talk turn. Not lower: with
#                               transcription now overlapping this wait (EarlyTranscript), the
#                               transcript lands at max(this, hint + STT) and STT is ~1-1.3 s — so
#                               shortening it further buys nothing and only risks clipping a pause.
PTT_MIN_SECS = 0.4            # below this, nothing was really captured
VIZ_FPS = 30


class EarlyHead:
    """The reply's first sentence, being synthesised while the model still writes the rest.

    This is the whole point of streaming the LLM: text-to-speech for sentence one used to start
    only once the *entire* reply had been generated, so a long answer paid its full generation
    time before the device made a sound. Now the first sentence goes to TTS the moment it's
    complete, and the two run concurrently.

    The clip is only used if it still matches the planned first clip of the finished reply. It
    might not — the model can be cut off, a tool round can change course, or the API can fail and
    hand back the offline reply — so a mismatch is expected occasionally and simply falls back to
    synthesising normally. What must not happen is the orphaned clip leaking, hence
    :meth:`abandon`.
    """

    def __init__(self, speech, loop):
        self.speech = speech
        self.loop = loop
        self.sentence = None
        self.future = None

    def start(self, sentence, delivery):
        """Begin synthesis. Called from the brain's worker thread, so it must not block."""
        self.sentence = sentence
        try:
            self.future = asyncio.run_coroutine_threadsafe(
                asyncio.to_thread(self.speech.synth, sentence, delivery, "_0"), self.loop)
        except RuntimeError:
            self.future = None          # loop closed mid-turn (shutdown): nothing to do
        return self.future

    def matches(self, clip):
        return self.future is not None and self.sentence == clip

    async def wav(self):
        return await asyncio.wrap_future(self.future)

    def abandon(self):
        """Let the in-flight synthesis finish, then bin its file.

        Cancelling only detaches the future — the worker thread still writes the WAV, which would
        then sit in the scratch dir forever. Same reasoning as the tail clip below.
        """
        future, self.future = self.future, None
        if future is None:
            return
        future.add_done_callback(
            lambda f: discard(None if f.cancelled() or f.exception() else f.result()))


class EarlyTranscript:
    """The utterance transcribed during the endpoint wait, so it's ready when the turn ends.

    Endpointing costs a fixed wait — nearly a second of silence to be sure the speaker has
    finished — and that wait used to be dead time before transcription even started. Measured, the
    two stages were ~900 ms of waiting followed by ~1000-2100 ms of transcribing, entirely serial.

    Now the recorder hints as soon as the silence looks like an ending, and this transcribes what
    it has while the recorder keeps waiting. The two overlap, so the transcript is typically in
    hand the moment the turn closes.

    It is only ever an optimisation. If speech resumed after the hint the recorder says so and the
    result is thrown away; if the call fails, the caller transcribes the real file as before. The
    cost of a wasted guess is one short STT request.
    """

    def __init__(self, stt, loop):
        self.stt = stt
        self.loop = loop
        self.path = None
        self.future = None

    def start(self, path):
        """Kick off transcription. Called from the recorder's thread, so it must not block."""
        self.path = path
        try:
            self.future = asyncio.run_coroutine_threadsafe(
                asyncio.to_thread(self.stt.transcribe, path), self.loop)
        except RuntimeError:
            self.future = None          # loop closed mid-turn (shutdown)

    async def text(self):
        """The head-start transcript, or None if there wasn't one / it failed."""
        if self.future is None:
            return None
        try:
            return await asyncio.wrap_future(self.future)
        except Exception:
            return None

    def abandon(self):
        """Stop caring about the result. The request is already in flight; let it land."""
        self.future = None

    def cleanup(self):
        discard(self.path)
        self.path = None


class TurnRunner:
    """Runs turns. Holds no state of its own beyond the queued multilingual clip."""

    def __init__(self, brain, speech, stt, recorder, board, bus, states, floor,
                 listen_gate, player, ears=None, in_call=None, debug=None, activity=None):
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
        # The dashboard's narrator (server/pipeline.py). This class runs the stages that were
        # previously invisible — the endpoint wait, the speculative transcript, the early head
        # clip — so it's the one that has anything interesting to say. Optional and inert.
        self.activity = activity
        self._pending_speech = None               # wav queued by the speak_text tool

    # ---------- narration ----------
    def _step(self, name):
        return None if self.activity is None else self.activity.step_start(name)

    def _step_end(self, name, token, **meta):
        if self.activity is not None and token is not None:
            self.activity.step_end(name, token, **meta)

    # ---------- a full turn ----------
    async def respond(self, text):
        """Think, speak, then start any music the tools queued.

        Holds the floor for the WHOLE turn, LLM time included, so a typed message can't
        interleave with the call loop and corrupt the conversation history. The device only
        counts as *streaming* while audio is really playing, which is what the telemetry
        poller and the busy responses check.
        """
        if self.activity is not None:
            # A spoken turn was opened by listen(); a typed one starts here.
            self.activity.ensure_turn("typed")
        async with self.floor.claim(sess.SPEECH) as lease:
            loop = asyncio.get_running_loop()
            # The reply is streamed for two independent reasons: the first sentence goes to TTS
            # as soon as it exists (EarlyHead), and the browser sees the text appear as it is
            # generated rather than being animated once it is all here.
            head = EarlyHead(self.speech, loop)
            reply, delivery = await asyncio.to_thread(
                self.brain.reply, text, head.start, self._delta_reporter(loop))
            await self.bus.emit("reply", text=reply)
            # Stay in "thinking" while the reply's TTS generates — the device is silent
            # then. speak/speak_streaming flip to "speaking" the moment audio actually
            # starts, so the caption matches what the device is doing.
            try:
                await self.speak_streaming(lease, reply, delivery, head=head)
            except Exception as e:
                head.abandon()
                await self.bus.emit("error", msg="speak: %s" % e)
            await self.play_pending(lease)
        if self.activity is not None:
            self.activity.end_turn()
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

    def _delta_reporter(self, loop):
        """Streamed reply fragments → the browser, coalesced and with the cue stripped.

        Runs on the brain's worker thread, publishes on the loop — same shape as the mic level
        reporter above. Two things it has to do beyond forwarding:

        * **coalesce.** The model's deltas can be a couple of characters each, and one WebSocket
          frame per delta is hundreds of frames a reply for no visible benefit.
        * **hide the delivery cue.** ``((friendly and informative))`` is an instruction to the
          voice, not part of the reply. Streaming it raw made it flash in the transcript for half
          a second before the final text replaced it — caught by watching a real turn, not by any
          unit test. So nothing is emitted until the cue has closed (or enough prose has gone by
          to prove there isn't one), and then only what follows it.
        """
        buffered = []                             # text held back while the cue is undecided
        pending = []                              # text cleared for sending, awaiting coalescing
        state = {"open": False}                   # has the cue been resolved?

        def flush():
            chunk, pending[:] = "".join(pending), []
            if not chunk:
                return
            try:
                asyncio.run_coroutine_threadsafe(
                    self.bus.emit("reply_delta", text=chunk), loop)
            except RuntimeError:
                pass                              # loop closed during shutdown

        def on_delta(text):
            if not state["open"]:
                buffered.append(text)
                whole = "".join(buffered)
                m = CUE.search(whole)
                if m:
                    body = whole[m.end():]        # everything after the cue is the reply
                elif len(whole) < CUE_GRACE_CHARS or "((" in whole:
                    return                        # a cue may still be coming, or is unterminated
                else:
                    body = whole                  # no cue in this reply
                state["open"] = True
                buffered[:] = []
                if not body:
                    return
                text = body
            pending.append(text)
            if sum(len(p) for p in pending) >= DELTA_CHARS:
                flush()

        return on_delta

    async def listen(self, hangup_check=None):
        """One hands-free listening turn. Returns the transcript, or ''."""
        self.listen_gate.reset()
        in_call = self._in_call()
        if self.activity is not None:
            self.activity.begin_turn("call" if in_call else "orb")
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
        step = self._step("listen")
        try:
            text = await self.ears.listen(
                self.board, loop, on_level=on_level, should_stop=should_stop,
                max_secs=LISTEN_MAX_SECS, silence_ms=EARS_SILENCE_MS,
                # In a call, give it the device hang-up fast-path and drop the per-turn
                # 'go' beep — a cue before every hands-free turn is just noise.
                hangup_check=(hangup_check if in_call else None), beep=not in_call)
        except Exception as e:
            # Worth showing as its own outcome: "ears failed, fell back" is a different story
            # from "you said nothing", and the two used to look identical on the dashboard.
            self._step_end("listen", step, via="ears", failed=True)
            await self.bus.emit("error",
                                msg="gemini ears failed (%s) — using fallback VAD" % e)
            return None
        await self.bus.emit("level", v=0)
        # Gemini transcribes as it listens, so there is no separate transcribe stage here —
        # which is precisely the thing this path buys, and now the timeline shows it.
        self._step_end("listen", step, via="ears", heard=bool(text))
        if not text:
            return ""
        await self.states.set("thinking")
        return text

    async def _listen_with_board_vad(self, on_level, should_stop, in_call):
        """Fallback: the board's energy VAD plus Whisper."""
        wav = scratch("rec_vad")
        listen = self._step("listen")
        try:
            res = await asyncio.to_thread(
                self.recorder.record_vad, wav, LISTEN_MAX_SECS, VAD_SILENCE_MS,
                VAD_START_TIMEOUT_MS, on_level, should_stop, not in_call)
            await self.bus.emit("level", v=0)
            heard = bool(res.get("heard"))
            self._step_end("listen", listen, via="vad", heard=heard)
            if not heard:
                return ""
            await self.states.set("thinking")
            # Serial here, unlike the press-to-talk path below: nothing hinted that the
            # utterance was ending, so there was no window to transcribe into.
            stt = self._step("transcribe")
            text = (await asyncio.to_thread(self.stt.transcribe, wav)) or ""
            self._step_end("transcribe", stt, speculative=False)
            return text
        finally:
            discard(wav)

    async def listen_ptt(self):
        """Press-to-talk capture: instant start, green reactive waves, Whisper decides.

        Transcription overlaps the endpoint wait (see :class:`EarlyTranscript`), so the two
        stages that used to run back to back now run together.
        """
        self.listen_gate.reset()
        if self.activity is not None:
            self.activity.begin_turn("button")
        await self.states.set("listening")
        loop = asyncio.get_running_loop()
        on_level = self._level_reporter(loop)
        wav = scratch("rec_ptt")
        early = EarlyTranscript(self.stt, loop)
        listen = self._step("listen")
        try:
            res = await asyncio.to_thread(
                self.recorder.record_ptt, wav, LISTEN_MAX_SECS, PTT_SILENCE_MS,
                on_level, lambda: self.listen_gate.stopped, True,
                scratch("rec_hint"), early.start)
            await self.bus.emit("level", v=0)
            heard = res.get("dur", 0) >= PTT_MIN_SECS
            self._step_end("listen", listen, via="ptt", heard=heard)
            if not heard:                             # essentially nothing captured
                early.abandon()
                return ""
            await self.states.set("thinking")
            stt = self._step("transcribe")
            if res.get("hint_valid"):
                # No speech resumed after the hint, so the head start covers the whole utterance.
                text = await early.text()
                if text is not None:
                    self._debug("[STT] used the head-start transcript")
                    # The speculative hit is the whole point of this path and has never been
                    # visible anywhere but a debug line. Marked, so the timeline can show a
                    # near-zero transcribe stage and say why it was near zero.
                    self._step_end("transcribe", stt, speculative=True)
                    return text
            early.abandon()
            text = (await asyncio.to_thread(self.stt.transcribe, wav)) or ""
            self._step_end("transcribe", stt, speculative=False)
            return text
        finally:
            early.cleanup()
            discard(wav)

    # ---------- speaking ----------
    async def speak(self, lease, text, delivery=None):
        voice = self._step("voice")
        wav = await asyncio.to_thread(self.speech.synth, text, delivery)
        self._step_end("voice", voice, clips=1)
        await self.states.set("speaking")         # audio is ready — the device speaks NOW
        try:
            await self.play(lease, wav)
        finally:
            discard(wav)

    async def speak_streaming(self, lease, text, delivery=None, head=None):
        """Speak the first sentence as soon as its audio exists, while the rest is still
        generating — so time-to-first-word is one short TTS call, not the whole reply.

        ``head`` is an :class:`EarlyHead` whose synthesis began *during* generation. When it
        matches the planned first clip its audio is already in flight and nothing is synthesised
        twice; when it doesn't, it's binned and this behaves exactly as it did before.

        Checks the lease between clips, so a barge-in or hang-up drops the remainder.
        """
        clips = self.speech.plan(text)
        if len(clips) <= 1:
            if head is not None:
                head.abandon()          # one clip: the head IS the whole reply, resynthesised
            await self.speak(lease, text, delivery)
            return
        head_text, tail = clips
        if head is not None and not head.matches(head_text):
            head.abandon()
            head = None
        voice = self._step("voice")
        tail_task = asyncio.create_task(
            asyncio.to_thread(self.speech.synth, tail, delivery, "_1"))
        head_wav = None
        if head is not None:
            try:
                head_wav = await head.wav()
            except Exception as e:
                self._debug("[TTS] early head failed (%s); synthesising normally" % e)
        # `early` says whether the first clip's audio was already in flight when the reply
        # finished generating — a hit means time-to-first-word was one short wait instead of a
        # whole synthesis, and it's the other half of the latency work nobody could see.
        self._step_end("voice", voice, clips=2, early=head_wav is not None)
        if head_wav is None:
            head_wav = await asyncio.to_thread(self.speech.synth, head_text, delivery, "_0")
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
        step = self._step("speak")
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
            # `cut` marks a barge-in or hang-up: the clip stopped short rather than finishing.
            self._step_end("speak", step, cut=lease.stopped)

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
