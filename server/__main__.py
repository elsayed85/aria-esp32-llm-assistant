"""Entrypoint: ``python -m server`` serves the dashboard/brain.

Localhost-only by design — the browser dashboard runs on the same machine as the
brain, while the device is reached outward over the LAN (see server.boardctl).
The host/port move into ``config/server.yaml`` in the config step.
"""
import uvicorn

from .app import app
from .config import cfg


def main():
    uvicorn.run(app, host=cfg.server.network.host, port=cfg.server.network.port,
                log_level="warning")


if __name__ == "__main__":
    main()
