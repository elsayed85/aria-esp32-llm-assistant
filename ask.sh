#!/bin/bash
# Milestone 2: ask Claude a question and have the board speak the answer.
# Usage:  ./ask.sh "what is the capital of France?"
set -e

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"

if [ -z "$1" ]; then
  echo "usage: ./ask.sh \"your question\""
  exit 1
fi

echo "You asked: $*"
echo "Thinking (asking Claude)..."
REPLY="$("$PY" "$DIR/assistant.py" "$@")"
echo "Claude: $REPLY"
echo "Speaking on the board..."
bash "$DIR/say.sh" "$REPLY"
