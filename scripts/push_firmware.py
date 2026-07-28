"""Deploy firmware to the board over WiFi, using its PUSH command — no USB cable.

Until the board grew PUSH, every firmware change needed the Mac physically wired to it, which
`docs/FIRMWARE.md` stated as a flat limitation ("There is no firmware-over-WiFi path"). This is
that path. It is deliberately boring:

  * one connection per file, because the board serves exactly one at a time;
  * a sha256 sent with each file and verified on the device before it replaces anything, since
    the failure mode on this link is a lost or truncated segment, not a corrupted one;
  * the reboot is a separate, final step, so a two-file deploy can't restart the board halfway
    through and come up with one new file and one old one;
  * and it waits for the board to answer again afterwards, so "deployed" means the new firmware
    is actually serving rather than merely copied.

If the pushed firmware is broken, the board's own boot supervisor (firmware/main.py) puts the
previous copy back — this script doesn't have to.

Usage:
    python scripts/push_firmware.py --host 192.168.178.117 firmware/voice_server.py ...
    make push
"""
import argparse
import hashlib
import socket
import sys
import time
from pathlib import Path

PORT = 8888
CONNECT_TIMEOUT = 5.0
REPLY_TIMEOUT = 30.0        # the board answers only after writing the whole file to flash:
#                             ~55 KB of firmware over 2.4 GHz plus littlefs writes, and it is
#                             feeding its watchdog throughout. Measured well under this, but a
#                             weak link is the normal case here, not the exception.
REBOOT_WAIT = 30.0          # WiFi rejoin after a reset is usually 3-6 s, occasionally slower
POLL_EVERY = 1.0


def _reply(sock):
    """Read one newline-terminated reply. The board pads short ones; strip and return."""
    data = b""
    while b"\n" not in data:
        chunk = sock.recv(256)
        if not chunk:
            break
        data += chunk
    return data.decode(errors="replace").strip()


def command(host, line, timeout=REPLY_TIMEOUT, payload=None):
    """One command (optionally followed by raw bytes) on its own connection."""
    sock = socket.create_connection((host, PORT), timeout=CONNECT_TIMEOUT)
    try:
        sock.settimeout(timeout)
        sock.sendall((line + "\n").encode())
        if payload is not None:
            sock.sendall(payload)
        return _reply(sock)
    finally:
        sock.close()


def push_file(host, path):
    """Send one file; returns the board's reply line."""
    blob = Path(path).read_bytes()
    sha = hashlib.sha256(blob).hexdigest()
    name = Path(path).name
    reply = command(host, "PUSH %s %d %s" % (name, len(blob), sha), payload=blob)
    if reply.startswith("ERR"):
        raise RuntimeError("%s rejected: %s" % (name, reply))
    print("  pushed %-22s %6d bytes  %s" % (name, len(blob), reply))
    return reply


def wait_until_up(host, limit=REBOOT_WAIT):
    """Block until the board answers STATUS again, or give up and say so."""
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        time.sleep(POLL_EVERY)
        try:
            reply = command(host, "STATUS", timeout=3.0)
            if reply and not reply.startswith("ERR"):
                return reply
        except OSError:
            pass                # still rebooting / rejoining
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="+", help="files to push (name only lands on the board)")
    ap.add_argument("--host", required=True, help="board IP")
    ap.add_argument("--no-reboot", action="store_true",
                    help="push the files but leave the old firmware running")
    args = ap.parse_args(argv)

    missing = [f for f in args.files if not Path(f).is_file()]
    if missing:
        ap.error("no such file: %s" % ", ".join(missing))

    print("pushing %d file(s) to %s:%d" % (len(args.files), args.host, PORT))
    try:
        for f in args.files:
            push_file(args.host, f)
    except (OSError, RuntimeError) as e:
        print("PUSH FAILED: %s" % e)
        print("The board is still running the previous firmware — nothing was replaced.")
        return 1

    if args.no_reboot:
        print("Files are on the board; it keeps running the old code until you REBOOT.")
        return 0

    print("rebooting...")
    try:
        command(args.host, "REBOOT", timeout=3.0)
    except OSError:
        pass                    # the board may reset before the reply lands; that's fine
    status = wait_until_up(args.host)
    if status is None:
        print("Board did not answer within %.0fs." % REBOOT_WAIT)
        print("Its supervisor rolls a bad push back by itself; if it stays quiet, recover over "
              "USB with `make rollback`.")
        return 1
    print("board is back: %s" % status)
    return 0


if __name__ == "__main__":
    sys.exit(main())
