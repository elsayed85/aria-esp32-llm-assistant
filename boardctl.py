"""Serialized TCP access to the ESP32 board voice/control server.

Every board transaction holds one lock, so the (single-threaded, turn-based)
board never gets two overlapping connections. All calls are blocking; the
dashboard runs them in a threadpool.
"""
import audioop
import socket
import struct
import threading
import time
import wave
from pathlib import Path

FS = 16000   # board mic/speaker sample rate

_conf = {}
for _l in (Path(__file__).parent / "board.conf").read_text().splitlines():
    if "=" in _l:
        k, v = _l.split("=", 1)
        _conf[k.strip()] = v.strip()

HOST = _conf.get("BOARD_IP", "192.168.178.117")
PORT = int(_conf.get("BOARD_PORT", "8888"))
_LOCK = threading.Lock()


def set_target(ip, port=8888):
    """Point control at a different board (ip:port), used by the device picker."""
    global HOST, PORT
    HOST, PORT = ip, int(port)


def _conn():
    return socket.create_connection((HOST, PORT), timeout=20)


def cmd(line):
    """Send a control command, return the one-line reply."""
    with _LOCK:
        s = _conn()
        try:
            s.sendall((line + "\n").encode())
            data = b""
            while b"\n" not in data:
                b = s.recv(256)
                if not b:
                    break
                data += b
        finally:
            s.close()
    return data.decode().strip()


def _wav_pcm(path):
    with open(path, "rb") as f:
        hdr = f.read(12)
        if hdr[0:4] != b"RIFF" or hdr[8:12] != b"WAVE":
            raise ValueError("not a WAV file")
        while True:
            ch = f.read(8)
            if len(ch) < 8:
                raise ValueError("no data chunk")
            cid, csize = ch[0:4], struct.unpack("<I", ch[4:8])[0]
            if cid == b"data":
                return f.read(csize)
            f.seek(csize + (csize & 1), 1)


def play_wav(path, should_stop=None):
    """Stream a WAV's PCM to the board speaker, in chunks so playback can be
    interrupted (hang-up / stop). TCP flow-control paces the send to roughly
    real time, so when `should_stop()` goes true we stop feeding and the board
    drains its ~1.25s buffer and falls silent."""
    pcm = _wav_pcm(path)
    with _LOCK:
        s = _conn()
        try:
            s.sendall(b"PLAY\n")
            mv = memoryview(pcm); i = 0; n = len(mv)
            while i < n:
                if should_stop and should_stop():
                    break
                j = min(i + 8192, n)
                try:
                    s.sendall(mv[i:j])
                except OSError:
                    break        # board closed the socket first (on-device barge-in / hang-up) — not an error
                i = j
        finally:
            s.close()
    return i


def stream_pcm(pcm, start=0, should_stop=None, on_offset=None, chunk=8192):
    """Stream raw 16 kHz mono 16-bit PCM to the board speaker starting at byte
    `start`, returning the byte offset reached. Unlike play_wav this takes bytes
    (not a file) and a start offset, so the music player can pause and resume from
    where it left off, skip, or stop. `on_offset(i)` reports progress for a
    now-playing bar; `should_stop()` true stops feeding (board drains + falls silent)."""
    mv = memoryview(pcm)
    n = len(mv)
    i = max(0, min(start, n))
    with _LOCK:
        s = _conn()
        try:
            s.sendall(b"PLAY\n")
            while i < n:
                if should_stop and should_stop():
                    break
                j = min(i + chunk, n)
                try:
                    s.sendall(mv[i:j])
                except OSError:
                    break        # board closed the socket (on-device barge-in / hang-up)
                i = j
                if on_offset:
                    on_offset(i)
        finally:
            s.close()
    return i


