"""The shared state database: schema, degradation, and the connection cache.

The cache is worth a test of its own because it is a performance fix with a correctness
requirement: callers write ``with db.connect() as conn:``, which for sqlite3 is a *transaction*
context manager. If a cached connection were ever closed by that block, every later operation on
the thread would fail — so the tests below pin both the reuse and the commit/rollback semantics.
"""
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from server.store import Database


class Setup(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "aria.db"

    def tearDown(self):
        self._tmp.cleanup()

    def test_setup_creates_the_file_and_tables(self):
        db = Database(self.path)
        self.assertTrue(db.setup())
        self.assertTrue(self.path.exists())
        names = {r["name"] for r in db.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertLessEqual({"memories", "alerts", "meta"}, names)

    def test_setup_is_idempotent(self):
        db = Database(self.path)
        db.setup()
        db.execute("INSERT INTO alerts (id, fire_at, label) VALUES (1, 1.0, 'x')")
        db.setup()                            # must not wipe anything
        self.assertEqual(len(db.query("SELECT * FROM alerts")), 1)

    def test_missing_parent_directories_are_created(self):
        db = Database(Path(self._tmp.name) / "nested" / "deeper" / "aria.db")
        self.assertTrue(db.setup())

    def test_wal_is_enabled(self):
        """The setting that makes writers stop blocking readers — and it persists in the file."""
        db = Database(self.path)
        db.setup()
        self.assertEqual(db.query("PRAGMA journal_mode")[0]["journal_mode"], "wal")

    def test_an_unusable_path_degrades_instead_of_raising(self):
        """No database is survivable: alerts still fire in-process, they just don't persist."""
        db = Database(Path("/definitely/not/writable/aria.db"))
        self.assertFalse(db.setup())
        self.assertFalse(db.ready)

    def test_queries_on_a_dead_database_return_empty_rather_than_raising(self):
        db = Database(Path("/definitely/not/writable/aria.db"))
        db.setup()
        self.assertEqual(db.query("SELECT 1"), [])
        self.assertFalse(db.execute("CREATE TABLE t (x)"))


class Connections(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "aria.db")
        self.db.setup()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_the_same_thread_reuses_one_connection(self):
        """The whole point: opening one per operation was 99% of the cost of a write."""
        self.assertIs(self.db.connect(), self.db.connect())

    def test_each_thread_gets_its_own(self):
        """sqlite3 connections aren't shareable across threads; tools run on worker threads."""
        mine = self.db.connect()
        theirs = []
        t = threading.Thread(target=lambda: theirs.append(self.db.connect()))
        t.start()
        t.join()
        self.assertIsNot(mine, theirs[0])

    def test_the_with_block_commits_without_closing(self):
        conn = self.db.connect()
        with conn:
            conn.execute("INSERT INTO alerts (id, fire_at, label) VALUES (1, 1.0, 'x')")
        self.assertEqual(len(self.db.query("SELECT * FROM alerts")), 1)
        conn.execute("SELECT 1")              # still usable: the block committed, didn't close

    def test_a_failed_block_rolls_back_and_leaves_the_connection_usable(self):
        conn = self.db.connect()
        with self.assertRaises(sqlite3.Error):
            with conn:
                conn.execute("INSERT INTO alerts (id, fire_at, label) VALUES (1, 1.0, 'x')")
                conn.execute("INSERT INTO alerts (id, fire_at, label) VALUES (1, 1.0, 'dupe')")
        self.assertEqual(self.db.query("SELECT * FROM alerts"), [])
        self.assertIs(self.db.connect(), conn)
        self.assertTrue(self.db.execute(
            "INSERT INTO alerts (id, fire_at, label) VALUES (2, 1.0, 'ok')"))

    def test_close_lets_a_later_call_reopen(self):
        first = self.db.connect()
        self.db.close()
        self.assertIsNot(self.db.connect(), first)


class Meta(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "aria.db")
        self.db.setup()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_a_missing_key_returns_the_default(self):
        self.assertEqual(self.db.get_meta("nope", 42), 42)

    def test_round_trip(self):
        self.db.set_meta("alert_seq", 7)
        self.assertEqual(self.db.get_meta("alert_seq"), 7)

    def test_setting_twice_updates_rather_than_duplicating(self):
        self.db.set_meta("alert_seq", 7)
        self.db.set_meta("alert_seq", 9)
        self.assertEqual(self.db.get_meta("alert_seq"), 9)
        self.assertEqual(len(self.db.query("SELECT * FROM meta")), 1)

    def test_a_non_numeric_value_falls_back_to_the_default(self):
        self.db.execute("INSERT INTO meta (key, value) VALUES ('alert_seq', 'banana')")
        self.assertEqual(self.db.get_meta("alert_seq", 3), 3)


if __name__ == "__main__":
    unittest.main()
