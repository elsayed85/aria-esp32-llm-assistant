"""The board's fast path in: a press arrives as a connection, not on the next poll.

Two halves, tested separately. The listener is exercised over a **real loopback socket**, because
the thing worth proving is that a connection from the board actually reaches the button watcher —
a mocked reader would prove nothing about the wiring. The watcher's side is tested on timing: that
a nudge cuts the sleep short, and that losing one costs a second rather than a press.
"""
import asyncio
import time
import unittest

from server.buttons import ButtonWatcher
from server.device.events import NudgeListener


async def knock(port, payload=b"btn\n"):
    """What the firmware's nudge_server() does: connect, write a line, close."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(payload)
    await writer.drain()
    writer.close()


class Listener(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.hits = []
        self.listener = NudgeListener(lambda: self.hits.append(time.time()), 0)
        self.assertTrue(await self.listener.start())
        self.port = self.listener.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.listener.stop()

    async def test_a_knock_calls_the_handler(self):
        await knock(self.port)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.hits), 1)

    async def test_every_knock_counts(self):
        for _ in range(3):
            await knock(self.port)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.hits), 3)
        self.assertEqual(self.listener.nudges, 3)

    async def test_the_payload_is_ignored(self):
        """It's a nudge, not the press — the latch on the board stays the source of truth."""
        await knock(self.port, b"anything at all\n")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.hits), 1)

    async def test_a_connection_that_sends_nothing_still_nudges(self):
        """A half-open connection shouldn't strand the fast path; read, give up, carry on."""
        _, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.close()
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.hits), 1)

    async def test_a_throwing_handler_does_not_kill_the_listener(self):
        boom = NudgeListener(lambda: 1 / 0, 0)
        await boom.start()
        port = boom.server.sockets[0].getsockname()[1]
        try:
            await knock(port)
            await asyncio.sleep(0.05)
            await knock(port)                  # still serving after the first blew up
            await asyncio.sleep(0.05)
            self.assertEqual(boom.nudges, 2)
        finally:
            await boom.stop()

    async def test_a_port_already_in_use_degrades_instead_of_raising(self):
        """Presses then arrive on the poll cadence, exactly as they did before."""
        second = NudgeListener(lambda: None, self.port)
        self.assertFalse(await second.start())
        self.assertIsNone(second.server)

    async def test_stop_is_idempotent(self):
        await self.listener.stop()
        await self.listener.stop()             # must not raise


class _Stub:
    """Enough of the watcher's collaborators to let run()/wait() be exercised."""

    def __init__(self):
        self.current_state = "idle"
        self.active = False
        self.streaming = False
        self.any_ringing = False

    # states / call / floor / scheduler / bus, all in one
    def current(self):
        return self.current_state

    def swallowing(self):
        return False

    async def emit(self, *a, **kw):
        pass


class WatcherWait(unittest.IsolatedAsyncioTestCase):

    def make(self):
        stub = _Stub()
        w = ButtonWatcher(board=None, bus=stub, states=stub, floor=stub, call=stub,
                          scheduler=stub, turns=None, brain=None, spawn=lambda c: None)
        w._nudged = asyncio.Event()
        return w

    async def test_a_nudge_cuts_the_wait_short(self):
        w = self.make()
        w.IDLE_POLL = 5.0                      # would otherwise be a long sleep
        w.nudge()
        t0 = time.monotonic()
        await w.wait()
        self.assertLess(time.monotonic() - t0, 0.5)

    async def test_without_a_nudge_it_waits_out_the_cadence(self):
        w = self.make()
        w.IDLE_POLL = 0.15
        t0 = time.monotonic()
        await w.wait()
        self.assertGreaterEqual(time.monotonic() - t0, 0.12)

    async def test_the_nudge_is_consumed_not_sticky(self):
        """Otherwise one press would make the loop spin at full speed forever."""
        w = self.make()
        w.IDLE_POLL = 0.15
        w.nudge()
        await w.wait()                         # fast
        t0 = time.monotonic()
        await w.wait()                         # back to the cadence
        self.assertGreaterEqual(time.monotonic() - t0, 0.12)

    async def test_a_nudge_arriving_mid_wait_still_wakes_it(self):
        w = self.make()
        w.IDLE_POLL = 5.0
        asyncio.get_running_loop().call_later(0.05, w.nudge)
        t0 = time.monotonic()
        await w.wait()
        self.assertLess(time.monotonic() - t0, 1.0)

    async def test_nudging_before_the_loop_starts_is_harmless(self):
        """The Event is created in run(); a nudge before that must not explode."""
        stub = _Stub()
        w = ButtonWatcher(board=None, bus=stub, states=stub, floor=stub, call=stub,
                          scheduler=stub, turns=None, brain=None, spawn=lambda c: None)
        w.nudge()                              # no Event yet
        w.IDLE_POLL = 0.05
        await w.wait()                         # falls back to a plain sleep

    async def test_a_press_still_arrives_when_the_nudge_is_lost(self):
        """The nudge is an optimisation: the poll remains the reader, so nothing is missed."""
        w = self.make()
        w.IDLE_POLL = 0.05
        await w.wait()                         # no nudge at all
        acted = await w.handle({"btn": "k1", "vol": 40})
        self.assertEqual(acted, "k1")


if __name__ == "__main__":
    unittest.main()