def rec_wav_vad(out, max_secs=15, silence_ms=900, start_timeout_ms=5000,
                on_level=None, should_stop=None, beep=True):
    """Record from the board mics, auto-stopping after `silence_ms` of quiet
    once speech has started (or at `max_secs`). We ask the board for `max_secs`
    and simply close the socket early — the board's record loop breaks cleanly.

    `on_level(v)` (v in 0..1) is called per ~50 ms window so the dashboard can
    show the live loudness of the speaker's voice. `should_stop()` lets the user
    end the turn early (tap the orb again). `beep=False` suppresses the board's
    'go' beep (used in call mode — a cue before every hands-free turn is noise).
    Returns {heard, dur}.
    """
    win = int(FS * 4 * 0.05)                 # 50 ms of stereo 16-bit audio
    MIN_LOUD = 6                             # need >=300ms of speech before we may endpoint
    START_MIN = 3                            # need >=150ms of sustained energy to START (ignore transient noise)
    windows, rmss = [], []
    noise = thr = thr_stop = None
    env = None; loud = 0; start_run = 0
    started = manual = False; start_idx = last_loud = 0
    with _LOCK:
        s = _conn(); s.settimeout(20)
        t0 = time.time(); done = False; buf = b""
        try:
            s.sendall(("REC %d %d\n" % (max_secs, 1 if beep else 0)).encode())
            while not done:
                if should_stop and should_stop():
                    manual = True; break
                try:
                    b = s.recv(4096)
                except Exception:
                    break
                if not b:
                    break
                buf += b
                while len(buf) >= win:
                    w, buf = buf[:win], buf[win:]
                    r = audioop.rms(w, 2)
                    idx = len(windows); windows.append(w); rmss.append(r)
                    env = r if env is None else env * 0.6 + r * 0.4   # smoothed energy
                    if on_level:
                        v = r / 3500.0
                        on_level(1.0 if v > 1 else v ** 0.6)
                    if noise is None and idx >= 6:            # calibrate to ambient
                        base = sorted(rmss[:6])[3]
                        noise = base; thr = max(base * 4.0, 350); thr_stop = max(base * 1.8, 150)
                    if thr is None:
                        continue
                    if not started:
                        if env > thr:                          # sustained energy, not a single blip
                            start_run += 1
                            if start_run >= START_MIN:
                                started = True; start_idx = max(0, idx - START_MIN + 1)
                                last_loud = idx; loud = START_MIN
                        else:
                            start_run = 0
                        if not started and (time.time() - t0) * 1000 > start_timeout_ms:
                            done = True; break
                    else:
                        # smoothed energy + a minimum amount of speech means a brief
                        # "hmm"/thinking pause won't cut you off mid-sentence.
                        if env > thr_stop:
                            last_loud = idx; loud += 1
                        elif loud >= MIN_LOUD and (idx - last_loud) * 50 >= silence_ms:
                            done = True; break
                    if time.time() - t0 >= max_secs:
                        done = True; break
        finally:
            s.close()
    if manual and not started and windows:    # user tapped stop — keep what we have
        started = True; start_idx = 0; last_loud = len(windows) - 1
    pcm = b"".join(windows[max(0, start_idx - 3):last_loud + 4]) if started else b""
    w = wave.open(out, "wb")
    w.setnchannels(2); w.setsampwidth(2); w.setframerate(FS)
    w.writeframes(pcm); w.close()
    return {"heard": started, "dur": len(pcm) / (FS * 4.0)}


def rec_ptt(out, max_secs=15, silence_ms=1200, on_level=None, should_stop=None, beep=True):
    """Push-to-talk record: the press IS the start, so capture from t0 (no start-energy
    gate that could reject quiet speech) and endpoint only on trailing silence, a talk
    re-press (board closes the stream), or max_secs. Return ALL captured audio and let
    Whisper decide — this is what makes press-to-talk reliably catch you.
    `beep=True` keeps the board's 'go' cue (single-tap talk needs it)."""
    win = int(FS * 4 * 0.05)                  # 50 ms of stereo 16-bit audio
    windows = []
    last_loud = -1
    heard = False
    with _LOCK:
        s = _conn(); s.settimeout(20)
        t0 = time.time(); done = False; buf = b""
        try:
            s.sendall(("REC %d %d\n" % (max_secs, 1 if beep else 0)).encode())
            while not done:
                if should_stop and should_stop():
                    break
                try:
                    b = s.recv(4096)
                except Exception:
                    break
                if not b:                     # board stopped (talk re-press / max_secs)
                    break
                buf += b
                while len(buf) >= win:
                    w, buf = buf[:win], buf[win:]
                    r = audioop.rms(w, 2)
                    idx = len(windows); windows.append(w)
                    if on_level:
                        v = r / 2500.0
                        on_level(1.0 if v > 1 else v ** 0.6)
                    if r > 500:               # some real sound -> arm the silence timer
                        last_loud = idx; heard = True
                    if not heard and (time.time() - t0) > 4.0:
                        done = True; break      # pressed but nothing said within 4s
                    if heard and (idx - last_loud) * 50 >= silence_ms:
                        done = True; break
                    if time.time() - t0 >= max_secs:
                        done = True; break
        finally:
            s.close()
    pcm = b"".join(windows)
    w = wave.open(out, "wb"); w.setnchannels(2); w.setsampwidth(2); w.setframerate(FS)
    w.writeframes(pcm); w.close()
    return {"heard": heard, "dur": len(pcm) / (FS * 4.0)}


def rec_wav(secs, out):
    """Record `secs` from the board mics into a stereo WAV file."""
    with _LOCK:
        s = _conn()
        try:
            s.sendall(("REC %d\n" % secs).encode())
            chunks = []
            while True:
                b = s.recv(4096)
                if not b:
                    break
                chunks.append(b)
        finally:
            s.close()
    pcm = b"".join(chunks)
    w = wave.open(out, "wb")
    w.setnchannels(2)
    w.setsampwidth(2)
    w.setframerate(16000)
    w.writeframes(pcm)
    w.close()
    return out
