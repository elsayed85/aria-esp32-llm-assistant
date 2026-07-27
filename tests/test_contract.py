"""The state contract as a hard gate.

`server/states.py` is the single source of truth for the server, the browser
(`window.__STATES__`) and the firmware (generated `firmware/states_gen.py`). These tests
fail if any surface drifts — which is what makes the refactor verifiable: the contract
must come out byte-identical on the other side.
"""
import importlib.util
import json
import unittest
from pathlib import Path

from server import states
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
        contract = states.contract()

        self.assertEqual(set(ns["STATE_RGB"]), set(contract))
        for name, rgb in ns["STATE_RGB"].items():
            self.assertEqual(tuple(rgb), tuple(contract[name]["rgb"]), name)

        self.assertEqual(set(ns["BOARD_STATES"]), set(states.BOARD_STATES))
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
        for name, d in states.contract().items():
            self.assertEqual(set(d), fields, name)

    def test_rgb_values_are_in_range(self):
        for name, d in states.contract().items():
            self.assertEqual(len(d["rgb"]), 3, name)
            self.assertTrue(all(isinstance(c, int) and 0 <= c <= 255 for c in d["rgb"]), name)

    def test_contract_is_json_serialisable(self):
        """It is injected into the page as window.__STATES__ and served at /api/states."""
        json.dumps(states.contract())

    def test_default_state_exists(self):
        self.assertIn(states.DEFAULT, states.STATES)

    def test_captions_are_non_empty(self):
        for name, d in states.contract().items():
            self.assertTrue(d["caption"].strip(), name)

    def test_board_states_are_exactly_the_board_flagged_ones(self):
        self.assertEqual(set(states.BOARD_STATES),
                         {n for n, d in states.contract().items() if d["board"]})

    def test_reactive_states_are_driven_on_device_not_forwarded(self):
        """listening/speaking/music own the ring locally via the audio gradients."""
        for name in ("listening", "speaking", "music"):
            self.assertNotIn(name, states.BOARD_STATES, name)

    def test_stuck_limits_only_on_transient_states(self):
        """A sticky state (idle/speaking/music) must have no watchdog, or it would be
        'recovered' mid-playback."""
        for name in ("idle", "speaking", "music"):
            self.assertIsNone(states.STATES[name].stuck_secs, name)
        for name in ("listening", "thinking", "tool", "connecting"):
            self.assertIsNotNone(states.STATES[name].stuck_secs, name)

    def test_stuck_secs_map_matches_the_declarations(self):
        self.assertEqual(states.STUCK_SECS,
                         {n: s.stuck_secs for n, s in states.STATES.items() if s.stuck_secs})


class RuntimeValue(unittest.TestCase):
    """`current()` / `age()` / `stuck_limit()` — the API the app drives.

    Each test gets its own StateMachine, so there is no global value to save and restore
    (which is the point of it being an object).
    """

    def setUp(self):
        self.sm = states.StateMachine()

    def test_starts_at_the_default(self):
        self.assertEqual(self.sm.current(), states.DEFAULT)

    def test_apply_sets_current_and_resets_age(self):
        self.sm.apply("thinking")
        self.assertEqual(self.sm.current(), "thinking")
        self.assertLess(self.sm.age(), 5)

    def test_apply_reports_whether_it_changed(self):
        self.sm.apply("idle")
        self.assertTrue(self.sm.apply("thinking"))
        self.assertFalse(self.sm.apply("thinking"))    # re-assert is a no-op

    def test_reasserting_does_not_reset_age(self):
        self.sm.apply("thinking")
        self.sm.apply("thinking")
        self.assertLess(self.sm.age(), 5)

    def test_stuck_limit_follows_the_current_state(self):
        self.sm.apply("thinking")
        self.assertEqual(self.sm.stuck_limit(), states.STATES["thinking"].stuck_secs)
        self.sm.apply("idle")
        self.assertIsNone(self.sm.stuck_limit())

    def test_unknown_state_has_no_stuck_limit(self):
        self.sm.apply("not_a_real_state")
        self.assertIsNone(self.sm.stuck_limit())

    def test_instances_are_independent(self):
        other = states.StateMachine()
        self.sm.apply("thinking")
        self.assertEqual(other.current(), states.DEFAULT)

    def test_unconfigured_transitions_are_inert_not_an_error(self):
        """No bus and no loop wired yet: the value still tracks, nothing raises."""
        self.sm.set_threadsafe("thinking")
        self.assertEqual(self.sm.current(), "thinking")


if __name__ == "__main__":
    unittest.main(verbosity=2)
