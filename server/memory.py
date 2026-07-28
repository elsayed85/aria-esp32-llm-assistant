"""Long-term memory: the handful of things the assistant should still know next week.

The conversation history in :class:`~server.brain.llm.Brain` is deliberately bounded — it keeps
the last ``max_turns`` exchanges and drops the rest, because an unbounded transcript costs money
and latency on every single turn and eventually gets rejected outright. That bound is right for a
transcript and wrong for facts: "I drink tea, not coffee" should outlive twenty turns, a restart,
and the BOOT button.

So this is a separate, much smaller store with different rules:

* **it survives everything** — SQLite on disk, untouched by ``forget()``, which clears the
  *conversation* and not what the assistant knows about you;
* **the newest few are always in the system prompt**, so the model acts on them without having to
  think to look them up — a memory the model must remember to query is one it will forget to use;
* **recall is semantic**, so "what do I drink?" finds "prefers tea over coffee" without sharing a
  single word with it;
* **writes are deduplicated**, because being told the same preference three times should not cost
  three slots in the prompt.

### Why SQLite and not a vector database

Embeddings are what make recall semantic; a database is only where you keep them. This store is
capped at a couple of hundred short facts, and at that size every vector index degenerates to a
sequential scan anyway — so the scan happens here, in Python, over vectors normalised at write
time (which turns cosine similarity into a plain dot product). A few hundred dot products of 1536
floats is a millisecond or two, it needs no service running, and it cannot fail because something
else is down. The :meth:`search` interface is the seam: moving this to pgvector later changes this
one method and nothing above it.

### Degradation

Embedding needs a network call, so it is treated as an optimisation, never a requirement. If the
embedder is missing or failing, ``add`` still stores the fact (with no vector) and ``search``
falls back to word matching. Memory is never a single point of failure for a conversation, and
vectors that failed to be computed are backfilled opportunistically on the next search.
"""
import math
import sqlite3
import time
from array import array

#: how many of the newest memories ride along in every system prompt
INJECT = 3
#: hard cap on the store; oldest are dropped past this
LIMIT = 200
#: memories longer than this are truncated — a fact, not an essay
MAX_CHARS = 300
#: OpenAI's small embedding model: 1536 dims, cheap, and far better than we need for one-liners
EMBED_MODEL = "text-embedding-3-small"
#: below this cosine similarity a "match" is noise. Tuned to be generous: a miss here means the
#: assistant claims to know nothing, which is worse than one loosely-related fact.
MIN_SIMILARITY = 0.25
#: most rows a semantic search returns
TOP_K = 20


def _pack(vec):
    """A unit-normalised float32 blob, so similarity is a dot product at read time."""
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return array("f", [x / norm for x in vec]).tobytes()


def _unpack(blob):
    v = array("f")
    v.frombytes(blob)
    return v


