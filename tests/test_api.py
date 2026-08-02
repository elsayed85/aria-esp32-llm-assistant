"""HTTP + WebSocket surface.

Pins every route's contract before they are split into `server/api/*` routers. The board
is unreachable and no LLM/TTS call is made, so this exercises the real handlers offline —
including the honest degradation paths (502 / 503 / 404) that the dashboard relies on.
"""
import json
import threading
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from server import pipeline
from server import session as sess
from server import states
from server.api import voice as voice_api
from server.config import cfg
from server.audio import scratch

from tests.support import IsolatedApp   # absolute: discover loads these top-level


class ApiBase(IsolatedApp, unittest.TestCase):

    def setUp(self):
        super().setUp()
        self.client = TestClient(self.app)
        self.client.__enter__()          # runs the startup hook (aria.start)

    def tearDown(self):
        self.client.__exit__(None, None, None)     # and the shutdown hook (aria.stop)
        super().tearDown()


class Pages(ApiBase):

    def test_dashboard_is_served_with_the_contract_injected(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("window.__STATES__", r.text)
        self.assertIn("</head>", r.text)

    def test_injected_contract_is_the_real_one(self):
        r = self.client.get("/")
        blob = r.text.split("window.__STATES__=", 1)[1].split(";</script>", 1)[0]
        self.assertEqual(json.loads(blob), states.contract())

    def test_states_endpoint_matches_the_contract(self):
        r = self.client.get("/api/states")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), states.contract())

    def test_the_activity_contract_is_injected_too(self):
        """Both contracts ride on the page: what she feels, and what she's doing."""
        r = self.client.get("/")
        blob = r.text.split("window.__ACTIVITY__=", 1)[1].split(";</script>", 1)[0]
        self.assertEqual(json.loads(blob), pipeline.contract())

    def test_activity_endpoint_matches_the_contract(self):
        r = self.client.get("/api/activity")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), pipeline.contract())

    def test_assets_are_served_without_a_cache_licence(self):
        """Without an explicit directive the browser applies *heuristic* caching (~10% of the
        file's age) and serves a stale module without contacting the server — which silently
        breaks the one promise this dashboard makes about itself: edit a file, refresh, see it.
        """
        r = self.client.get("/assets/main.js")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("cache-control"), "no-store")


class BoardTelemetry(ApiBase):

    def test_unknown_read_is_404(self):
        self.assertEqual(self.client.get("/api/board/nope").status_code, 404)

    def test_unreachable_board_is_502_not_a_crash(self):
        for what in ("status", "scan", "rtc"):
            r = self.client.get("/api/board/" + what)
            self.assertEqual(r.status_code, 502, what)
            self.assertIn("error", r.json())

    def test_busy_board_reports_503_rather_than_a_fake_failure(self):
        """While music/speech owns the half-duplex board, telemetry is paused."""
        with self.streaming():
            r = self.client.get("/api/board/status")
            self.assertEqual(r.status_code, 503)
            self.assertTrue(r.json()["busy"])

    def test_busy_names_the_activity_holding_the_board(self):
        """"Busy" alone left the dashboard guessing, and it guessed wrong: the I2C tile
        announced "playing music" at every 503, including the ones raised while Aria was
        simply speaking."""
        for activity in (sess.SPEECH, sess.MUSIC, sess.ALERT, sess.UPLOAD):
            with self.streaming(activity):
                r = self.client.get("/api/board/scan")
                self.assertEqual(r.status_code, 503, activity)
                self.assertEqual(r.json()["activity"], activity)

    def test_a_busy_write_names_the_activity_too(self):
        with self.streaming(sess.SPEECH):
            self.assertEqual(self.client.post("/api/vol", json={"v": 55}).json()["activity"],
                             sess.SPEECH)


