"""Smoke tests — the refactor safety net.

Fast, offline, no-hardware checks that lock in current behaviour so each refactor
step can be verified with `make test`. Uses stdlib unittest only (pytest isn't
installed and the venv pip is unreliable). Run from the repo root:

    ./.venv/bin/python -m unittest discover -s tests -p 'test_*.py'

Importing `dashboard` constructs the OpenAI/Anthropic clients (no network) and
loads `.env`; it does NOT touch the board or start the server. The board is only
contacted on app startup, which the app test stubs out.
"""
import unittest

from server import agent_tools
from server import app as dashboard   # the app module (was top-level dashboard.py)
from server import musiclib           # local music library helpers


class PureHelpers(unittest.TestCase):
    """String/scoring/parsing helpers — no I/O."""

    def test_norm(self):
        self.assertEqual(musiclib._norm("Amr Diab - Al Leila!"), "amr diab al leila")
        self.assertEqual(musiclib._norm("  hip_hop  "), "hip hop")

    def test_pretty(self):
        self.assertEqual(musiclib._pretty("Amr_Diab-Al_Leila"), "Amr Diab Al Leila")

    def test_score_ranks_exact_over_prefix_over_substring(self):
        exact = musiclib._score("al leila", "alleila", {"al", "leila"}, "al leila")
        prefix = musiclib._score("al", "al", {"al"}, "al leila")
        substr = musiclib._score("leila", "leila", {"leila"}, "al leila")
        miss = musiclib._score("zzz", "zzz", {"zzz"}, "al leila")
        self.assertEqual(miss, 0)
        self.assertGreater(exact, prefix)
        self.assertGreater(prefix, substr)
        self.assertGreater(substr, miss)

    def test_clock_delay(self):
        self.assertIsNone(dashboard._clock_delay(""))
        self.assertIsNone(dashboard._clock_delay("25:00"))   # invalid hour
        self.assertIsNone(dashboard._clock_delay("junk"))
        d = dashboard._clock_delay("14:30")
        self.assertIsInstance(d, (int, float))
        self.assertTrue(0 < d <= 24 * 3600)                  # always the next occurrence
        self.assertIsNotNone(dashboard._clock_delay("9am"))

    def test_split_sentences_glues_short_fragments(self):
        chunks = dashboard._split_sentences("Hello there. How are you doing today? Great.")
        self.assertTrue(chunks)
        self.assertEqual(" ".join(chunks).count("Hello"), 1)
        # a lone short fragment must not become its own choppy clip
        self.assertTrue(all(len(c) >= 3 for c in chunks))
        self.assertEqual(dashboard._split_sentences(""), [])


class MusicLibrary(unittest.TestCase):
    """Local music search — reads the real music/ dir (skips if empty)."""

    def setUp(self):
        self.names = musiclib._search_music("")
        if not self.names:
            self.skipTest("no local music library present")

    def test_search_lists_all(self):
        self.assertGreaterEqual(len(self.names), 1)

    def test_empty_query_returns_first_track(self):
        path, _ = musiclib._match_track("")
        self.assertIsNotNone(path)
        self.assertIn(path.suffix.lower(), musiclib.MUSIC_EXTS)

    def test_gibberish_matches_nothing(self):
        path, names = musiclib._match_track("zzqqxnonexistent wobble")
        self.assertIsNone(path)
        self.assertTrue(names)   # still returns the catalogue for "did you mean"


class AgentTools(unittest.TestCase):
    """Keyless tools — home identity + offline time (no network)."""

    def test_home_shape(self):
        for k in ("label", "lat", "lon", "tz"):
            self.assertIn(k, agent_tools.HOME)

    def test_get_time_offline_home(self):
        out = agent_tools.get_time()          # None -> HOME tz, offline via zoneinfo
        self.assertIsInstance(out, str)
        self.assertIn(agent_tools.HOME["label"], out)


class StateContract(unittest.TestCase):
    """The single source of truth for UI state (server/state.py)."""

    def test_contract_is_json_able_and_complete(self):
        from server import state
        c = state.contract()
        for name in ("idle", "listening", "thinking", "tool", "speaking",
                     "music", "connecting", "success", "error"):
            self.assertIn(name, c)
            d = c[name]
            self.assertEqual(len(d["rgb"]), 3)
            for k in ("caption", "subtitle", "board", "animated"):
                self.assertIn(k, d)

    def test_tool_registry_schemas_callable(self):
        # guards against a module shadowing the registry's schemas() function
        from server import tools as R
        sch = R.schemas()
        self.assertIsInstance(sch, list)
        self.assertGreaterEqual(len(sch), 10)
        names = {t.get("name") for t in sch}
        self.assertIn("get_weather", names)
        self.assertIn("play_music", names)
        self.assertIn("web_search", names)

    def test_board_states_derived(self):
        from server import state
        self.assertIn("thinking", state.BOARD_STATES)   # forwarded to the device ring
        self.assertNotIn("speaking", state.BOARD_STATES)  # board-driven reactive gradient
        self.assertNotIn("music", state.BOARD_STATES)

    def test_apply_tracks_current(self):
        from server import state
        state._apply("thinking")
        self.assertEqual(state.current(), "thinking")
        self.assertLess(state.age(), 5)
        self.assertEqual(state.stuck_limit(), 45.0)
        state._apply("idle")            # leave it as it started
        self.assertEqual(state.current(), "idle")


class AppBoot(unittest.TestCase):
    """FastAPI app boots and the WS replays the current state on connect.

    The board is stubbed so startup loops never hit the network.
    """

    def setUp(self):
        self._orig_cmd = dashboard.boardctl.cmd

        def _no_board(*_a, **_k):
            raise ConnectionError("stubbed: no board in tests")

        dashboard.boardctl.cmd = _no_board

    def tearDown(self):
        dashboard.boardctl.cmd = self._orig_cmd

    def test_dashboard_page_served(self):
        from starlette.testclient import TestClient
        with TestClient(dashboard.app) as client:
            r = client.get("/")
            self.assertEqual(r.status_code, 200)
            self.assertTrue(len(r.text) > 1000)
            self.assertIn("window.__STATES__", r.text)   # contract injected for the browser

    def test_ws_replays_state_on_connect(self):
        from starlette.testclient import TestClient
        with TestClient(dashboard.app) as client:
            with client.websocket_connect("/ws") as ws:
                seen = {}
                for _ in range(6):                # read the replay burst
                    msg = ws.receive_json()
                    seen.setdefault(msg.get("t"), msg)
                    if "info" in seen and "state" in seen:
                        break
                self.assertIn("info", seen)
                self.assertIn("state", seen)
                self.assertEqual(seen["state"]["state"], dashboard.state.current())


if __name__ == "__main__":
    unittest.main(verbosity=2)
