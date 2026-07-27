"""Device ownership: the floor, leases, scoped cancellation, and the listen gate.

These are the regression tests for the two bugs the flag soup caused: speech paths that
never took the turn lock (so they fought a live call for the half-duplex board), and a
single global interrupt that made silencing a timer kill unrelated music.
"""
import asyncio
import unittest

from server import session as sess
from server.session import DeviceFloor, Lease, ListenGate


class Leases(unittest.TestCase):

    def test_starts_neither_cancelled_nor_streaming(self):
        lease = Lease(sess.SPEECH)
        self.assertFalse(lease.stopped)
        self.assertFalse(lease.is_streaming)

    def test_cancel_is_visible_to_the_playback_loop(self):
        lease = Lease(sess.SPEECH)
        lease.cancel()
        self.assertTrue(lease.stopped)

    def test_cancel_is_idempotent(self):
        lease = Lease(sess.MUSIC)
        lease.cancel()
        lease.cancel()
        self.assertTrue(lease.stopped)

    def test_streaming_is_scoped_to_the_block(self):
        lease = Lease(sess.MUSIC)
        with lease.streaming():
            self.assertTrue(lease.is_streaming)
        self.assertFalse(lease.is_streaming)

    def test_streaming_nests(self):
        """A reply followed by a queued multilingual clip runs under one lease."""
        lease = Lease(sess.SPEECH)
        with lease.streaming():
            with lease.streaming():
                self.assertTrue(lease.is_streaming)
            self.assertTrue(lease.is_streaming)      # outer block still active
        self.assertFalse(lease.is_streaming)

    def test_streaming_is_released_on_error(self):
        lease = Lease(sess.SPEECH)
        try:
            with lease.streaming():
                raise RuntimeError("playback blew up")
        except RuntimeError:
            pass
        self.assertFalse(lease.is_streaming)

    def test_repr_is_informative(self):
        lease = Lease(sess.MUSIC)
        self.assertIn("music", repr(lease))
        lease.cancel()
        self.assertIn("cancelled", repr(lease))