class DirectBoardControls(ApiBase):

    ROUTES = (("/api/led", {"r": 10, "g": 20, "b": 30}, "LED 10 20 30"),
              ("/api/vol", {"v": 55}, "VOL 55"),
              ("/api/gain", {"g": 9}, "GAIN 9"),
              ("/api/tone", {"freq": 440, "ms": 50}, "TONE 440 50"))

    def test_unreachable_board_is_a_handled_502(self):
        """Was B15: no try/except, so the board error escaped as an unhandled 500."""
        for path, body, _ in self.ROUTES:
            r = self.client.post(path, json=body)
            self.assertEqual(r.status_code, 502, path)
            self.assertFalse(r.json()["ok"], path)
            self.assertIn("error", r.json(), path)

    def test_commands_are_forwarded_in_the_wire_format(self):
        for path, body, wire in self.ROUTES:
            self.client.post(path, json=body)
            self.assertIn(wire, self.board_calls)

    def test_busy_board_reports_503_instead_of_blocking_on_the_lock(self):
        """Was B13: these blocked on the TCP lock until the track ended."""
        with self.streaming():
            for path, body, wire in self.ROUTES:
                r = self.client.post(path, json=body)
                self.assertEqual(r.status_code, 503, path)
                self.assertTrue(r.json()["busy"], path)
                self.assertNotIn(wire, self.board_calls)   # never reached the board

    def test_a_recording_makes_telemetry_answer_busy_not_time_out(self):
        """Was the `/api/board/rtc` timeout: a listen turn holds the board's single connection
        for up to 15s without being "streaming", so a telemetry read queued behind it and came
        back as {"error": "timed out"} twenty seconds later. Now the client waits briefly for
        its turn and the route reports a busy device instead."""
        board = self.aria.board
        real = type(board).command.__get__(board)          # the genuine lock-waiting path
        board.command = lambda line, **kw: real(line, wait=0.2, **kw)
        with board._lock:                                  # what a recording holds
            self.assertFalse(self.aria.floor.streaming)    # and it is NOT "streaming"
            for path in ("/api/board/status", "/api/board/rtc", "/api/board/scan"):
                r = self.client.get(path)
                self.assertEqual(r.status_code, 503, path)
                self.assertTrue(r.json()["busy"], path)
            r = self.client.post("/api/vol", json={"v": 55})
            self.assertEqual(r.status_code, 503)
            self.assertTrue(r.json()["busy"])
        self.assertNotIn("RTC", self.board_calls)          # nothing was even attempted

    def test_a_brief_collision_is_waited_out_rather_than_reported(self):
        """The button watcher polls every 0.25-0.8s, so refusing the instant the wire is in use
        would make a manual read almost never succeed on a slow link."""
        board = self.aria.board
        released = threading.Event()
        board._lock.acquire()
        threading.Timer(0.2, lambda: (board._lock.release(), released.set())).start()
        r = self.client.get("/api/board/status")            # waits, then hits the dead board
        self.assertTrue(released.wait(2))
        self.assertEqual(r.status_code, 502)                # got its turn; the board is stubbed
        self.assertIn("STATUS", self.board_calls)

    def test_failure_is_surfaced_on_the_event_bus(self):
        """The dashboard learns why a control failed, not just that it did."""
        with self.client.websocket_connect("/ws") as ws:
            for _ in range(2):
                ws.receive_json()                          # drain the replay burst
            self.client.post("/api/vol", json={"v": 55})
            self.assertEqual(ws.receive_json()["t"], "error")


class Devices(ApiBase):

    def test_lists_the_wifi_board_as_default(self):
        d = self.client.get("/api/devices").json()
        wifi = [x for x in d["devices"] if x["kind"] == "wifi"]
        self.assertEqual(len(wifi), 1)
        self.assertTrue(wifi[0]["default"])
        self.assertFalse(wifi[0]["online"])            # probe stubbed offline
        self.assertIn("active", d)

    def test_select_points_control_at_a_board_and_marks_it_connected(self):
        orig = self.aria.board.target
        try:
            r = self.client.post("/api/select", json={"ip": "10.0.0.9", "port": 9999})
            self.assertEqual(r.json(), {"ok": True, "ip": "10.0.0.9", "port": 9999})
            self.assertEqual(self.aria.board.host, "10.0.0.9")
            self.assertTrue(self.aria.presence.connected)
        finally:
            self.aria.board.set_target(*orig)

    def test_streaming_board_is_reported_online_without_probing(self):
        """A probe would time out and could disrupt playback, so it's skipped."""
        with self.streaming():
            d = self.client.get("/api/devices").json()
            self.assertTrue([x for x in d["devices"] if x["kind"] == "wifi"][0]["online"])


