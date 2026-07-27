"""The music queue / control state machine.

Exercises MusicPlayer directly with stub collaborators, so there is no board, no event
loop work and no audio. The behaviour pinned here is what the ten `_music_*` module
globals used to hold.
"""
import unittest
from pathlib import Path

from server import session as sess
from server.music.player import ENDED, PREV, STOPPED, MusicPlayer


class _Track:
    """Stands in for a library Track (path + display name)."""

    def __init__(self, name, path=None):
        self.name = name
        self.path = Path(path or ("/music/%s.mp3" % name.lower().replace(" ", "_")))


class _StubLibrary:
    """Library with a fixed track list, for the radio-refill path."""

    def __init__(self, tracks=()):
        self._tracks = list(tracks)
        self.tags = _StubTags()

    def random_other(self, exclude=None):
        pool = [t for t in self._tracks if str(t.path) != str(exclude)]
        return pool[0] if pool else None


class _StubTags:
    available = False

    def read(self, path):
        raise AssertionError("not reached when available is False")


class _StubBus:
    def __init__(self):
        self.events = []

    async def emit(self, t, **data):
        self.events.append((t, data))


class _StubStates:
    def __init__(self):
        self.transitions = []

    async def set(self, name):
        self.transitions.append(name)


class _FakeTask:
    """Stands in for the background player asyncio.Task."""

    def __init__(self, done=False):
        self._done = done

    def done(self):
        return self._done


def make_player(tracks=(), in_call=False):
    player = MusicPlayer(board=None, library=_StubLibrary(tracks), bus=_StubBus(),
                         states=_StubStates(), floor=sess.DeviceFloor(),
                         in_call=lambda: in_call)
    return player


class Enqueue(unittest.TestCase):

    def test_appends_to_queue_and_session(self):
        p = make_player()
        self.assertEqual(p.enqueue([_Track("A"), _Track("B")]), 2)
        self.assertEqual([n for _, n in p.queue], ["A", "B"])
        self.assertEqual(p.played, p.queue)

    def test_session_records_everything_even_after_the_queue_drains(self):
        p = make_player()
        p.enqueue([_Track("A")])
        p.queue.clear()
        p.enqueue([_Track("B")])
        self.assertEqual(len(p.played), 2)          # played != queue
        self.assertEqual(len(p.queue), 1)

    def test_queue_holds_path_and_display_name(self):
        p = make_player()
        p.enqueue([_Track("Al Leila", "/music/al leila.mp3")])
        self.assertEqual(p.queue, [("/music/al leila.mp3", "Al Leila")])

    def test_enqueue_nothing(self):
        p = make_player()
        self.assertEqual(p.enqueue([]), 0)
        self.assertEqual(p.queue, [])


class Pop(unittest.TestCase):

    def test_pops_in_order(self):
        p = make_player()
        p.enqueue([_Track("A"), _Track("B")])
        self.assertEqual(p._pop()[1], "A")
        self.assertEqual(p._pop()[1], "B")

    def test_empty_queue_returns_none(self):
        self.assertIsNone(make_player()._pop())

    def test_current_track_moves_into_history(self):
        p = make_player()
        p.current = ("/a.mp3", "A")
        p.enqueue([_Track("B")])
        p._pop()
        self.assertEqual(p.history, [("/a.mp3", "A")])

    def test_history_is_capped(self):
        p = make_player()
        p.history = [("/x%d.mp3" % i, "X%d" % i) for i in range(60)]
        p.current = ("/a.mp3", "A")
        p.enqueue([_Track("B")])
        p._pop()
        self.assertEqual(len(p.history), p.HISTORY_LIMIT)
        self.assertEqual(p.history[-1], ("/a.mp3", "A"))     # newest kept

    def test_shuffle_still_pops_a_queued_item(self):
        p = make_player()
        p.enqueue([_Track("A"), _Track("B"), _Track("C")])
        expected = list(p.queue)
        p.shuffle = True
        self.assertIn(p._pop(), expected)
        self.assertEqual(len(p.queue), 2)


class Signal(unittest.TestCase):
    """`signal` is what both the LLM tool and the dashboard buttons call."""

    def test_shuffle_and_repeat_toggle_without_a_player(self):
        p = make_player()
        self.assertEqual(p.signal("shuffle"), "Shuffle turned on.")
        self.assertTrue(p.shuffle)
        self.assertEqual(p.signal("shuffle"), "Shuffle turned off.")
        self.assertFalse(p.shuffle)

        self.assertEqual(p.signal("repeat"), "Continuous play turned off.")
        self.assertFalse(p.repeat)
        self.assertEqual(p.signal("repeat"), "Continuous play turned on.")

    def test_transport_controls_need_a_running_player(self):
        p = make_player()
        for action in ("next", "prev", "stop", "pause", "resume"):
            self.assertEqual(p.signal(action), "There's no music playing right now.")
        self.assertIsNone(p._cmd)

    def test_finished_player_counts_as_no_player(self):
        p = make_player()
        p._task = _FakeTask(done=True)
        self.assertFalse(p.running)
        self.assertEqual(p.signal("next"), "There's no music playing right now.")

    def test_valid_actions_queue_a_one_shot_command(self):
        for action, msg in (("next", "Skipping ahead."), ("prev", "Going back a track."),
                            ("stop", "Stopped the music."), ("pause", "Paused.")):
            p = make_player()
            p._task = _FakeTask()
            self.assertEqual(p.signal(action), msg)
            self.assertEqual(p._cmd, action)

    def test_redundant_pause_resume_are_reported_not_queued(self):
        p = make_player()
        p._task = _FakeTask()
        p.paused = True
        self.assertEqual(p.signal("pause"), "It's already paused.")
        self.assertIsNone(p._cmd)

        p.paused = False
        self.assertEqual(p.signal("resume"), "It's already playing.")
        self.assertIsNone(p._cmd)

    def test_resume_while_paused_is_queued(self):
        p = make_player()
        p._task = _FakeTask()
        p.paused = True
        self.assertEqual(p.signal("resume"), "Resumed.")
        self.assertEqual(p._cmd, "resume")

    def test_unknown_action_lists_what_is_possible(self):
        p = make_player()
        p._task = _FakeTask()
        out = p.signal("teleport")
        self.assertIn("skip", out)
        self.assertIsNone(p._cmd)