class Floor(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.floor = DeviceFloor()

    async def test_idle_when_nothing_holds_it(self):
        self.assertFalse(self.floor.busy)
        self.assertFalse(self.floor.streaming)
        self.assertEqual(self.floor.activity, sess.IDLE)
        self.assertIsNone(self.floor.lease)

    async def test_claim_reports_the_activity(self):
        async with self.floor.claim(sess.SPEECH) as lease:
            self.assertTrue(self.floor.busy)
            self.assertEqual(self.floor.activity, sess.SPEECH)
            self.assertIs(self.floor.lease, lease)

    async def test_released_after_the_block(self):
        async with self.floor.claim(sess.SPEECH):
            pass
        self.assertFalse(self.floor.busy)
        self.assertEqual(self.floor.activity, sess.IDLE)

    async def test_released_even_when_the_body_raises(self):
        with self.assertRaises(RuntimeError):
            async with self.floor.claim(sess.SPEECH):
                raise RuntimeError("boom")
        self.assertFalse(self.floor.busy)
        async with self.floor.claim(sess.MUSIC):      # not deadlocked
            pass

    async def test_busy_does_not_imply_streaming(self):
        """An assistant turn owns the floor during LLM time, when the device is silent.
        This is what lets the telemetry poller keep working while Aria thinks."""
        async with self.floor.claim(sess.SPEECH) as lease:
            self.assertTrue(self.floor.busy)
            self.assertFalse(self.floor.streaming)
            with lease.streaming():
                self.assertTrue(self.floor.streaming)
            self.assertFalse(self.floor.streaming)

    async def test_claims_are_serialised(self):
        """The device is half-duplex, so two activities must never overlap."""
        order = []

        async def activity(name, hold):
            async with self.floor.claim(name):
                order.append("start:" + name)
                await asyncio.sleep(hold)
                order.append("end:" + name)

        await asyncio.gather(activity(sess.SPEECH, 0.05), activity(sess.MUSIC, 0.05))
        # whoever went first must have finished before the other started
        self.assertEqual(order[1][:3], "end")
        self.assertEqual(len(order), 4)

    async def test_a_second_claim_waits(self):
        entered = asyncio.Event()

        async def second():
            async with self.floor.claim(sess.MUSIC):
                entered.set()

        async with self.floor.claim(sess.SPEECH):
            task = asyncio.create_task(second())
            await asyncio.sleep(0.02)
            self.assertFalse(entered.is_set())        # blocked while we hold it
        await asyncio.wait_for(task, timeout=1)
        self.assertTrue(entered.is_set())

    async def test_reused_lease_survives_release_and_reclaim(self):
        """The music player releases the floor while paused but must stay cancellable."""
        lease = Lease(sess.MUSIC)
        async with self.floor.claim(sess.MUSIC, lease) as first:
            self.assertIs(first, lease)
        lease.cancel()                               # cancelled while the floor was free
        async with self.floor.claim(sess.MUSIC, lease) as second:
            self.assertIs(second, lease)
            self.assertTrue(second.stopped)          # the stop was not lost


class ScopedCancellation(unittest.IsolatedAsyncioTestCase):
    """The B7 regression: a stop must reach only the activity it was aimed at."""

    async def asyncSetUp(self):
        self.floor = DeviceFloor()

    async def test_cancel_with_no_holder_is_a_no_op(self):
        self.assertFalse(self.floor.cancel())

    async def test_untargeted_cancel_stops_whatever_holds_it(self):
        async with self.floor.claim(sess.SPEECH) as lease:
            self.assertTrue(self.floor.cancel())
            self.assertTrue(lease.stopped)

    async def test_targeted_cancel_hits_a_matching_activity(self):
        async with self.floor.claim(sess.ALERT) as lease:
            self.assertTrue(self.floor.cancel(sess.ALERT))
            self.assertTrue(lease.stopped)

    async def test_dismissing_a_timer_cannot_stop_music(self):
        """The bug: one global interrupt flag meant Stop on a ringing timer also killed
        whatever music or speech happened to be playing."""
        async with self.floor.claim(sess.MUSIC) as music:
            self.assertFalse(self.floor.cancel(sess.ALERT))
            self.assertFalse(music.stopped)

    async def test_dismissing_a_timer_cannot_stop_a_reply(self):
        async with self.floor.claim(sess.SPEECH) as speech:
            self.assertFalse(self.floor.cancel(sess.ALERT))
            self.assertFalse(speech.stopped)

    async def test_hangup_stops_the_current_speech(self):
        """An untargeted cancel is what /api/call/end uses: stop whatever is playing."""
        async with self.floor.claim(sess.SPEECH) as speech:
            self.floor.cancel()
            self.assertTrue(speech.stopped)


class Gate(unittest.TestCase):

    def test_starts_open(self):
        self.assertFalse(ListenGate().stopped)

    def test_stop_then_reset(self):
        gate = ListenGate()
        gate.stop()
        self.assertTrue(gate.stopped)
        gate.reset()
        self.assertFalse(gate.stopped)

    def test_stop_is_idempotent(self):
        gate = ListenGate()
        gate.stop()
        gate.stop()
        self.assertTrue(gate.stopped)


class RoutesClaimTheFloor(unittest.IsolatedAsyncioTestCase):
    """Was B5: several speech paths drove the board with no lease at all, so a typed
    "say this" or a greeting fought a live call for the one I2S bus."""

    def routes(self):
        """Every route body in server/api, one at a time."""
        import inspect

        from server.api import ROUTERS

        for module in ROUTERS:
            # Route handlers are nested in router(aria), so each @api.<verb> block is one
            # route. Splitting on the decorator is enough to check them individually — and
            # it covers routes added later, which naming four functions did not.
            for block in inspect.getsource(module).split("\n    @api.")[1:]:
                yield module.__name__, block

    async def test_every_route_that_makes_sound_claims_the_floor(self):
        for name, block in self.routes():
            if "turns.speak" in block or "turns.play" in block:
                self.assertIn("floor.claim(", block,
                              "%s: a route drives audio without claiming the floor" % name)

    async def test_a_turn_owns_the_device_for_its_whole_duration(self):
        """Including LLM time, so a typed message can't interleave with the call loop."""
        import inspect

        from server.brain.turn import TurnRunner

        self.assertIn("floor.claim(", inspect.getsource(TurnRunner.respond))

    async def test_playback_helpers_take_a_lease(self):
        """So a stop is always scoped, never global."""
        import inspect

        from server.brain.turn import TurnRunner
        from server.music.player import MusicPlayer

        for owner, names in ((TurnRunner, ("play", "speak", "speak_streaming",
                                           "play_pending")),
                             (MusicPlayer, ("_play", "_stream_segment",
                                            "_wait_while_paused"))):
            for name in names:
                sig = inspect.signature(getattr(owner, name))
                self.assertEqual(list(sig.parameters)[1], "lease",
                                 "%s.%s should take a lease" % (owner.__name__, name))

    async def test_no_global_interrupt_flags_remain(self):
        """The three module-level booleans this package replaced."""
        import importlib

        from server.api import ROUTERS

        for module in (importlib.import_module("server.aria"),) + ROUTERS:
            for gone in ("_interrupt", "_dispatching", "_stop_listen", "_get_lock"):
                self.assertFalse(hasattr(module, gone),
                                 "%s.%s should be gone" % (module.__name__, gone))


if __name__ == "__main__":
    unittest.main(verbosity=2)
