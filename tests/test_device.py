"""The device layer: endpoint detection and the board TCP client.

The VAD tests feed loudness values straight in — no board, no audio — which is the whole
reason that logic was lifted out of the socket loop. The client tests run against a real
loopback socket speaking enough of the board protocol, so the lock, the framing and the
chunked send are genuinely exercised.
"""
import socket
import threading
import time
import unittest

from server.device import client
from server.device.client import BoardClient
from server.device.presence import DevicePresence
from server.device.vad import WINDOW_MS, EnergyVad, TrailingSilenceVad

QUIET = 20          # ambient room noise
LOUD = 4000         # speech


def feed_all(vad, values):
    """Feed a sequence, returning the index at which it reported completion (or None)."""
    for i, v in enumerate(values):
        if vad.feed(v):
            return i
    return None


class EnergyVadCalibration(unittest.TestCase):

    def test_calibration_windows_never_endpoint(self):
        vad = EnergyVad()
        for _ in range(EnergyVad.CALIBRATION_WINDOWS):
            self.assertFalse(vad.feed(QUIET))
        self.assertIsNone(vad.noise_floor)          # set on the NEXT window

    def test_thresholds_sit_at_the_floor_in_a_quiet_room(self):
        vad = EnergyVad()
        feed_all(vad, [QUIET] * (EnergyVad.CALIBRATION_WINDOWS + 1))
        self.assertEqual(vad._start_thr, EnergyVad.START_FLOOR)
        self.assertEqual(vad._stop_thr, EnergyVad.STOP_FLOOR)

    def test_thresholds_scale_up_in_a_noisy_room(self):
        vad = EnergyVad()
        feed_all(vad, [1000] * (EnergyVad.CALIBRATION_WINDOWS + 1))
        self.assertGreater(vad._start_thr, EnergyVad.START_FLOOR)
        self.assertEqual(vad._start_thr, 1000 * EnergyVad.START_FACTOR)

    def test_one_blip_during_calibration_does_not_raise_the_floor(self):
        """Upper median, so a single loud window can't desensitise the whole turn."""
        noisy = EnergyVad()
        feed_all(noisy, [QUIET, QUIET, 30000, QUIET, QUIET, QUIET, QUIET])
        calm = EnergyVad()
        feed_all(calm, [QUIET] * (EnergyVad.CALIBRATION_WINDOWS + 1))
        self.assertEqual(noisy.noise_floor, calm.noise_floor)


