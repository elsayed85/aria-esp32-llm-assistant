#!/usr/bin/env python3
"""Gemini Live "ears" for Aria — speech-aware VAD + live transcription.

The board is half-duplex (one I2S bus, one TCP socket), so this is used only for
the *listening* half of a turn: we stream the board mic to Gemini Live, which
gives us proper speech VAD (ignores non-speech noise) and a transcript. The
transcript then goes to Claude (the brain) and the reply is spoken with OpenAI —
Gemini's own audio output is discarded.

Requires GOOGLE_API_KEY in the environment and `google-genai`.

Self-test (no board — streams a WAV as if it were the mic):
    ./.venv/bin/python gemini_ears.py /tmp/gt.wav
"""
import asyncio
import audioop
import os
import threading
import time
import wave

from google import genai
from google.genai import types

from server import boardctl

MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.1-flash-live-preview")
_client = None


def _get_client():
    global _client
    if _client is None:
        _client = genai.Client(http_options={"api_version": "v1beta"})
    return _client


def _cfg(silence_ms):
    # AUDIO modality is required by the native-audio live model; we ignore the
    # generated audio and only read input_transcription + the end-of-speech turn.
    return {
        "response_modalities": ["AUDIO"],
        "input_audio_transcription": {},
        "realtime_input_config": {
            "automatic_activity_detection": {
                "disabled": False,
                "start_of_speech_sensitivity": types.StartSensitivity.START_SENSITIVITY_LOW,
                "end_of_speech_sensitivity": types.EndSensitivity.END_SENSITIVITY_LOW,
                "prefix_padding_ms": 200,
                "silence_duration_ms": silence_ms,
            }
        },
    }


