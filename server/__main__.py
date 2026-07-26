"""Entrypoint: ``python -m server`` serves the dashboard/brain.

Localhost-only by design — the browser dashboard runs on the same machine as the
brain, while the device is reached outward over the LAN (see server.boardctl).
The host/port move into ``config/server.yaml`` in the config step.
"""
import uvicorn

from .app import app


def main():
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")


if __name__ == "__main__":
    main()
