"""The device: the board's TCP client, mic recording, endpoint detection, and presence.

The board is **single-connection and half-duplex** (one I2S bus), so every transaction
goes through one lock in :class:`~server.device.client.BoardClient`.
:class:`~server.device.presence.DevicePresence` is the separate question of whether a
session has adopted a board and whether it last answered.
"""
from .client import BoardClient
from .clock import BoardClock
from .events import NudgeListener
from .presence import DevicePresence
from .recorder import BoardRecorder

__all__ = ["BoardClient", "BoardClock", "BoardRecorder", "DevicePresence",
           "NudgeListener"]