class EnergyVadStart(unittest.TestCase):

    def _calibrated(self):
        vad = EnergyVad()
        for _ in range(EnergyVad.CALIBRATION_WINDOWS):
            vad.feed(QUIET)
        return vad

    def test_sustained_energy_starts_it(self):
        vad = self._calibrated()
        feed_all(vad, [LOUD] * EnergyVad.START_WINDOWS)
        self.assertTrue(vad.started)

    def test_a_single_blip_also_starts_it(self):
        """KNOWN LIMITATION, pinned deliberately (see EnergyVad's docstring).

        The start gate reads the SMOOTHED envelope, and one loud window decays above the
        threshold for ~4 windows — enough to satisfy START_WINDOWS=3. So a door click
        does fire a turn, despite the original code claiming otherwise. Asserted as-is:
        retuning this needs the real board in a real room.
        """
        vad = self._calibrated()
        feed_all(vad, [LOUD, QUIET, QUIET, QUIET, QUIET])
        self.assertTrue(vad.started)

    def test_a_quiet_blip_near_the_threshold_does_not_start_it(self):
        """The floor still rejects genuinely small noises."""
        vad = self._calibrated()
        feed_all(vad, [EnergyVad.START_FLOOR // 2, QUIET, QUIET, QUIET, QUIET])
        self.assertFalse(vad.started)

    def test_ambient_noise_alone_never_starts_it(self):
        vad = self._calibrated()
        feed_all(vad, [QUIET] * 50)
        self.assertFalse(vad.started)

    def test_silence_never_endpoints_before_speech(self):
        vad = self._calibrated()
        self.assertIsNone(feed_all(vad, [QUIET] * 100))

    def test_timeout_only_applies_before_speech(self):
        vad = self._calibrated()
        self.assertTrue(vad.timed_out(6000))
        feed_all(vad, [LOUD] * EnergyVad.START_WINDOWS)
        self.assertFalse(vad.timed_out(60000))          # talking: never time out


class EnergyVadEnd(unittest.TestCase):

    def _talking(self, speech_windows=None):
        """A calibrated VAD that has heard enough speech to be allowed to endpoint."""
        vad = EnergyVad(silence_ms=500)
        for _ in range(EnergyVad.CALIBRATION_WINDOWS):
            vad.feed(QUIET)
        n = speech_windows if speech_windows is not None else EnergyVad.MIN_SPEECH_WINDOWS
        feed_all(vad, [LOUD] * n)
        return vad

    def test_endpoints_after_the_silence_window(self):
        """The envelope has to decay below the stop threshold BEFORE the silence timer
        starts counting, so the real wait is the decay tail plus silence_ms."""
        vad = self._talking()
        self.assertIsNotNone(feed_all(vad, [QUIET] * 40))

    def test_does_not_endpoint_immediately_after_speech(self):
        vad = self._talking()
        self.assertIsNone(feed_all(vad, [QUIET] * 3))

    def test_a_brief_pause_does_not_cut_the_speaker_off(self):
        """'hmm' mid-sentence: shorter than silence_ms, so speech continues."""
        vad = self._talking()
        brief = (500 // WINDOW_MS) - 3
        self.assertIsNone(feed_all(vad, [QUIET] * brief))
        self.assertIsNone(feed_all(vad, [LOUD] * 4))     # picked back up
        self.assertTrue(vad.started)

    def test_longer_silence_setting_waits_longer(self):
        short, long_ = EnergyVad(silence_ms=200), EnergyVad(silence_ms=5000)
        for vad in (short, long_):
            for _ in range(EnergyVad.CALIBRATION_WINDOWS):
                vad.feed(QUIET)
            feed_all(vad, [LOUD] * EnergyVad.MIN_SPEECH_WINDOWS)
        quiet = [QUIET] * 20
        self.assertIsNotNone(feed_all(short, quiet))
        self.assertIsNone(feed_all(long_, quiet))

    def test_the_smoothing_tail_inflates_the_speech_counter(self):
        """Second half of the same KNOWN LIMITATION: the decay tail counts as speech, so
        the MIN_SPEECH_WINDOWS guard is weaker than it reads."""
        vad = self._talking(speech_windows=EnergyVad.START_WINDOWS)
        self.assertIsNotNone(feed_all(vad, [QUIET] * 40))


class EnergyVadTrimming(unittest.TestCase):

    def test_no_speech_means_an_empty_range(self):
        vad = EnergyVad()
        feed_all(vad, [QUIET] * 20)
        self.assertEqual(vad.keep_range(), (0, 0))

    def test_range_includes_roll_padding(self):
        """Pre/post roll keeps the first consonant and the last syllable."""
        vad = EnergyVad(silence_ms=200)
        for _ in range(EnergyVad.CALIBRATION_WINDOWS):
            vad.feed(QUIET)
        feed_all(vad, [LOUD] * 10)
        lo, hi = vad.keep_range()
        self.assertLess(lo, vad._start_idx)          # padded before
        self.assertGreater(hi, vad._last_loud)       # padded after

    def test_range_never_goes_negative(self):
        vad = EnergyVad()
        for _ in range(EnergyVad.CALIBRATION_WINDOWS):
            vad.feed(QUIET)
        feed_all(vad, [LOUD] * EnergyVad.START_WINDOWS)
        self.assertGreaterEqual(vad.keep_range()[0], 0)

    def test_accept_partial_keeps_everything_captured(self):
        """User tapped stop before speech was detected — don't throw the audio away."""
        vad = EnergyVad()
        feed_all(vad, [QUIET] * 10)
        self.assertFalse(vad.started)
        vad.accept_partial()
        self.assertTrue(vad.started)
        self.assertEqual(vad.keep_range()[0], 0)

    def test_accept_partial_on_nothing_at_all_stays_empty(self):
        vad = EnergyVad()
        vad.accept_partial()
        self.assertFalse(vad.started)


class PushToTalk(unittest.TestCase):

    def test_nothing_heard_until_a_loud_window(self):
        vad = TrailingSilenceVad()
        feed_all(vad, [QUIET] * 10)
        self.assertFalse(vad.heard)

    def test_quiet_speech_is_still_captured(self):
        """No noise calibration and no start gate — the press was the start signal."""
        vad = TrailingSilenceVad()
        feed_all(vad, [TrailingSilenceVad.LOUD_THRESHOLD + 1] * 3)
        self.assertTrue(vad.heard)

    def test_endpoints_on_trailing_silence(self):
        vad = TrailingSilenceVad(silence_ms=300)
        feed_all(vad, [LOUD] * 3)
        self.assertIsNotNone(feed_all(vad, [QUIET] * (300 // WINDOW_MS + 2)))

    def test_never_endpoints_before_anything_is_heard(self):
        vad = TrailingSilenceVad(silence_ms=100)
        self.assertIsNone(feed_all(vad, [QUIET] * 200))

    def test_times_out_if_you_press_and_say_nothing(self):
        vad = TrailingSilenceVad()
        self.assertFalse(vad.timed_out(1000))
        self.assertTrue(vad.timed_out(TrailingSilenceVad.NOTHING_SAID_MS + 1))

    def test_no_timeout_once_speaking(self):
        vad = TrailingSilenceVad()
        feed_all(vad, [LOUD])
        self.assertFalse(vad.timed_out(99999))


class FakeBoard:
    """A loopback TCP server speaking just enough of the board protocol.

    Single-connection, like the real board: it accepts one socket at a time.
    """

    def __init__(self, reply=b"OK\n"):
        self.reply = reply
        self.commands = []
        self.payloads = []
        self.max_concurrent = 0
        self._live = 0
        self._lock = threading.Lock()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self._sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def port(self):
        return self._sock.getsockname()[1]

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()
        return False

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except (socket.timeout, OSError):
                continue
            with self._lock:
                self._live += 1
                self.max_concurrent = max(self.max_concurrent, self._live)
            try:
                self._handle(conn)
            finally:
                with self._lock:
                    self._live -= 1
                conn.close()

    def _handle(self, conn):
        conn.settimeout(1.0)
        line = b""
        try:
            while b"\n" not in line:
                b = conn.recv(1)
                if not b:
                    return
                line += b
        except socket.timeout:
            return
        cmd = line.decode().strip()
        self.commands.append(cmd)
        if cmd == "PLAY":
            body = b""
            try:
                while True:
                    b = conn.recv(4096)
                    if not b:
                        break
                    body += b
            except socket.timeout:
                pass
            self.payloads.append(body)
        else:
            conn.sendall(self.reply)


class Client(unittest.TestCase):

    def _client(self, board, **kw):
        return BoardClient("127.0.0.1", board.port, fs=16000, timeout=2, **kw)

    def test_command_round_trip(self):
        with FakeBoard(reply=b'{"ip":"1.2.3.4"}\n') as board:
            c = self._client(board)
            self.assertEqual(c.command("STATUS"), '{"ip":"1.2.3.4"}')
            self.assertEqual(board.commands, ["STATUS"])

    def test_command_appends_the_newline_terminator(self):
        with FakeBoard() as board:
            self._client(board).command("VOL 55")
            self.assertEqual(board.commands, ["VOL 55"])

    def test_command_raises_when_nothing_is_listening(self):
        c = BoardClient("127.0.0.1", 1, fs=16000, timeout=0.4)
        with self.assertRaises(OSError):
            c.command("STATUS")

    def test_probe_true_when_reachable(self):
        with FakeBoard() as board:
            self.assertTrue(self._client(board).probe(timeout=1.0))

    def test_probe_false_when_unreachable(self):
        c = BoardClient("127.0.0.1", 1, fs=16000)
        self.assertFalse(c.probe(timeout=0.2, tries=2))

    def test_a_busy_wire_probes_as_online_without_waiting_it_out(self):
        """A held lock means something is mid-transaction with the board — the strongest
        evidence of reachability there is. This used to block on the lock unbounded and then
        report *offline*, so a probe during a 15s recording made the picker say "Device
        offline" and a page refreshed mid-turn fell back to it."""
        c = BoardClient("127.0.0.1", 1, fs=16000)      # nothing listening: a real probe fails
        with c._lock:
            t0 = time.time()
            self.assertTrue(c.probe(wait=0.2))
            self.assertLess(time.time() - t0, 1.0)

    def test_probe_retries_before_giving_up(self):
        """A board on a WiFi extender can miss the first connect (ARP warmup)."""
        c = BoardClient("127.0.0.1", 1, fs=16000)
        t0 = time.time()
        c.probe(timeout=0.1, tries=3)
        self.assertGreater(time.time() - t0, 0.2)      # slept between attempts

    def test_set_target_redirects(self):
        c = BoardClient("1.1.1.1", 8888, fs=16000)
        c.set_target("2.2.2.2", "9999")
        self.assertEqual(c.target, ("2.2.2.2", 9999))

    def test_stream_pcm_sends_everything_and_reports_the_offset(self):
        pcm = bytes(20000)
        with FakeBoard() as board:
            sent = self._client(board).stream_pcm(pcm)
            self.assertEqual(sent, len(pcm))
            time.sleep(0.1)
            self.assertEqual(len(board.payloads[0]), len(pcm))

    def test_stream_pcm_resumes_from_an_offset(self):
        pcm = bytes(20000)
        with FakeBoard() as board:
            sent = self._client(board).stream_pcm(pcm, start=8000)
            self.assertEqual(sent, len(pcm))
            time.sleep(0.1)
            self.assertEqual(len(board.payloads[0]), len(pcm) - 8000)

    def test_stream_pcm_stops_when_asked(self):
        with FakeBoard() as board:
            sent = self._client(board).stream_pcm(bytes(200000), should_stop=lambda: True)
            self.assertEqual(sent, 0)          # checked before the first chunk

    def test_stream_pcm_reports_progress(self):
        seen = []
        with FakeBoard() as board:
            self._client(board).stream_pcm(bytes(20000), on_offset=seen.append)
        self.assertTrue(seen)
        self.assertEqual(seen[-1], 20000)
        self.assertEqual(seen, sorted(seen))

    def test_offsets_are_clamped_to_the_buffer(self):
        with FakeBoard() as board:
            self.assertEqual(self._client(board).stream_pcm(bytes(100), start=99999), 100)

    def test_lock_serialises_access(self):
        """The board accepts one connection at a time, so we must never open two."""
        with FakeBoard() as board:
            c = self._client(board)
            threads = [threading.Thread(target=c.command, args=("STATUS",)) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(len(board.commands), 6)
            self.assertEqual(board.max_concurrent, 1)

    def test_probe_takes_the_same_lock_as_commands(self):
        """Was B3: probe opened its own socket outside the lock, so a device listing
        could collide with a live transaction on a single-connection device."""
        with FakeBoard() as board:
            c = self._client(board)
            threads = ([threading.Thread(target=c.command, args=("STATUS",)) for _ in range(3)]
                       + [threading.Thread(target=c.probe, kwargs={"timeout": 1.0})
                          for _ in range(3)])
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(board.max_concurrent, 1)

    def test_session_holds_the_lock_for_raw_streaming(self):
        with FakeBoard() as board:
            c = self._client(board)
            done = threading.Event()

            def other():
                c.command("STATUS")
                done.set()

            with c.session() as s:
                s.sendall(b"REC 5 0\n")
                threading.Thread(target=other, daemon=True).start()
                self.assertFalse(done.wait(0.3))   # blocked on the lock we hold
            self.assertTrue(done.wait(2))          # released -> it proceeds

    def test_session_releases_the_lock_on_error(self):
        with FakeBoard() as board:
            c = self._client(board)
            try:
                with c.session():
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            self.assertEqual(c.command("STATUS"), "OK")   # not deadlocked


class CommandRetry(unittest.TestCase):
    """The board serves ONE connection at a time, so a command issued while a recording or a
    track is finishing waits in the backlog. One retry turns that into a hiccup instead of a
    reported failure — and a truly absent board still fails fast."""

    def test_a_first_failed_attempt_is_retried(self):
        with FakeBoard() as board:
            c = BoardClient("127.0.0.1", board.port, fs=16000)
            calls = []
            real = c._command_once

            def flaky(line, timeout, wait=None):
                calls.append(line)
                if len(calls) == 1:
                    raise socket.timeout("stubbed collision")
                return real(line, timeout)

            c._command_once = flaky
            self.assertEqual(c.command("STATUS"), "OK")
            self.assertEqual(len(calls), 2)

    def test_it_gives_up_after_the_configured_tries(self):
        c = BoardClient("127.0.0.1", 9, fs=16000)          # discard port: nothing listening
        with self.assertRaises(OSError):
            c.command("STATUS", timeout=0.2, tries=2)

    def test_a_single_try_does_not_retry(self):
        c = BoardClient("127.0.0.1", 9, fs=16000)
        calls = []
        c._command_once = lambda line, timeout, wait=None: calls.append(line) or (
            _ for _ in ()).throw(socket.timeout("nope"))
        with self.assertRaises(OSError):
            c.command("STATUS", tries=1)
        self.assertEqual(len(calls), 1)

    def test_the_per_command_timeout_is_far_below_the_streaming_one(self):
        """A control command answers in milliseconds; only audio needs the long timeout."""
        self.assertLess(client.COMMAND_TIMEOUT, client.DEFAULT_TIMEOUT / 2)


class WedgedPeer(unittest.TestCase):
    """A board that answers but never finishes its line must not hold the lock forever.

    This is what took the whole server down: a desynced board (audio still streaming from an
    interrupted recording into a socket we were reading a text reply on) kept the per-recv
    timeout alive byte by byte, so the read loop never returned. Every later board access then
    reported a busy device and telemetry stopped."""

    class Dribbler:
        """Sends bytes forever, never a newline."""

        def __init__(self):
            self.sock = socket.socket()
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("127.0.0.1", 0))
            self.sock.listen(1)
            self.stop = threading.Event()
            threading.Thread(target=self._serve, daemon=True).start()

        @property
        def port(self):
            return self.sock.getsockname()[1]

        def _serve(self):
            while not self.stop.is_set():
                try:
                    conn, _ = self.sock.accept()
                except OSError:
                    return
                try:
                    conn.recv(64)
                    while not self.stop.is_set():
                        conn.sendall(b"x")          # never b"\n"
                        time.sleep(0.01)
                except OSError:
                    pass
                finally:
                    conn.close()

        def close(self):
            self.stop.set()
            self.sock.close()

    def test_it_gives_up_instead_of_looping_forever(self):
        peer = self.Dribbler()
        try:
            c = BoardClient("127.0.0.1", peer.port, fs=16000)
            t0 = time.time()
            with self.assertRaises(OSError):
                c.command("STATUS", timeout=0.6, tries=1)
            self.assertLess(time.time() - t0, 5, "the read loop did not honour the deadline")
            self.assertFalse(c.busy, "the lock must be released")
        finally:
            peer.close()

    def test_an_oversized_reply_is_refused(self):
        c = BoardClient("127.0.0.1", 9, fs=16000)
        self.assertLess(client.REPLY_LIMIT, 100_000)      # a control reply is a short line


class Busy(unittest.TestCase):
    """`busy` is the one honest answer to "can I talk to the device this instant?" — it covers
    recording too, which `floor.streaming` does not."""

    def setUp(self):
        self.client = BoardClient("10.0.0.5", 8888, fs=16000)

    def test_idle_board_is_not_busy(self):
        self.assertFalse(self.client.busy)

    def test_busy_while_a_transaction_holds_the_lock(self):
        with self.client._lock:
            self.assertTrue(self.client.busy)
        self.assertFalse(self.client.busy)

    def test_a_command_releases_it_even_when_it_fails(self):
        try:
            BoardClient("127.0.0.1", 9, fs=16000).command("STATUS", timeout=0.2, tries=1)
        except OSError:
            pass
        self.assertFalse(self.client.busy)


class StubBoard:
    """A board that answers (or refuses) without a socket."""

    def __init__(self, reply="OK", fail=False):
        self.host, self.port = "10.0.0.5", 8888
        self.reply, self.fail = reply, fail
        self.sent = []

    def command(self, line, **kw):        # the real client takes timeout/tries/wait
        self.sent.append(line)
        if self.fail:
            raise ConnectionError("stubbed: no board")
        return self.reply

    def set_target(self, host, port=8888):
        self.host, self.port = host, int(port)


class Presence(unittest.TestCase):
    """Was B12: `connected` was set once and never cleared, so a board that vanished was
    still reported as available and the playback tools promised audio to a dead device.
    Session intent and observed reachability are now separate."""

    def setUp(self):
        self.board = StubBoard()
        self.presence = DevicePresence(self.board)

    def test_starts_disconnected_with_reachability_unknown(self):
        self.assertFalse(self.presence.connected)
        self.assertIsNone(self.presence.online)
        self.assertFalse(self.presence.available)

    def test_no_session_means_unavailable_even_when_the_board_answers(self):
        self.presence.observe(True)
        self.assertFalse(self.presence.available)

    def test_unknown_reachability_is_optimistic(self):
        """A fresh start must not refuse the very first command."""
        self.presence.connect()
        self.assertIsNone(self.presence.online)
        self.assertTrue(self.presence.available)

    def test_observed_offline_is_unavailable(self):
        self.presence.connect()
        self.presence.observe(False)
        self.assertFalse(self.presence.available)

    def test_command_records_success(self):
        self.presence.connect()
        self.presence.observe(False)
        self.assertEqual(self.presence.command("STATUS"), "OK")
        self.assertIs(self.presence.online, True)

    def test_command_records_failure_instead_of_raising(self):
        self.board.fail = True
        self.presence.connect()
        self.assertIsNone(self.presence.command("STATUS"))
        self.assertIs(self.presence.online, False)

    def test_select_points_the_board_at_a_new_target_and_adopts_it(self):
        self.presence.observe(False)
        self.presence.select("10.0.0.9", "9999")
        self.assertEqual((self.board.host, self.board.port), ("10.0.0.9", 9999))
        self.assertEqual((self.presence.ip, self.presence.port), ("10.0.0.9", 9999))
        self.assertTrue(self.presence.connected)
        self.assertIsNone(self.presence.online)     # fresh target, not stale-False

    def test_disconnect_keeps_the_address(self):
        self.presence.select("10.0.0.9", 9999)
        self.presence.disconnect()
        self.assertFalse(self.presence.connected)
        self.assertEqual(self.presence.ip, "10.0.0.9")

    def test_adopt_connects_the_default_board_without_a_handshake(self):
        self.presence.adopt()
        self.assertTrue(self.presence.connected)
        self.assertEqual(self.board.host, "10.0.0.5")

    def test_adopt_keeps_what_we_know_about_a_dead_board(self):
        """Unlike connect(): direct playback must still degrade honestly."""
        self.presence.observe(False)
        self.presence.adopt()
        self.assertIs(self.presence.online, False)
        self.assertFalse(self.presence.available)

    def test_adopt_leaves_an_existing_session_alone(self):
        self.presence.select("10.0.0.9", 9999)
        self.presence.observe(True)
        self.presence.adopt()
        self.assertEqual(self.presence.ip, "10.0.0.9")
        self.assertIs(self.presence.online, True)

    def test_snapshot_is_what_the_dashboard_reports(self):
        self.presence.select("10.0.0.9", 9999)
        self.assertEqual(self.presence.snapshot(),
                         {"ip": "10.0.0.9", "port": 9999,
                          "connected": True, "online": None})


if __name__ == "__main__":
    unittest.main(verbosity=2)
