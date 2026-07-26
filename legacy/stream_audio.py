#!/usr/bin/env python3
"""Mac-side client for the board voice server (voice_server.py).

  python stream_audio.py play <host> <port> <file.wav | --sine>   # speak on board
  python stream_audio.py rec  <host> <port> <secs> <out.wav>      # record from board mics
"""
import math
import socket
import struct
import sys
import wave


def wav_pcm(path):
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


def sine(seconds=2.0, freq=1000, fs=16000, amp=15000):
    n = int(fs * seconds)
    buf = bytearray(2 * n)
    for i in range(n):
        struct.pack_into("<h", buf, 2 * i, int(amp * math.sin(2 * math.pi * freq * i / fs)))
    return bytes(buf)


def play(host, port, arg):
    pcm = sine() if arg == "--sine" else wav_pcm(arg)
    print("PLAY %d bytes (~%.1fs) -> %s:%d" % (len(pcm), len(pcm) / 32000.0, host, port))
    s = socket.create_connection((host, port), timeout=10)
    try:
        s.sendall(b"PLAY\n")
        s.sendall(pcm)
    finally:
        s.close()
    print("done")


def rec(host, port, secs, out):
    print("REC %ds from %s:%d ..." % (secs, host, port))
    s = socket.create_connection((host, port), timeout=secs + 15)
    chunks = []
    try:
        s.sendall(("REC %d\n" % secs).encode())
        while True:
            b = s.recv(4096)
            if not b:
                break
            chunks.append(b)
    finally:
        s.close()
    pcm = b"".join(chunks)
    w = wave.open(out, "wb")
    w.setnchannels(2)   # board streams stereo (mic1=L, mic2=R)
    w.setsampwidth(2)
    w.setframerate(16000)
    w.writeframes(pcm)
    w.close()
    print("saved %s (%d bytes, ~%.1fs)" % (out, len(pcm), len(pcm) / 32000.0))


def cmd(host, port, line):
    s = socket.create_connection((host, port), timeout=10)
    data = b""
    try:
        s.sendall((line + "\n").encode())
        while b"\n" not in data:
            b = s.recv(256)
            if not b:
                break
            data += b
    finally:
        s.close()
    print(data.decode().strip())


def main():
    mode, host, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
    if mode == "play":
        play(host, port, sys.argv[4])
    elif mode == "rec":
        rec(host, port, int(sys.argv[4]), sys.argv[5])
    elif mode == "cmd":
        cmd(host, port, sys.argv[4])
    else:
        sys.exit("mode must be 'play', 'rec', or 'cmd'")


if __name__ == "__main__":
    main()
