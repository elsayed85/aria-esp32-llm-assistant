"""Which board we're pointed at, whether a session has adopted it, and whether it answers.

Two separate questions, deliberately, because conflating them was B12:

* **connected** — session *intent*: a device has been selected or adopted (the browser
  handshake, ``/api/select``, or :meth:`DevicePresence.adopt`). Only a user action clears
  it, so a successful poll can't undo a deliberate disconnect.
* **online** — the last *observed* reachability, refreshed whenever we actually talk to the
  board. ``None`` means "not known yet" and is treated optimistically, so the very first
  command after a restart is never refused.

Before this, ``connected`` was set once and never cleared: a board that silently vanished
was still reported as available, and the music and speech tools cheerfully promised playback
to a dead device. The tools ask :attr:`available` instead, and every board command they send
goes through :meth:`command`, which records what it just learned — so honesty costs no extra
probe.
"""


class DevicePresence:
    """The board's address and our belief about it. Wraps one
    :class:`~server.device.client.BoardClient`."""

    def __init__(self, board):
        self.board = board
        self.ip = board.host
        self.port = board.port
        self.connected = False
        self.online = None            # unknown — not False

    # ---------- what the tools ask ----------
    @property
    def available(self):
        """True unless we have positive evidence the board is unreachable."""
        return bool(self.connected) and self.online is not False

    def command(self, line):
        """Send one board command on behalf of a tool; None if the board didn't answer.

        Blocking, so it runs on the tool worker thread. Failure is not raised because every
        caller's job is to turn it into a sentence, not a stack trace.
        """
        try:
            resp = self.board.command(line)
        except Exception:
            self.online = False
            return None
        self.online = True
        return resp

    def observe(self, online):
        """Record what a probe or a telemetry poll just learned about reachability."""
        self.online = bool(online)

    # ---------- session intent ----------
    def connect(self):
        """Adopt the current target (the browser handshake). Reachability goes back to
        unknown rather than a stale False, so the next use re-learns it."""
        self.connected = True
        self.online = None

    def disconnect(self):
        """A user-driven disconnect. The address is kept, so reconnecting is one call."""
        self.connected = False

    def select(self, ip, port):
        """Point control at a board — the device picker's choice — and adopt it.

        No probe: the picker has already checked reachability, and probing again is what
        made connecting feel slow.
        """
        self.ip, self.port = ip, int(port)
        self.board.set_target(self.ip, self.port)
        self.connect()

    def adopt(self):
        """Mark the default board connected without a browser handshake.

        Direct playback (``/api/music/play``, the dashboard's own buttons) streams to the
        known WiFi board; the one-time spoken greeting is not a prerequisite. If nothing has
        connected yet — the boot probe failed and the picker was shown, the server was
        restarted, or the API was called directly — adopt the default target so playback
        still works. Unlike :meth:`connect` this keeps what we know about reachability: if
        the board is known dead, the player degrades honestly instead of promising audio.
        """
        if self.connected:
            return
        self.board.set_target(self.ip, self.port)
        self.connected = True

    def snapshot(self):
        """The shape the dashboard's device list reports as ``active``."""
        return {"ip": self.ip, "port": self.port,
                "connected": self.connected, "online": self.online}

    def __repr__(self):
        return "DevicePresence(%s:%s, connected=%s, online=%s)" % (
            self.ip, self.port, self.connected, self.online)


__all__ = ["DevicePresence"]
