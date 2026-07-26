#!/bin/bash
# Milestone 3a gate: record from the board mics and play it back / measure it.
# Run it, then SPEAK toward the board for the countdown.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"
source "$DIR/board.conf"

echo ">>> Recording 4 seconds — SAY SOMETHING NOW, close to the board..."
"$PY" "$DIR/stream_audio.py" rec "$BOARD_IP" "$BOARD_PORT" 4 "$DIR/mic_test.wav"

"$PY" - "$DIR/mic_test.wav" <<'PY'
import sys, wave, array
w = wave.open(sys.argv[1]); ch = w.getnchannels(); n = w.getnframes()
a = array.array('h'); a.frombytes(w.readframes(n))
L = a[0::ch]; R = a[1::ch] if ch > 1 else []
pk = lambda x: max(abs(v) for v in x) if x else 0
print("channels=%d frames=%d  Lpeak=%d  Rpeak=%d  (peak near 32767 = loud, near 0 = silent)"
      % (ch, n, pk(L), pk(R)))
PY

echo ">>> Playing back what the mic heard..."
afplay "$DIR/mic_test.wav"
echo ">>> Did you hear your own voice clearly?"
