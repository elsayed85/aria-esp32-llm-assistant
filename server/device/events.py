"""The board knocking on our door: a press has landed, ask now.

Everything else in this project has the server asking and the board answering, because the board
is a TCP *server* on :8888 and takes one connection at a time. Buttons were the one place that
model cost real, felt latency: presses are latched on the board and collected with ``BTNGET``, and
the collection loop backs off to ~1.2 s when nothing is happening. So pressing K2 on an idle device
could sit there for over a second before the server even knew.

This is the other direction. When a button latches, the board opens a connection to us and says so,
and the poll loop wakes up immediately instead of finishing its sleep.

Two deliberate design choices:

* **the nudge carries no payload.** It is not the press — it's "there is a press waiting". The
  latch on the board stays the single source of truth and ``BTNGET`` stays its only reader, so a
  nudge cannot double-fire a press, cannot arrive out of order with a poll, and cannot confuse the
  call's swallow logic. Lose one and the ordinary poll still finds the press a second later.
* **it carries no authority either.** Anything on the local network can connect and cause the
  server to read the board's button latch a little sooner than it would have. That is the entire
  blast radius: if nothing is latched, nothing happens. Worth knowing, not worth a handshake.

The board learns where to knock from whoever last talked to it (``_peer`` in the firmware), so
there is nothing to configure on the device side.
"""
import asyncio

#: How long to wait for the nudge line before giving up on a connection. It's one short write on
#: a LAN; anything slower is a stray connection, not the board.
READ_TIMEOUT = 2.0


class NudgeListener:
    """Listens for the board's "a press is waiting" connections and calls ``on_nudge``.

    Never fatal: if the port can't be bound (already in use, sandboxed), it says so and the button
    loop keeps working exactly as it did before — on its poll cadence.
    """

    def __init__(self, on_nudge, port, host="0.0.0.0"):
        self.on_nudge = on_nudge
        self.port = int(port)
        self.host = host
        self.server = None
        self.nudges = 0            # for the dashboard/diagnostics: is the fast path being used?

    async def start(self):
        """Bind and serve. Returns True if the fast path is live."""
        try:
            self.server = await asyncio.start_server(self._handle, self.host, self.port)
        except OSError as e:
            print("button nudge listener unavailable on :%d (%s); "
                  "presses will arrive on the poll cadence instead" % (self.port, e))
            return False
        return True

    async def _handle(self, reader, writer):
        try:
            # Read the line and throw it away — see the note above on why this is a nudge and not
            # the press itself. Bounded so a stray connection can't hold a task open forever.
            await asyncio.wait_for(reader.readline(), READ_TIMEOUT)
        except (asyncio.TimeoutError, OSError):
            pass
        finally:
            try:
                writer.close()
            except OSError:
                pass
        self.nudges += 1
        try:
            self.on_nudge()
        except Exception as e:
            print("button nudge handler failed: %s" % e)

    async def stop(self):
        if self.server is None:
            return
        self.server.close()
        try:
            await self.server.wait_closed()
        except Exception:
            pass
        self.server = None


__all__ = ["NudgeListener", "READ_TIMEOUT"]
