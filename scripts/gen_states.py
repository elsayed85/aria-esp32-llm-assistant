"""Generate states_gen.py (the firmware's ring colours / auto-revert / valid state
names) from the server state contract in server/states.py — the single source of truth.

Keeps the device ring in lockstep with the dashboard: change a state's colour once in
server/states.py, regenerate, reflash. The firmware imports the generated module; if it's
absent on the board the ring simply degrades to the idle rainbow (never crashes).

Usage:
    python scripts/gen_states.py           # (re)write states_gen.py
    python scripts/gen_states.py --check   # exit 1 if the committed file is stale (CI)
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import states  # noqa: E402  (needs ROOT on the path first)

OUT = ROOT / "firmware" / "states_gen.py"


def render():
    c = states.contract()
    rgb = {n: tuple(d["rgb"]) for n, d in c.items()}
    board = tuple(sorted(n for n, d in c.items() if d["board"]))
    revert = {n: d["revert_ms"] for n, d in c.items() if d["revert_ms"]}
    out = ["# AUTO-GENERATED from server/states.py by scripts/gen_states.py — DO NOT EDIT.",
           "# Regenerate with: make check-states",
           "STATE_RGB = {"]
    out += ["    %r: %r," % (n, rgb[n]) for n in sorted(rgb)]
    out += ["}", "BOARD_STATES = %r" % (board,), "REVERT_MS = {"]
    out += ["    %r: %r," % (n, revert[n]) for n in sorted(revert)]
    out += ["}", ""]
    return "\n".join(out)


if __name__ == "__main__":
    content = render()
    if "--check" in sys.argv:
        current = OUT.read_text() if OUT.exists() else ""
        if current != content:
            print("states_gen.py is STALE — run `make check-states` to regenerate + commit.")
            sys.exit(1)
        print("states_gen.py is up to date.")
    else:
        OUT.write_text(content)
        print("wrote", OUT.relative_to(ROOT))
