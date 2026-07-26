#!/bin/bash
# Speak text on the board — streamed over WiFi (plays as it arrives, no flash copy).
# Usage:  ./say.sh "Hello, I can talk now"
set -e

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"
source "$DIR/board.conf"   # BOARD_IP, BOARD_PORT
TEXT="${*:-Hello. I am your E S P 32 audio board, and I can finally talk.}"

"$PY" "$DIR/tts.py" "$TEXT" "/tmp/board_tts.wav"       # OpenAI natural voice -> WAV
afconvert -f WAVE -d LEI16@16000 -c 1 "/tmp/board_tts.wav" "/tmp/board_speech.wav"
"$PY" "$DIR/stream_audio.py" play "$BOARD_IP" "$BOARD_PORT" "/tmp/board_speech.wav"