class MemoryStore:
    """Durable facts, newest-first, with the newest few exposed as prompt text.

    Takes the shared :class:`~server.store.Database` rather than a path of its own: memories and
    pending alerts belong in one file, and one owner of the schema means one place to change it.
    Safe to use from any thread — every operation takes its own short-lived connection.
    """

    def __init__(self, db, embed=None, inject=INJECT, limit=LIMIT):
        self.db = db
        #: ``embed(list[str]) -> list[list[float]]``, or None. Never called on the hot path of a
        #: turn — only when a memory is written or explicitly searched.
        self.embed = embed
        self.inject = inject
        self.limit = limit

    # ---------- storage ----------
    def _rows(self, vectors=False, limit=None):
        """Memories newest-first. ``vectors`` decides whether the blobs come along.

        They usually shouldn't. A 1536-dim vector is 6 KB, so a full store is over a megabyte of
        blobs — and :meth:`prompt_block` runs on *every turn and every tool round* to render three
        short strings. Reading the whole table to do that was the one place in here where the
        storage choice could have shown up as latency. Only the semantic search needs the vectors.
        """
        cols = "id, text, at, embedding" if vectors else "id, text, at"
        sql = "SELECT %s FROM memories ORDER BY at DESC" % cols
        if limit:
            sql += " LIMIT %d" % int(limit)
        return self.db.query(sql)

    # ---------- writing ----------
    def add(self, text):
        """Store one fact and return it, or None if there was nothing to store.

        A repeat of something already known refreshes its timestamp rather than duplicating it,
        so being reminded of a preference moves it back to the front of the prompt instead of
        crowding the prompt with copies.
        """
        text = " ".join(str(text or "").split())[:MAX_CHARS]
        if not text:
            return None
        blob = self._embed_one(text)
        now = time.time()
        try:
            with self.db.connect() as conn:
                # The UNIQUE COLLATE NOCASE index is what makes this a dedupe rather than an
                # append. COALESCE keeps an existing vector if this write couldn't compute one.
                conn.execute(
                    "INSERT INTO memories (text, at, embedding) VALUES (?, ?, ?) "
                    "ON CONFLICT(text) DO UPDATE SET at=excluded.at, "
                    "embedding=COALESCE(excluded.embedding, memories.embedding)",
                    (text, now, blob))
                self._trim(conn)
                row = conn.execute("SELECT id, text, at FROM memories WHERE text = ?",
                                   (text,)).fetchone()
                return dict(row) if row else None
        except sqlite3.Error as e:
            print("memory write failed: %s" % e)
            return None

    def _trim(self, conn):
        """Keep the newest `limit` rows. A cap, so a runaway tool loop can't fill the disk."""
        conn.execute("DELETE FROM memories WHERE id NOT IN "
                     "(SELECT id FROM memories ORDER BY at DESC LIMIT ?)", (self.limit,))

    def forget(self, which):
        """Drop one memory by id or by a substring of its text. Returns what went, or None."""
        item = self._find(which)
        if item is None:
            return None
        if not self.db.execute("DELETE FROM memories WHERE id = ?", (item["id"],)):
            return None
        return item

    def clear(self):
        """Drop everything. Returns how many went."""
        items = self._rows()
        if not self.db.execute("DELETE FROM memories"):
            return 0
        return len(items)

    # ---------- reading ----------
    @property
    def items(self):
        """Every memory, newest first — the plain list callers and tests reason about.

        Without the vectors: nothing above this class has any use for them.
        """
        return self._rows()

    def recent(self, n=None):
        return self.items[:n] if n else self.items

    def search(self, query):
        """Memories relevant to ``query``, best first. Empty query lists everything.

        Semantic when embeddings are working, word-wise when they aren't — the fallback matters
        because the alternative is telling the user you remember nothing, which is a lie.
        """
        query = str(query or "").strip()
        if not query:
            return self.items
        rows = self._rows(vectors=True)
        if not rows:
            return []
        hits = self._semantic(query, rows)
        return hits if hits is not None else self._wordwise(query, rows)

    def _semantic(self, query, rows):
        """Ranked hits, or None if embeddings are unavailable (so the caller can fall back)."""
        qvec = self._embed_one(query)
        if qvec is None:
            return None
        self._backfill(rows)
        q = _unpack(qvec)
        scored = []
        for r in rows:
            if not r.get("embedding"):
                continue
            v = _unpack(r["embedding"])
            if len(v) != len(q):
                continue                      # a vector from a different model: ignore it
            score = sum(a * b for a, b in zip(q, v))    # both unit-length -> cosine
            if score >= MIN_SIMILARITY:
                scored.append((score, r))
        if not scored:
            # Embeddings worked but nothing was close enough. Try words before giving up: an
            # exact term the model used should always win, whatever the vectors think.
            return self._wordwise(query, rows) or []
        scored.sort(key=lambda s: s[0], reverse=True)
        return [{k: r[k] for k in ("id", "text", "at")} for _, r in scored[:TOP_K]]

    @staticmethod
    def _wordwise(query, rows):
        """Rows containing every word of the query — the no-embeddings path.

        Word-wise rather than substring so "tea morning" finds "I drink tea in the morning".
        """
        words = query.lower().split()
        return [{k: r[k] for k in ("id", "text", "at")} for r in rows
                if all(w in r["text"].lower() for w in words)]

    def prompt_block(self):
        """The newest memories as a system-prompt fragment, or "" when there are none.

        Phrased as standing knowledge rather than a transcript, and with an explicit instruction
        not to recite it — otherwise the model opens with "I remember you like tea!", which is
        exactly the wrong texture for something it is supposed to simply *know*.
        """
        top = self._rows(limit=self.inject)      # the ONLY query on the per-turn path
        if not top:
            return ""
        lines = "; ".join(i["text"] for i in top)
        return (" Things you already know about the user from earlier conversations: %s."
                " Treat these as background knowledge — use them when relevant, but do not"
                " recite them or mention that you remembered them." % lines)

    # ---------- embeddings ----------
    def _embed_one(self, text):
        """A packed unit vector for one string, or None if embedding isn't available."""
        if self.embed is None:
            return None
        try:
            vecs = self.embed([text])
        except Exception as e:                # any SDK/network/stub failure is non-fatal
            print("embedding failed (%s); memory falls back to word matching" % e)
            return None
        if not vecs or not vecs[0]:
            return None
        return _pack(vecs[0])

    def _backfill(self, rows):
        """Embed any rows stored while embeddings were unavailable, in one batch."""
        missing = [r for r in rows if not r.get("embedding")]
        if not missing or self.embed is None:
            return
        try:
            vecs = self.embed([r["text"] for r in missing])
        except Exception:
            return
        try:
            with self.db.connect() as conn:
                for r, vec in zip(missing, vecs):
                    if vec:
                        r["embedding"] = _pack(vec)
                        conn.execute("UPDATE memories SET embedding = ? WHERE id = ?",
                                     (r["embedding"], r["id"]))
        except sqlite3.Error:
            pass

    # ---------- internals ----------
    def _find(self, which):
        """By id first ("forget number 2"), then by substring — same shape as cancel_alert."""
        which = str(which or "").strip()
        if not which:
            return None
        try:
            aid = int(which.lstrip("#"))
        except ValueError:
            aid = None
        items = self.items
        if aid is not None:
            hit = next((i for i in items if i["id"] == aid), None)
            if hit is not None:
                return hit
        low = which.lower()
        return next((i for i in items if low in i["text"].lower()), None)


def openai_embedder(client, model=EMBED_MODEL):
    """An ``embed(texts)`` backed by the OpenAI client the app already builds for STT/TTS.

    Returned rather than hardcoded so tests can pass a deterministic function, and so a stub
    client simply makes embedding fail and the store fall back.
    """
    def embed(texts):
        resp = client.embeddings.create(model=model, input=list(texts))
        return [d.embedding for d in resp.data]
    return embed


__all__ = ["MemoryStore", "openai_embedder", "INJECT", "LIMIT", "MAX_CHARS", "EMBED_MODEL",
           "MIN_SIMILARITY", "TOP_K"]
