"""The device: the board's TCP client, mic recording, and endpoint detection.

The board is **single-connection and half-duplex** (one I2S bus), so every transaction
goes through one lock in :class:`~server.device.client.BoardClient`.
"""
from .client import BoardClient
from .recorder import BoardRecorder

__all__ = ["BoardClient", "BoardRecorder"]
