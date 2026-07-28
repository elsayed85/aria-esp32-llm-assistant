"""The one database. Every piece of state that has to outlive the process lives here.

Before this there was `alerts.json`, rewritten in full on every change, and a separate memory
file. Two formats, two failure modes, no way to ask a question that spanned both. Now there is one
SQLite file: pending alerts, long-term memories, and a small key/value table for counters.

What is deliberately **not** in here: the scratch WAVs under `server/audio/scratch`. Those are
audio blobs that get streamed to the board and handed to the OpenAI/Gemini SDKs by *path*. Putting
them in the database would mean copying every one of them out to a temp file before use — slower,
for no benefit. They're a cache, not state: losing them costs nothing.

### Speed

This replaces a JSON file rewrite with a transaction, so it is worth being precise about the cost:

* **WAL journalling** — writers don't block readers and a commit appends to a log instead of
  rewriting a page-for-page journal. This is the single biggest win over the old full-file rewrite.
* **`synchronous = NORMAL`** — a commit doesn't wait for the platform to flush the disk. In WAL
  mode that risks losing the *last few* commits to a power cut, never a corrupt database. For
  pending timers and remembered preferences that is the right trade: an `fsync` per alert write is
  milliseconds of latency to protect data that a JSON rewrite protected less well anyway.
* **one connection per thread, cached** — this one was measured rather than assumed, and the
  assumption was wrong. Opening and closing a connection per operation cost **2.1 ms**, while the
  insert-and-commit inside it cost **0.016 ms**: over 99% of a write was connection setup and
  teardown. SQLite connections can't be shared across threads and tools run on worker threads, so
  the fix is a thread-local cache — no lock, no shared handle, and the cost disappears.

Measured on this machine with `scripts/bench_store.py` (`make bench`), at the 200-memory cap:

    prompt_block()          0.010 ms  (per turn + per tool round — the only hot path)
    alert write             0.027 ms  (vs 0.092 ms for the alerts.json rewrite it replaced)
    semantic recall         21 ms     (only when the `recall` tool is called)
    word-match recall       0.6 ms    (the no-embeddings fallback)

So moving off JSON made the write path ~3x *faster* than the file it replaced, and nothing here is
within three orders of magnitude of the 300-3000 ms network round trips it sits between. The 21 ms
semantic scan is the only figure worth watching: it is pure-Python dot products and grows linearly
with the store, which is what `--n` in the benchmark is for.
"""
import sqlite3
import threading

#: Set once, at setup: WAL is recorded in the database header and persists, so re-issuing it on
#: every connection is pure overhead — it was measurably most of the cost of a small write.
SETUP_PRAGMAS = (
    "PRAGMA journal_mode = WAL",
)
#: Per-connection, because these are connection state rather than file state.
PRAGMAS = (
    "PRAGMA synchronous = NORMAL",
    "PRAGMA foreign_keys = ON",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    text      TEXT NOT NULL COLLATE NOCASE UNIQUE,
    at        REAL NOT NULL,
    embedding BLOB
);
CREATE INDEX IF NOT EXISTS memories_at ON memories (at DESC);

CREATE TABLE IF NOT EXISTS alerts (
    id      INTEGER PRIMARY KEY,
    fire_at REAL NOT NULL,
    label   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS alerts_fire_at ON alerts (fire_at);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class Database:
    """A SQLite file, its schema, and connections configured the same way every time.

    Passed to the stores rather than constructed by them, so a test gets one temp database that
    everything shares — which is also what makes "one database" true rather than aspirational.
    """

    def __init__(self, path):
        self.path = path
        self.ready = False
        #: one cached connection per thread — see the note on write cost in the module docstring
        self._local = threading.local()

    def setup(self):
        """Create the file and schema. Safe to call repeatedly; never raises.

        A database we can't open is survivable — alerts still fire within the running process and
        memory still works for the conversation, they just don't outlive a restart. That is much
        better than refusing to start.
        """
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.connect() as conn:
                for pragma in SETUP_PRAGMAS:
                    conn.execute(pragma)
                conn.executescript(SCHEMA)
            self.ready = True
        except (OSError, sqlite3.Error) as e:
            print("state database unavailable (%s); nothing will persist" % e)
            self.ready = False
        return self.ready

    def connect(self):
        """This thread's connection, opened once and kept.

        Callers use it as ``with db.connect() as conn:``. That is sqlite3's **transaction**
        context manager — it commits on success and rolls back on an exception, and it does *not*
        close the connection — so caching here is transparent to every call site.
        """
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.path), timeout=5)
            conn.row_factory = sqlite3.Row
            for pragma in PRAGMAS:
                conn.execute(pragma)
            self._local.conn = conn
        return conn

    def close(self):
        """Drop this thread's cached connection. For tests that delete the file underneath us."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.conn = None

    # ---------- small helpers the stores share ----------
    def query(self, sql, args=()):
        """Rows as dicts, or [] if the database is unreachable."""
        try:
            with self.connect() as conn:
                return [dict(r) for r in conn.execute(sql, args)]
        except sqlite3.Error:
            return []

    def execute(self, sql, args=()):
        """Run one statement. Returns True if it committed."""
        try:
            with self.connect() as conn:
                conn.execute(sql, args)
            return True
        except sqlite3.Error as e:
            print("state write failed: %s" % e)
            return False

    def get_meta(self, key, default=0):
        rows = self.query("SELECT value FROM meta WHERE key = ?", (key,))
        if not rows:
            return default
        try:
            return int(rows[0]["value"])
        except (TypeError, ValueError):
            return default

    def set_meta(self, key, value):
        return self.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


__all__ = ["Database", "SCHEMA", "PRAGMAS", "SETUP_PRAGMAS"]
