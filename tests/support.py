"""Shared test helpers.

Booting the FastAPI app runs the startup hook, which reloads persisted alerts and
starts the telemetry + button loops. Without isolation a test run would reach for the
real board over the network and **rewrite the live `alerts.json`**. `IsolatedApp` stubs
both so tests stay offline and side-effect free.
"""
import tempfile
from pathlib import Path

from server import app as dashboard


class IsolatedApp:
    """Mixin for TestCases that construct a TestClient or call app internals.

    Stubs every outbound path (board TCP, mic capture, device probe, Gemini ears) and
    redirects alert persistence at a temp file. Mix in *before* TestCase.
    """

    _PATCHED = ("_ALERTS_FILE", "_alerts", "_alert_seq", "_ringing", "_alert_ringing",
                "gemini_ears", "_call_active", "_dispatching", "_interrupt",
                "_stop_listen", "_hangup_requested")

    board_calls = None

    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._saved = {n: getattr(dashboard, n) for n in self._PATCHED}
        self._saved_cmd = dashboard.board.command
        self._saved_probe = dashboard.board.probe
        self._saved_vad = dashboard.recorder.record_vad
        self._saved_ptt = dashboard.recorder.record_ptt
        self._saved_history = list(dashboard.history)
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
        dashboard.gemini_ears = None            # fall back to the board VAD path above
        dashboard._ALERTS_FILE = Path(self._tmpdir.name) / "alerts.json"
        dashboard._alerts = {}
        dashboard._alert_seq = 0
        dashboard._ringing = {}
        dashboard._alert_ringing = False
        dashboard._call_active = False
        dashboard._dispatching = False
        dashboard._interrupt = False
        dashboard._stop_listen = False
        dashboard._hangup_requested = False
        dashboard.history.clear()

    def tearDown(self):
        dashboard.board.command = self._saved_cmd
        dashboard.board.probe = self._saved_probe
        dashboard.recorder.record_vad = self._saved_vad
        dashboard.recorder.record_ptt = self._saved_ptt
        for n, v in self._saved.items():
            setattr(dashboard, n, v)
        dashboard.history.clear()
        dashboard.history.extend(self._saved_history)
        self._tmpdir.cleanup()
        super().tearDown()
