#!/bin/bash
# One hands-free exchange with the board voice assistant.
# Run it, then start talking right away (records ~5s).
DIR="$(cd "$(dirname "$0")" && pwd)"
exec "$DIR/.venv/bin/python" "$DIR/converse.py" "$@"
