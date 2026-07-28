"""Shared test helpers: an isolated assistant, and its app, per test.

Since server/aria.py made "the assistant" constructible, a test no longer borrows the live
objects and puts them back — it builds its own. Each one gets a fresh board client, an empty
conversation, an alerts file in a temp dir, and no Gemini, so nothing here can reach the
network, the board, or the real state database no matter what it does.
"""
import contextlib
import tempfile
from pathlib import Path

from server import session as sess
from server.api import create_app
from server.aria import Aria
from server.config import cfg


class StubClient:
    """Stands in for the OpenAI / Anthropic SDK clients — nothing offline calls them."""


def no_audio(*a, **kw):
    """What the mic returns when there's no board: nothing heard."""
    return {"heard": False, "dur": 0.0}


def make_aria(**kwargs):
    """An Aria wired for tests: stub clients, no Gemini, its own state database."""
    kwargs.setdefault("oai", StubClient())
    kwargs.setdefault("claude", StubClient())
    kwargs.setdefault("tts", None)
    kwargs.setdefault("ears", None)      # so listening uses the board VAD path
    # Never the live aria.db: a test that saves a memory or a timer must not leak into the real
    # assistant. The stub OpenAI client has no `embeddings`, so recall falls back to word
    # matching — which is exactly the degraded path worth exercising by default.
    tmp = Path(tempfile.mkdtemp())
    kwargs.setdefault("db_path", tmp / "aria.db")
    kwargs.setdefault("nudge_port", 0)       # ephemeral: never fight the real server
    return Aria(cfg, **kwargs)


@contextlib.contextmanager
def board_streaming(floor, activity=sess.MUSIC):
    """Simulate an activity holding the device floor mid-playback.

    This is what the telemetry poller, the button watcher and the "device is busy" responses
    actually check. The lease is installed directly rather than through the async
    ``floor.claim()``, so synchronous tests (TestClient) can use it.
    """
    lease = sess.Lease(activity)
    previous = floor._lease
    floor._lease = lease
    with lease.streaming():
        try:
            yield lease
        finally:
            floor._lease = previous


class IsolatedApp:
    """Mixin for TestCases that drive the HTTP surface or the app's own services.

    Gives each test ``self.aria`` and ``self.app``, with every outbound path stubbed: the
    board refuses (recording its commands in ``self.board_calls``), the probe says offline,
    and the mic hears nothing. Mix in *before* TestCase.
    """

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.board_calls = []
        self.aria = make_aria(db_path=Path(self._tmpdir.name) / "aria.db")
        self.aria.board.command = self._dead_board
        self.aria.board.probe = lambda *a, **kw: False
        self.aria.recorder.record_vad = no_audio
        self.aria.recorder.record_ptt = no_audio
        self.app = create_app(self.aria)

    def tearDown(self):
        self._tmpdir.cleanup()
        super().tearDown()

    def _dead_board(self, line, *a, **kw):
        self.board_calls.append(line)
        raise ConnectionError("stubbed: no board in tests")

    def streaming(self, activity=sess.MUSIC):
        """This test's device floor, held by ``activity``."""
        return board_streaming(self.aria.floor, activity)