class Alerts(ApiBase):

    def test_empty_list(self):
        self.assertEqual(self.client.get("/api/alerts").json(), {"items": []})

    def test_pending_timer_appears(self):
        self.aria.tools.dispatch("set_timer", {"minutes": 5, "label": "pasta"})
        items = self.client.get("/api/alerts").json()["items"]
        self.assertEqual(len(items), 1)
        self.assertIn("pasta", items[0]["label"])

    def test_dismiss_with_nothing_ringing(self):
        self.assertEqual(self.client.post("/api/alerts/dismiss").json(), {"dismissed": 0})

    def test_cancel_unknown_id(self):
        self.assertEqual(self.client.post("/api/alerts/424242/cancel").json(), {"ok": False})

    def test_cancel_pending_id(self):
        self.aria.tools.dispatch("set_timer", {"minutes": 5})
        aid = next(iter(self.aria.scheduler.pending))
        self.assertEqual(self.client.post("/api/alerts/%d/cancel" % aid).json(), {"ok": True})
        self.assertEqual(self.aria.scheduler.pending, {})

    def test_snooze_with_nothing_ringing(self):
        r = self.client.post("/api/alerts/snooze", json={"minutes": 7}).json()
        self.assertEqual(r, {"snoozed": 0, "minutes": 7})

    def test_snooze_clamps_out_of_range_minutes(self):
        """Out-of-range clamps to the bounds; only junk falls back to the default."""
        self.assertEqual(self.client.post("/api/alerts/snooze",
                                          json={"minutes": 9999}).json()["minutes"], 180)
        self.assertEqual(self.client.post("/api/alerts/snooze",
                                          json={"minutes": 0}).json()["minutes"], 1)


class Music(ApiBase):

    def test_state_shape(self):
        s = self.client.get("/api/music").json()
        self.assertEqual(set(s), {"track", "artist", "title", "art", "queue",
                                  "paused", "shuffle", "repeat", "pos", "total"})

    def test_library_listing(self):
        r = self.client.get("/api/music/library").json()
        self.assertIn("tracks", r)
        self.assertIsInstance(r["tracks"], list)

    def test_artwork_404s_when_nothing_is_playing(self):
        self.assertEqual(self.client.get("/api/music/artwork").status_code, 404)

    def test_play_unknown_track_404s_with_the_catalogue(self):
        r = self.client.post("/api/music/play", json={"track": "zzqq nonexistent wobble"})
        self.assertEqual(r.status_code, 404)
        self.assertIn("tracks", r.json())

    def test_transport_actions_answer_with_the_current_state(self):
        r = self.client.post("/api/music/stop")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertIn("msg", body)
        self.assertIn("track", body)

    def test_shuffle_toggle_round_trips(self):
        before = self.client.get("/api/music").json()["shuffle"]
        self.client.post("/api/music/shuffle")
        self.assertNotEqual(self.client.get("/api/music").json()["shuffle"], before)
        self.client.post("/api/music/shuffle")
        self.assertEqual(self.client.get("/api/music").json()["shuffle"], before)

    def test_start_with_an_empty_queue_is_harmless(self):
        self.assertTrue(self.client.post("/api/music/start").json()["ok"])


class PlayAudioUpload(ApiBase):

    def test_empty_body_is_rejected(self):
        r = self.client.post("/api/play_audio?ext=wav&name=x", content=b"")
        self.assertEqual(r.status_code, 400)

    def test_busy_device_is_rejected_rather_than_played_over(self):
        """Half-duplex: an upload must not stream on top of music."""
        with self.streaming():
            r = self.client.post("/api/play_audio?ext=wav", content=b"RIFFxxxx")
            self.assertEqual(r.status_code, 503)
            self.assertTrue(r.json()["busy"])


