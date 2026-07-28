"""Measure the state database, so "it won't affect the speed" is a number and not a hope.

Moving pending alerts out of `alerts.json` and adding long-term memory both put SQLite on paths
that used to be either a file rewrite or nothing at all. Three of those paths are worth measuring,
and only one of them is on the per-turn hot path:

  prompt_block      runs on EVERY turn and every tool round — the system prompt is rebuilt each
                    time. This is the one that must be genuinely cheap.
  alert write       one transaction per schedule/cancel/fire, replacing a full JSON rewrite.
  semantic search   only when the `recall` tool is called; a full scan of unit vectors in Python.

Each is compared against the thing it has to be small next to: the network round trips (STT, the
LLM, TTS) that dominate a turn, which are hundreds of milliseconds at their very best.

Usage:
    python scripts/bench_store.py            # default: a full 200-memory store
    python scripts/bench_store.py --n 1000   # past the cap, to see how it scales
"""
import argparse
import json
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.memory import MemoryStore                    # noqa: E402
from server.store import Database                        # noqa: E402

DIMS = 1536             # text-embedding-3-small
REPEATS = 200


def timed(label, fn, repeats=REPEATS, budget_ms=None):
    """Run fn `repeats` times, report median and p95 in milliseconds."""
    samples = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000)
    samples.sort()
    median = statistics.median(samples)
    p95 = samples[int(len(samples) * 0.95) - 1]
    verdict = ""
    if budget_ms:
        verdict = "  OK" if p95 < budget_ms else "  ** OVER BUDGET (%.0fms) **" % budget_ms
    print("  %-34s median %7.3f ms   p95 %7.3f ms%s" % (label, median, p95, verdict))
    return median


def fake_vectors(rng):
    """Random unit-ish vectors of the real width — the size is what costs, not the values."""
    return [rng.gauss(0, 1) for _ in range(DIMS)]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200, help="memories to populate (default: the cap)")
    args = ap.parse_args(argv)

    rng = random.Random(1234)
    tmp = tempfile.TemporaryDirectory()
    db = Database(Path(tmp.name) / "aria.db")
    db.setup()
    store = MemoryStore(db, embed=lambda texts: [fake_vectors(rng) for _ in texts],
                        limit=max(args.n, 200))

    print("populating %d memories with %d-dim vectors..." % (args.n, DIMS))
    for i in range(args.n):
        store.add("fact number %d about the user, worded like a real one" % i)
    size_kb = (Path(tmp.name) / "aria.db").stat().st_size / 1024
    print("database is %.0f KB\n" % size_kb)

    print("PER-TURN PATH (must be negligible — runs on every turn and tool round)")
    timed("prompt_block()", store.prompt_block, budget_ms=5)

    print("\nWRITE PATH (per schedule/cancel/fire, vs a full JSON rewrite)")
    alerts = [{"id": i, "fire_at": time.time() + i, "label": "timer %d" % i} for i in range(5)]

    def sqlite_write():
        with db.connect() as conn:
            conn.execute("DELETE FROM alerts")
            conn.executemany("INSERT INTO alerts (id, fire_at, label) VALUES (?, ?, ?)",
                             [(a["id"], a["fire_at"], a["label"]) for a in alerts])

    json_path = Path(tmp.name) / "alerts.json"

    def json_write():
        json_path.write_text(json.dumps({"seq": 5, "alerts": alerts}))

    sq = timed("5 alerts -> sqlite (new)", sqlite_write, budget_ms=20)
    js = timed("5 alerts -> alerts.json (old)", json_write)
    print("  %s" % ("sqlite is %.1fx the old cost" % (sq / js) if js else ""))

    print("\nRECALL PATH (only when the recall tool is called)")
    timed("search() semantic, %d rows" % args.n, lambda: store.search("what do I drink"),
          repeats=30, budget_ms=100)
    timed("search() word-match, %d rows" % args.n,
          lambda: MemoryStore(db).search("fact number 7"), repeats=30, budget_ms=100)

    print("\nFor scale: one STT/LLM/TTS round trip is 300-3000 ms. Everything above is noise.")
    tmp.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
