"""Shared test helpers.

Booting the FastAPI app runs the startup hook, which reloads persisted alerts and
starts the telemetry + button loops. Without isolation a test run would reach for the
real board over the network and **rewrite the live `alerts.json`**. `IsolatedApp` stubs
both so tests stay offline and side-effect free.
"""
import contextlib
import tempfile
from pathlib import Path

from server import app as dashboard
from server import session as sess


@contextlib.contextmanager
def board_streaming(activity=sess.MUSIC):
    """Simulate an activity holding the device floor mid-playback.

    This is what the telemetry poller, the button watcher and the "device is busy"
    responses actually check. Installs the lease directly rather than going through the
    async `floor.claim()`, so synchronous tests (TestClient) can use it.
    """
    lease = sess.Lease(activity)
    previous = dashboard.floor._lease
    dashboard.floor._lease = lease
    with lease.streaming():
        try:
            yield lease
        finally:
            dashboard.floor._lease = previous


class IsolatedApp:
    """Mixin for TestCases that construct a TestClient or call app internals.

    Stubs every outbound path (board TCP, mic capture, device probe, Gemini ears) and
    redirects alert persistence at a temp file. Mix in *before* TestCase.
    """

    _PATCHED = ()

    board_calls = None

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._saved = {n: getattr(dashboard, n) for n in self._PATCHED}
        self._saved_cmd = dashboard.board.command
        self._saved_probe = dashboard.board.probe
        self._saved_vad = dashboard.recorder.record_vad
        self._saved_ptt = dashboard.recorder.record_ptt
        self._saved_history = list(dashboard.brain.history)
        self.board_calls = []

        def _dead_board(line, *a, **k):
            self.board_calls.append(line)
            raise ConnectionError("stubbed: no board in tests")

        def _no_audio(*a, **k):
            return {"heard": False, "dur": 0.0}

        dashboard.board.command = _dead_board
        dashboard.board.probe = lambda *a, **k: False
        dashboard.recorder.record_vad = _no_audio
        dashboard.recorder.record_ptt = _no_audio
        self._saved_ears = dashboard.turns.ears
        dashboard.turns.ears = None             # fall back to the board VAD path above
        # Point alert persistence at a temp file and start from an empty set, so a test
        # run can neither read nor rewrite the live alerts.json.
        self._saved_alert_path = dashboard.scheduler.path
        dashboard.scheduler.path = Path(self._tmpdir.name) / "alerts.json"
        dashboard.scheduler.pending = {}
        dashboard.scheduler.ringing = {}
        dashboard.scheduler._seq = 0
        dashboard.call._active = False       # no call in progress
        dashboard.call._hangup_requested = False
        dashboard.call.swallow_until = 0.0
        dashboard.floor._lease = None        # nothing owns the device
        dashboard.listen_gate.reset()
        dashboard.brain.forget()

    def tearDown(self):
        dashboard.scheduler.path = self._saved_alert_path
        dashboard.scheduler.pending = {}
        dashboard.scheduler.ringing = {}
        dashboard.turns.ears = self._saved_ears
        dashboard.board.command = self._saved_cmd
        dashboard.board.probe = self._saved_probe
        dashboard.recorder.record_vad = self._saved_vad
        dashboard.recorder.record_ptt = self._saved_ptt
        for n, v in self._saved.items():
            setattr(dashboard, n, v)
        dashboard.floor._lease = None
        dashboard.listen_gate.reset()
        dashboard.brain.forget()
        dashboard.brain.history.extend(self._saved_history)
        self._tmpdir.cleanup()
        super().tearDown()
