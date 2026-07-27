"""Music queue / control state machine — no board, no event loop.

These lock in the behaviour of the ten `_music_*` module globals before they become
instance attributes of `MusicPlayer`.
"""
import unittest

from server import app as dashboard


class _FakeTask:
    """Stands in for the background player asyncio.Task."""

    def __init__(self, done=False):
        self._done = done

    def done(self):
        return self._done


class MusicStateBase(unittest.TestCase):
    """Snapshot and restore every music global so tests can't leak into each other."""

    _GLOBALS = ("_music_queue", "_music_current", "_music_history", "_music_session",
                "_music_task", "_music_cmd", "_music_paused", "_music_shuffle",
                "_music_repeat", "_music_offset", "_music_total")

    def setUp(self):
        self._saved = {n: getattr(dashboard, n) for n in self._GLOBALS}
        dashboard._music_queue = []
        dashboard._music_current = None
        dashboard._music_history = []
        dashboard._music_session = []
        dashboard._music_task = None
        dashboard._music_cmd = None
        dashboard._music_paused = False
        dashboard._music_shuffle = False
        dashboard._music_repeat = True
        dashboard._music_offset = 0
        dashboard._music_total = 1

    def tearDown(self):
        for n, v in self._saved.items():
            setattr(dashboard, n, v)


class Enqueue(MusicStateBase):

    def test_appends_to_queue_and_session(self):
        n = dashboard._music_enqueue([("/a.mp3", "A"), ("/b.mp3", "B")])
        self.assertEqual(n, 2)
        self.assertEqual(dashboard._music_queue, [("/a.mp3", "A"), ("/b.mp3", "B")])
        self.assertEqual(dashboard._music_session, dashboard._music_queue)

    def test_session_records_everything_even_after_the_queue_drains(self):
        dashboard._music_enqueue([("/a.mp3", "A")])
        dashboard._music_queue.clear()
        dashboard._music_enqueue([("/b.mp3", "B")])
        self.assertEqual(len(dashboard._music_session), 2)   # session != queue
        self.assertEqual(len(dashboard._music_queue), 1)


class Pop(MusicStateBase):

    def test_pops_in_order(self):
        dashboard._music_enqueue([("/a.mp3", "A"), ("/b.mp3", "B")])
        self.assertEqual(dashboard._music_pop(), ("/a.mp3", "A"))
        self.assertEqual(dashboard._music_pop(), ("/b.mp3", "B"))

    def test_empty_queue_returns_none(self):
        self.assertIsNone(dashboard._music_pop())

    def test_current_track_moves_into_history(self):
        dashboard._music_current = ("/a.mp3", "A")
        dashboard._music_enqueue([("/b.mp3", "B")])
        dashboard._music_pop()
        self.assertEqual(dashboard._music_history, [("/a.mp3", "A")])

    def test_history_is_capped_at_50(self):
        dashboard._music_history = [("/x%d.mp3" % i, "X%d" % i) for i in range(60)]
        dashboard._music_current = ("/a.mp3", "A")
        dashboard._music_enqueue([("/b.mp3", "B")])
        dashboard._music_pop()
        self.assertEqual(len(dashboard._music_history), 50)
        self.assertEqual(dashboard._music_history[-1], ("/a.mp3", "A"))   # newest kept

    def test_shuffle_still_pops_a_queued_item(self):
        items = [("/a.mp3", "A"), ("/b.mp3", "B"), ("/c.mp3", "C")]
        dashboard._music_enqueue(list(items))
        dashboard._music_shuffle = True
        got = dashboard._music_pop()
        self.assertIn(got, items)
        self.assertEqual(len(dashboard._music_queue), 2)


class Signal(MusicStateBase):
    """`_music_signal` is what both the LLM tool and the dashboard buttons call."""

    def test_shuffle_and_repeat_toggle_without_a_player(self):
        self.assertEqual(dashboard._music_signal("shuffle"), "Shuffle turned on.")
        self.assertTrue(dashboard._music_shuffle)
        self.assertEqual(dashboard._music_signal("shuffle"), "Shuffle turned off.")
        self.assertFalse(dashboard._music_shuffle)

        self.assertEqual(dashboard._music_signal("repeat"), "Continuous play turned off.")
        self.assertFalse(dashboard._music_repeat)
        self.assertEqual(dashboard._music_signal("repeat"), "Continuous play turned on.")

    def test_transport_controls_need_a_running_player(self):
        for action in ("next", "prev", "stop", "pause", "resume"):
            self.assertEqual(dashboard._music_signal(action),
                             "There's no music playing right now.")
        self.assertIsNone(dashboard._music_cmd)

    def test_finished_player_counts_as_no_player(self):
        dashboard._music_task = _FakeTask(done=True)
        self.assertEqual(dashboard._music_signal("next"),
                         "There's no music playing right now.")

    def test_valid_actions_queue_a_one_shot_command(self):
        expected = {"next": "Skipping ahead.", "prev": "Going back a track.",
                    "stop": "Stopped the music.", "pause": "Paused."}
        for action, msg in expected.items():
            dashboard._music_task = _FakeTask()
            dashboard._music_cmd = None
            dashboard._music_paused = False
            self.assertEqual(dashboard._music_signal(action), msg)
            self.assertEqual(dashboard._music_cmd, action)

    def test_redundant_pause_resume_are_reported_not_queued(self):
        dashboard._music_task = _FakeTask()
        dashboard._music_paused = True
        self.assertEqual(dashboard._music_signal("pause"), "It's already paused.")
        self.assertIsNone(dashboard._music_cmd)

        dashboard._music_paused = False
        self.assertEqual(dashboard._music_signal("resume"), "It's already playing.")
        self.assertIsNone(dashboard._music_cmd)

    def test_resume_while_paused_is_queued(self):
        dashboard._music_task = _FakeTask()
        dashboard._music_paused = True
        self.assertEqual(dashboard._music_signal("resume"), "Resumed.")
        self.assertEqual(dashboard._music_cmd, "resume")

    def test_unknown_action_lists_what_is_possible(self):
        dashboard._music_task = _FakeTask()
        out = dashboard._music_signal("teleport")
        self.assertIn("skip", out)
        self.assertIsNone(dashboard._music_cmd)