class SpeechRoutes(ApiBase):
    """The four routes that drive audio themselves: typed "say this", the two greetings,
    and an uploaded clip.

    Was B19: these are the only speech paths with no coverage past their early returns,
    and they went on calling the module-level `_speak` / `_play_with_viz` after those
    moved onto TurnRunner. Each call sits inside a try/except, so instead of failing
    loudly the routes answered `{"ok": True}` and emitted a NameError as an `error`
    toast — the device just stayed silent. These tests assert the audio actually
    happened, so a helper that moves again can't fail quietly.
    """

    class _Convert:
        """Stands in for the afconvert call; records what it was asked to convert."""

        def __init__(self):
            self.runs = []

        def __call__(self, src, dst):
            self.runs.append((src, dst))
            return dst

    def setUp(self):
        super().setUp()
        self.spoken = []       # (lease, text, delivery)
        self.played = []       # (lease, wav)
        self.events = []       # (type, data)
        self.convert = self._Convert()

        async def speak(lease, text, delivery=None):
            self.spoken.append((lease, text, delivery))

        async def play(lease, wav, *a, **kw):
            self.played.append((lease, wav))

        async def emit(kind, **data):
            self.events.append((kind, data))

        self.aria.turns.speak = speak
        self.aria.turns.play = play
        self.aria.bus.emit = emit
        # afconvert is looked up on the router module at call time
        self._saved_convert = voice_api.to_board_wav
        voice_api.to_board_wav = self.convert
        # A reachable board: the greeting chimes before it speaks, and IsolatedApp's board
        # raises, which would abort the route before any speech.
        self.aria.board.command = lambda line, *a, **k: self.board_calls.append(line) or "OK"

    def tearDown(self):
        voice_api.to_board_wav = self._saved_convert
        super().tearDown()

    @property
    def errors(self):
        return [d.get("msg") for kind, d in self.events if kind == "error"]

    def leases(self):
        return [lease for lease, *_ in self.spoken] + [lease for lease, _ in self.played]

    def test_say_speaks_the_typed_text(self):
        r = self.client.post("/api/say", json={"text": "hello there"})
        self.assertTrue(r.json()["ok"])
        self.assertEqual([t for _, t, _ in self.spoken], ["hello there"])
        self.assertEqual(self.errors, [])

    def test_say_holds_the_speech_lease_so_it_cannot_talk_over_a_call(self):
        self.client.post("/api/say", json={"text": "x"})
        self.assertEqual(self.spoken[0][0].activity, sess.SPEECH)

    def test_connect_chimes_then_greets(self):
        self.client.post("/api/connect")
        self.assertIn("TONE 880 130", self.board_calls)
        self.assertEqual(self.spoken[0][1:],
                         (cfg.server.voice.connect_line, "bright and welcoming"))
        self.assertEqual(self.errors, [])

    def test_disconnect_signs_off_before_the_falling_chime(self):
        self.client.post("/api/disconnect")
        self.assertEqual(self.spoken[0][1:],
                         (cfg.server.voice.disconnect_line, "soft and calm"))
        self.assertIn("TONE 523 150", self.board_calls)
        self.assertEqual(self.errors, [])

    def test_upload_is_converted_to_board_pcm_then_played(self):
        r = self.client.post("/api/play_audio?ext=mp3&name=clip", content=b"ID3xxxx")
        self.assertTrue(r.json()["ok"])
        self.assertEqual(len(self.convert.runs), 1)
        src, dst = self.convert.runs[0]
        self.assertTrue(src.endswith(".mp3"))          # the sanitised source extension
        self.assertEqual([wav for _, wav in self.played], [dst])
        self.assertEqual(self.errors, [])

    def test_upload_plays_under_the_upload_lease(self):
        self.client.post("/api/play_audio?ext=wav", content=b"RIFFxxxx")
        self.assertEqual(self.played[0][0].activity, sess.UPLOAD)

    def test_the_greetings_hold_the_speech_lease_too(self):
        """Was B5: a greeting spoken with no lease fought a live call for the one I2S bus."""
        for path in ("/api/connect", "/api/disconnect"):
            self.spoken, self.played = [], []
            self.client.post(path)
            self.assertEqual([lease.activity for lease in self.leases()], [sess.SPEECH], path)


class ScratchFiles(unittest.TestCase):
    """Temp-audio hygiene: unique names, confined to the private scratch dir."""

    def test_names_are_unique(self):
        self.assertNotEqual(scratch.scratch("rec"), scratch.scratch("rec"))

    def test_paths_live_in_the_scratch_dir(self):
        p = Path(scratch.scratch("rec"))
        self.assertEqual(p.parent, scratch.SCRATCH_DIR)
        self.assertTrue(p.name.endswith(".wav"))

    def test_custom_extension(self):
        self.assertTrue(scratch.scratch("upload", "mp3").endswith(".mp3"))

    def test_discard_removes_files_and_tolerates_missing_ones(self):
        p = scratch.scratch("probe")
        Path(p).write_bytes(b"x")
        scratch.discard(p)
        self.assertFalse(Path(p).exists())
        scratch.discard(p, None)          # already gone / None must not raise


