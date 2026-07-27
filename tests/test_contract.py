"""The state contract as a hard gate.

`server/state.py` is the single source of truth for the server, the browser
(`window.__STATES__`) and the firmware (generated `firmware/states_gen.py`). These tests
fail if any surface drifts — which is what makes the refactor verifiable: the contract
must come out byte-identical on the other side.
"""
import importlib.util
import json
import unittest
from pathlib import Path

from server import state
from server.paths import ROOT

_SPEC = importlib.util.spec_from_file_location("gen_states", ROOT / "scripts" / "gen_states.py")
gen_states = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gen_states)


class GeneratedFirmwareFragment(unittest.TestCase):
    """`firmware/states_gen.py` must always match what the contract renders."""

    def setUp(self):
        self.path = ROOT / "firmware" / "states_gen.py"

    def test_committed_fragment_is_not_stale(self):
        self.assertTrue(self.path.exists(), "firmware/states_gen.py is missing")
        self.assertEqual(
            self.path.read_text(), gen_states.render(),
            "firmware/states_gen.py is STALE — run `make check-states` and commit it")

    def test_fragment_is_valid_python(self):
        ns = {}
        exec(compile(self.path.read_text(), str(self.path), "exec"), ns)
        self.assertIn("STATE_RGB", ns)
        self.assertIn("BOARD_STATES", ns)
        self.assertIn("REVERT_MS", ns)

    def test_fragment_agrees_with_the_contract(self):
        ns = {}
        exec(compile(self.path.read_text(), str(self.path), "exec"), ns)
        contract = state.contract()

        self.assertEqual(set(ns["STATE_RGB"]), set(contract))
        for name, rgb in ns["STATE_RGB"].items():
            self.assertEqual(tuple(rgb), tuple(contract[name]["rgb"]), name)

        self.assertEqual(set(ns["BOARD_STATES"]), set(state.BOARD_STATES))
        self.assertEqual(ns["REVERT_MS"],
                         {n: d["revert_ms"] for n, d in contract.items() if d["revert_ms"]})

    def test_render_is_deterministic(self):
        """Sorted output, so regenerating never produces a spurious diff."""
        self.assertEqual(gen_states.render(), gen_states.render())

    def test_generated_file_warns_against_hand_editing(self):
        self.assertIn("AUTO-GENERATED", self.path.read_text())


class ContractShape(unittest.TestCase):

    def test_every_state_declares_the_full_field_set(self):
        fields = {"caption", "subtitle", "rgb", "board", "animated", "revert_ms", "stuck_secs"}
        for name, d in state.contract().items():
            self.assertEqual(set(d), fields, name)

    def test_rgb_values_are_in_range(self):
        for name, d in state.contract().items():
            self.assertEqual(len(d["rgb"]), 3, name)
            self.assertTrue(all(isinstance(c, int) and 0 <= c <= 255 for c in d["rgb"]), name)

    def test_contract_is_json_serialisable(self):
        """It is injected into the page as window.__STATES__ and served at /api/states."""
        json.dumps(state.contract())

    def test_default_state_exists(self):
        self.assertIn(state.DEFAULT, state.STATES)

    def test_captions_are_non_empty(self):
        for name, d in state.contract().items():
            self.assertTrue(d["caption"].strip(), name)

    def test_board_states_are_exactly_the_board_flagged_ones(self):
        self.assertEqual(set(state.BOARD_STATES),
                         {n for n, d in state.contract().items() if d["board"]})

    def test_reactive_states_are_driven_on_device_not_forwarded(self):
        """listening/speaking/music own the ring locally via the audio gradients."""
        for name in ("listening", "speaking", "music"):
            self.assertNotIn(name, state.BOARD_STATES, name)

    def test_stuck_limits_only_on_transient_states(self):
        """A sticky state (idle/speaking/music) must have no watchdog, or it would be
        'recovered' mid-playback."""
        for name in ("idle", "speaking", "music"):
            self.assertIsNone(state.STATES[name].stuck_secs, name)
        for name in ("listening", "thinking", "tool", "connecting"):
            self.assertIsNotNone(state.STATES[name].stuck_secs, name)

    def test_stuck_secs_map_matches_the_declarations(self):
        self.assertEqual(state.STUCK_SECS,
                         {n: s.stuck_secs for n, s in state.STATES.items() if s.stuck_secs})


class RuntimeValue(unittest.TestCase):
    """`current()` / `age()` / `stuck_limit()` — the API the app drives."""

    def setUp(self):
        self._before = state.current()

    def tearDown(self):
        state._apply(self._before)

    def test_apply_sets_current_and_resets_age(self):
        state._apply("thinking")
        self.assertEqual(state.current(), "thinking")
        self.assertLess(state.age(), 5)

    def test_apply_reports_whether_it_changed(self):
        state._apply("idle")
        self.assertTrue(state._apply("thinking"))
        self.assertFalse(state._apply("thinking"))    # re-assert is a no-op

    def test_reasserting_does_not_reset_age(self):
        state._apply("thinking")
        state._apply("thinking")
        self.assertLess(state.age(), 5)

    def test_stuck_limit_follows_the_current_state(self):
        state._apply("thinking")
        self.assertEqual(state.stuck_limit(), state.STATES["thinking"].stuck_secs)
        state._apply("idle")
        self.assertIsNone(state.stuck_limit())

    def test_unknown_state_has_no_stuck_limit(self):
        state._apply("not_a_real_state")
        self.assertIsNone(state.stuck_limit())


if __name__ == "__main__":
    unittest.main(verbosity=2)