class Replenish(unittest.TestCase):
    """What makes it feel like a real speaker instead of stopping dead."""

    def test_repeat_off_ends_playback(self):
        p = make_player()
        p.repeat = False
        p.played = [("/a.mp3", "A"), ("/b.mp3", "B")]
        self.assertFalse(p._replenish())
        self.assertEqual(p.queue, [])

    def test_multi_track_session_loops_the_playlist(self):
        p = make_player()
        p.played = [("/a.mp3", "A"), ("/b.mp3", "B")]
        self.assertTrue(p._replenish())
        self.assertEqual(p.queue, p.played)

    def test_single_track_session_pulls_a_different_library_track(self):
        """Radio mode: one song queued -> roll into another, never the same one."""
        p = make_player(tracks=[_Track("A", "/a.mp3"), _Track("B", "/b.mp3")])
        p.played = [("/a.mp3", "A")]
        self.assertTrue(p._replenish(exclude="/a.mp3"))
        self.assertEqual(p.queue, [("/b.mp3", "B")])

    def test_nothing_else_in_the_library_ends_playback(self):
        p = make_player(tracks=[_Track("A", "/a.mp3")])
        p.played = [("/a.mp3", "A")]
        self.assertFalse(p._replenish(exclude="/a.mp3"))
        self.assertEqual(p.queue, [])


class NowPlayingSnapshot(unittest.TestCase):
    """`snapshot` is replayed to every reconnecting browser tab."""

    KEYS = {"track", "artist", "title", "art", "queue",
            "paused", "shuffle", "repeat", "pos", "total"}

    def test_idle_shape(self):
        s = make_player().snapshot()
        self.assertEqual(set(s), self.KEYS)
        self.assertIsNone(s["track"])
        self.assertEqual(s["queue"], [])

    def test_reports_current_track_and_queue_names(self):
        p = make_player()
        p.current = ("/nope/missing.mp3", "Missing Song")
        p.enqueue([_Track("B"), _Track("C")])
        p.offset, p.total = 512, 4096
        s = p.snapshot()
        self.assertEqual(s["track"], "Missing Song")
        self.assertEqual(s["queue"], ["B", "C"])
        self.assertEqual((s["pos"], s["total"]), (512, 4096))

    def test_unreadable_tags_degrade_to_the_display_name(self):
        p = make_player()
        p.current = ("/nope/missing.mp3", "Missing Song")
        s = p.snapshot()
        self.assertIsNone(s["artist"])
        self.assertIsNone(s["title"])
        self.assertFalse(s["art"])

    def test_json_serialisable(self):
        import json
        p = make_player()
        p.current = ("/nope/missing.mp3", "Missing Song")
        json.dumps(p.snapshot())

    def test_artwork_path_follows_the_current_track(self):
        p = make_player()
        self.assertIsNone(p.artwork_path())
        p.current = ("/music/x.mp3", "X")
        self.assertEqual(p.artwork_path(), "/music/x.mp3")


class PlayNow(unittest.TestCase):
    """Backs the library browser (no LLM in the loop)."""

    def test_replaces_the_queue_and_skips_the_current_track(self):
        p = make_player()
        p._task = _FakeTask()
        p.enqueue([_Track("Old")])
        self.assertTrue(p.play_now([_Track("New")]))
        self.assertEqual([n for _, n in p.queue], ["New"])
        self.assertEqual([n for _, n in p.played], ["New"])
        self.assertEqual(p._cmd, "next")        # roll into the new queue

    def test_empty_items_is_a_no_op(self):
        p = make_player()
        self.assertFalse(p.play_now([]))
        self.assertEqual(p.queue, [])

    def test_shuffle_flag_is_applied_when_given(self):
        p = make_player()
        p._task = _FakeTask()
        p.play_now([_Track("A")], shuffle=True)
        self.assertTrue(p.shuffle)

    def test_shuffle_is_left_alone_when_omitted(self):
        p = make_player()
        p._task = _FakeTask()
        p.shuffle = True
        p.play_now([_Track("A")])
        self.assertTrue(p.shuffle)


class Independence(unittest.TestCase):
    """The point of it being an object: two players share nothing."""

    def test_queues_are_not_shared(self):
        a, b = make_player(), make_player()
        a.enqueue([_Track("A")])
        self.assertEqual(b.queue, [])

    def test_settings_are_not_shared(self):
        a, b = make_player(), make_player()
        a.shuffle = True
        self.assertFalse(b.shuffle)


class Outcomes(unittest.TestCase):
    """The run loop's vocabulary, asserted so a rename can't silently change behaviour."""

    def test_outcome_values(self):
        self.assertEqual((ENDED, PREV, STOPPED), ("end", "prev", "stop"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