class ExtensionSanitising(unittest.TestCase):
    """`?ext=` is caller-supplied and used to be concatenated straight into a path."""

    def test_ordinary_extensions_pass_through(self):
        for ext in ("mp3", "m4a", "wav", "aac", "caf"):
            self.assertEqual(scratch.safe_ext(ext), ext)

    def test_case_and_dot_are_normalised(self):
        self.assertEqual(scratch.safe_ext(".WAV"), "wav")
        self.assertEqual(scratch.safe_ext("  M4A "), "m4a")

    def test_traversal_attempts_fall_back_to_the_default(self):
        for bad in ("../../etc/passwd", "../evil", "a/b", "wav/../..",
                    "", None, "toolongextension", "wav;rm -rf /", "..", "%2e%2e"):
            self.assertEqual(scratch.safe_ext(bad), "bin", repr(bad))

    def test_a_traversal_ext_cannot_escape_the_scratch_dir(self):
        p = Path(scratch.scratch("upload", scratch.safe_ext("../../../../tmp/pwned")))
        self.assertEqual(p.resolve().parent, scratch.SCRATCH_DIR.resolve())


class Memory(ApiBase):

    def test_reset_clears_conversation_history(self):
        self.aria.brain.history.extend([{"role": "user", "content": "x"},
                                        {"role": "assistant", "content": "y"}])
        self.assertEqual(self.client.post("/api/reset_memory").json(), {"ok": True})
        self.assertEqual(self.aria.brain.history, [])


class Converse(ApiBase):
    """A voice turn where nothing was heard must return cleanly to idle."""

    def test_silence_returns_empty_and_resets_state(self):
        r = self.client.post("/api/converse")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"text": "", "reply": ""})
        self.assertEqual(self.aria.states.current(), "idle")

    def test_stop_listening_opens_the_gate(self):
        self.assertEqual(self.client.post("/api/stop_listening").json(), {"ok": True})
        self.assertTrue(self.aria.listen_gate.stopped)


class WebSocketReplay(ApiBase):
    """A reconnecting tab must be resynced from the server, not default to idle.

    The replay burst is variable-length (call/status/rtc/alerts/nowplaying are all
    conditional), so read only until the awaited types arrive — reading further would
    block until the periodic telemetry heartbeat.
    """

    _MAX_REPLAY = 8          # info, state, call, status, rtc, alerts, nowplaying, nowprogress

    def _drain_until(self, ws, *want):
        seen = {}
        for _ in range(self._MAX_REPLAY):
            m = ws.receive_json()
            seen.setdefault(m.get("t"), m)
            if set(want) <= set(seen):
                break
        self.assertTrue(set(want) <= set(seen),
                        "never replayed %s (saw %s)" % (set(want) - set(seen), sorted(seen)))
        return seen

    def test_replays_info_and_current_state(self):
        with self.client.websocket_connect("/ws") as ws:
            seen = self._drain_until(ws, "info", "state")
            self.assertEqual(seen["state"]["state"], self.aria.states.current())

    def test_replays_pending_alerts(self):
        self.aria.tools.dispatch("set_timer", {"minutes": 5, "label": "pasta"})
        with self.client.websocket_connect("/ws") as ws:
            seen = self._drain_until(ws, "alerts")
            self.assertEqual(len(seen["alerts"]["items"]), 1)

    def test_replays_the_call_flag_when_in_a_call(self):
        self.aria.call._active = True
        try:
            with self.client.websocket_connect("/ws") as ws:
                self.assertTrue(self._drain_until(ws, "call")["call"]["active"])
        finally:
            self.aria.call._active = False

    def test_replays_now_playing_when_a_track_is_loaded(self):
        self.aria.player.current = ("/nope/missing.mp3", "Missing Song")
        try:
            with self.client.websocket_connect("/ws") as ws:
                seen = self._drain_until(ws, "nowplaying", "nowprogress")
                self.assertEqual(seen["nowplaying"]["track"], "Missing Song")
        finally:
            self.aria.player.current = None

    def test_every_replayed_frame_carries_a_type_and_timestamp(self):
        with self.client.websocket_connect("/ws") as ws:
            for _ in range(2):                   # the two unconditional frames
                m = ws.receive_json()
                self.assertIn("t", m)
                self.assertIn("ts", m)


if __name__ == "__main__":
    unittest.main(verbosity=2)