async def _run(chunks, should_stop=None, max_secs=20, silence_ms=700, hangup_event=None):
    """Feed an async iterator of mono 16 kHz PCM to Gemini Live; return the
    transcript once the user stops speaking (Gemini VAD) or we're stopped.

    If `hangup_event` is set (a K2-hold on the device asked to hang up) we stop
    immediately rather than waiting for Gemini to commit end-of-speech."""
    transcript = []
    session_cm = _get_client().aio.live.connect(model=MODEL, config=_cfg(silence_ms))
    async with session_cm as session:
        _dbg = os.environ.get("GEM_DEBUG")
        sent = [0]

        async def pump():
            try:
                async for c in chunks:
                    if should_stop and should_stop():
                        break
                    await session.send_realtime_input(
                        audio=types.Blob(data=c, mime_type="audio/pcm;rate=16000"))
                    sent[0] += 1
                if _dbg:
                    print("PUMP DONE, sent=%d" % sent[0])
            except Exception as e:
                if _dbg:
                    print("PUMP ERROR after %d:" % sent[0], repr(e))
        pump_task = asyncio.create_task(pump())

        async def recv_loop():
            async for r in session.receive():
                if should_stop and should_stop():
                    return
                sc = getattr(r, "server_content", None)
                if _dbg:
                    it0 = getattr(sc, "input_transcription", None) if sc else None
                    print("RECV sc=%s sent=%d it=%r mt=%s tc=%s" % (
                        bool(sc), sent[0], (getattr(it0, "text", None) if it0 else None),
                        bool(getattr(sc, "model_turn", None)) if sc else None,
                        bool(getattr(sc, "turn_complete", None)) if sc else None))
                if not sc:
                    continue
                it = getattr(sc, "input_transcription", None)
                if it and getattr(it, "text", None):
                    transcript.append(it.text)
                # first model output (or explicit turn end) means the user finished
                if getattr(sc, "model_turn", None) or getattr(sc, "turn_complete", None):
                    return

        try:
            # Race the receive loop against a hard timeout (so a quiet/hung session can
            # never block the turn) AND an optional hang-up signal (K2-hold on the
            # device), so a hang-up returns instantly instead of waiting for the VAD.
            recv_task = asyncio.create_task(recv_loop())
            waiters = [recv_task]
            if hangup_event is not None:
                waiters.append(asyncio.create_task(hangup_event.wait()))
            _done, pending = await asyncio.wait(
                waiters, timeout=max_secs + 3, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
        finally:
            pump_task.cancel()
            try:
                await chunks.aclose()
            except Exception:
                pass
    return "".join(transcript).strip()


async def listen(loop, on_level=None, should_stop=None, max_secs=15, silence_ms=700,
                 hangup_check=None, beep=True):
    """Listen on the board mic via Gemini Live; return the transcript ('' if none).

    The board REC + buffering starts IMMEDIATELY (before the Gemini session finishes
    connecting) so the first words are never lost to session-setup latency; buffered
    audio drains to Gemini as soon as it's ready. On stream end (manual K2 stop or
    max_secs) we append trailing silence so Gemini's VAD commits promptly.

    `hangup_check()` (optional, sync) is run once when the board closes the mic stream
    (a K2 press/hold ends `do_record`). If it returns True the device asked to hang up,
    so we stop right away instead of waiting for Gemini's VAD — the caller then tears
    the call down. `beep=False` suppresses the board's per-turn 'go' beep (call mode)."""
    q = asyncio.Queue()
    stop = threading.Event()
    hangup_event = asyncio.Event()

    def reader():
        carry = b""
        try:
            with boardctl._LOCK:                       # own the board for the turn
                s = boardctl._conn()
                s.sendall(("REC %d %d\n" % (max_secs, 1 if beep else 0)).encode())
                while not stop.is_set():
                    try:
                        b = s.recv(4096)
                    except Exception:
                        break
                    if not b:                          # board stopped (K2 stop/hold / max_secs)
                        break
                    data = carry + b
                    n = len(data) - (len(data) % 4)     # whole stereo frames only
                    frame, carry = data[:n], data[n:]
                    if not frame:
                        continue
                    mono = audioop.tomono(frame, 2, 0.5, 0.5)
                    if on_level:
                        try:
                            v = audioop.rms(mono, 2) / 3500.0
                            on_level(1.0 if v > 1 else v ** 0.6)
                        except Exception:
                            pass
                    loop.call_soon_threadsafe(q.put_nowait, mono)
                try:
                    s.close()
                except Exception:
                    pass
            # Board freed the socket. If a K2-hold latched a hang-up, signal it so the
            # turn ends now (don't wait for Gemini to commit end-of-speech over the net).
            if hangup_check is not None:
                try:
                    if hangup_check():
                        stop.set()
                        loop.call_soon_threadsafe(hangup_event.set)
                except Exception:
                    pass
        finally:
            sil = b"\x00" * 640                          # 20ms of 16k mono silence
            for _ in range(40):                          # ~0.8s -> forces Gemini VAD to commit
                loop.call_soon_threadsafe(q.put_nowait, sil)
            loop.call_soon_threadsafe(q.put_nowait, None)   # sentinel

    threading.Thread(target=reader, daemon=True).start()    # REC starts NOW (buffers while Gemini connects)

    async def chunks():
        while True:
            c = await q.get()
            if c is None or (should_stop and should_stop()):
                break
            yield c

    try:
        return await _run(chunks(), should_stop, max_secs, silence_ms, hangup_event)
    finally:
        stop.set()


# ---------- standalone self-test (file source, no board) ----------
async def _file_chunks(path, pad_s=2.0):   # ample trailing silence so Gemini's VAD commits
    w = wave.open(path, "rb")
    pcm = w.readframes(w.getnframes())
    w.close()
    pcm += b"\x00" * int(16000 * 2 * pad_s)             # trailing silence -> VAD end
    for i in range(0, len(pcm), 640):                   # 20 ms of 16 k mono
        yield pcm[i:i + 640]
        await asyncio.sleep(0.02)


if __name__ == "__main__":
    import sys
    from pathlib import Path
    for _l in (Path(__file__).resolve().parent.parent / ".env").read_text().splitlines():
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            k, v = _l.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/gt.wav"
    t0 = time.time()
    txt = asyncio.run(_run(_file_chunks(path)))
    print("model     :", MODEL)
    print("transcript:", repr(txt))
    print("took      : %.1fs" % (time.time() - t0))
