# Boot supervisor. Deployed as :main.py; the actual server is :voice_server.py.
#
# This exists because of PUSH (firmware over WiFi). Before it, every firmware change came in
# over USB with a human watching, so a broken file was obvious and `make rollback` was one
# command away. A file pushed over the air has neither: if the new voice_server.py raises on
# import, the board never opens its socket, and the only way back in is the USB cable — which
# is exactly the situation PUSH was meant to avoid.
#
# So: run the server, and if it dies *young*, put the previous copy back and reboot.
#
#   young   crashed before YOUNG_MS, i.e. it never got as far as serving. That's a bad deploy.
#           A crash after hours of uptime is a runtime fault and rolling back the firmware
#           would be the wrong response, so that one just resets and tries the same code again.
#   bounded MAX_TRIES restores, counted in a file that survives the reset. After that it stops
#           and leaves the REPL sitting there, because an endless reboot loop is harder to
#           recover from over USB than a board that simply stopped.
#
# voice_server.py clears the counter itself once it is listening — that's the only point at
# which "this build works" is actually known.
import machine
import os
import sys
import time

APP = "voice_server"
APP_FILE = APP + ".py"
BACKUP = APP_FILE + ".bak"
CRASH_LOG = "crash.txt"
FAIL_FILE = "boot_fail"
YOUNG_MS = 20000
MAX_TRIES = 2


def _fails():
    try:
        with open(FAIL_FILE) as f:
            return int(f.read())
    except Exception:
        return 0


def _record(n):
    try:
        with open(FAIL_FILE, "w") as f:
            f.write(str(n))
    except Exception:
        pass


def _log_crash(e, age_ms):
    try:
        with open(CRASH_LOG, "w") as f:
            f.write("crashed %d ms after boot\n" % age_ms)
            sys.print_exception(e, f)
    except Exception:
        pass


def _exists(path):
    try:
        os.stat(path)
        return True
    except OSError:
        return False


t0 = time.ticks_ms()
try:
    __import__(APP)                 # runs the server; it never returns
except Exception as e:
    age = time.ticks_diff(time.ticks_ms(), t0)
    print("SUPERVISOR: %s died after %d ms" % (APP_FILE, age))
    sys.print_exception(e)
    _log_crash(e, age)
    tries = _fails()
    if age >= YOUNG_MS:
        print("SUPERVISOR: ran long enough to be a runtime fault, not a bad deploy — resetting")
        time.sleep(2)               # don't spin if it dies repeatedly at the same age
        machine.reset()
    elif tries >= MAX_TRIES:
        print("SUPERVISOR: %d restores already failed — stopping at the REPL for USB recovery"
              % tries)
    elif _exists(BACKUP):
        print("SUPERVISOR: restoring %s (attempt %d)" % (BACKUP, tries + 1))
        _record(tries + 1)
        try:
            os.remove(APP_FILE)
        except OSError:
            pass
        os.rename(BACKUP, APP_FILE)
        time.sleep(1)
        machine.reset()
    else:
        print("SUPERVISOR: no %s to fall back to — stopping at the REPL" % BACKUP)