class Replenish(MusicStateBase):
    """`_replenish` is what makes it feel like a real speaker instead of stopping dead."""

    def test_repeat_off_ends_playback(self):
        dashboard._music_repeat = False
        dashboard._music_session = [("/a.mp3", "A"), ("/b.mp3", "B")]
        self.assertFalse(dashboard._replenish())
        self.assertEqual(dashboard._music_queue, [])

    def test_multi_track_session_loops_the_playlist(self):
        dashboard._music_session = [("/a.mp3", "A"), ("/b.mp3", "B")]
        self.assertTrue(dashboard._replenish())
        self.assertEqual(dashboard._music_queue, dashboard._music_session)

    def test_single_track_session_pulls_a_different_library_track(self):
        """Radio mode: one song queued -> roll into another, never the same one."""
        idx = dashboard.library.tracks()
        if len(idx) < 2:
            self.skipTest("needs >=2 tracks in the local library")
        first = str(idx[0].path)
        dashboard._music_session = [(first, "First")]
        self.assertTrue(dashboard._replenish(exclude=first))
        self.assertEqual(len(dashboard._music_queue), 1)
        self.assertNotEqual(dashboard._music_queue[0][0], first)


class NowPlayingSnapshot(MusicStateBase):
    """`_music_state` is replayed to every reconnecting browser tab."""

    _KEYS = {"track", "artist", "title", "art", "queue",
             "paused", "shuffle", "repeat", "pos", "total"}

    def test_idle_shape(self):
        s = dashboard._music_state()
        self.assertEqual(set(s), self._KEYS)
        self.assertIsNone(s["track"])
        self.assertEqual(s["queue"], [])

    def test_reports_current_track_and_queue_names(self):
        dashboard._music_current = ("/nope/missing.mp3", "Missing Song")
        dashboard._music_enqueue([("/b.mp3", "B"), ("/c.mp3", "C")])
        dashboard._music_offset, dashboard._music_total = 512, 4096
        s = dashboard._music_state()
        self.assertEqual(s["track"], "Missing Song")
        self.assertEqual(s["queue"], ["B", "C"])
        self.assertEqual((s["pos"], s["total"]), (512, 4096))

    def test_unreadable_file_degrades_to_the_display_name(self):
        """A missing/untagged file must not break the now-playing card."""
        dashboard._music_current = ("/nope/missing.mp3", "Missing Song")
        s = dashboard._music_state()
        self.assertIsNone(s["artist"])
        self.assertIsNone(s["title"])
        self.assertFalse(s["art"])

    def test_json_serialisable(self):
        import json
        dashboard._music_current = ("/nope/missing.mp3", "Missing Song")
        json.dumps(dashboard._music_state())      # must not raise


class PlayNow(MusicStateBase):
    """`_play_now` backs the library browser (no LLM in the loop)."""

    def test_replaces_the_queue_and_skips_the_current_track(self):
        dashboard._music_task = _FakeTask()
        dashboard._music_enqueue([("/old.mp3", "Old")])
        self.assertTrue(dashboard._play_now([("/new.mp3", "New")]))
        self.assertEqual(dashboard._music_queue, [("/new.mp3", "New")])
        self.assertEqual(dashboard._music_session, [("/new.mp3", "New")])
        self.assertEqual(dashboard._music_cmd, "next")   # roll into the new queue

    def test_empty_items_is_a_no_op(self):
        self.assertFalse(dashboard._play_now([]))
        self.assertEqual(dashboard._music_queue, [])

    def test_shuffle_flag_is_applied_when_given(self):
        dashboard._music_task = _FakeTask()
        dashboard._play_now([("/a.mp3", "A")], shuffle=True)
        self.assertTrue(dashboard._music_shuffle)

    def test_shuffle_is_left_alone_when_omitted(self):
        dashboard._music_task = _FakeTask()
        dashboard._music_shuffle = True
        dashboard._play_now([("/a.mp3", "A")])
        self.assertTrue(dashboard._music_shuffle)


if __name__ == "__main__":
    unittest.main(verbosity=2)
