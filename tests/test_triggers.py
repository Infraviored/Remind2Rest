import json
import socket
import sys
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, ".")
from src import scheduler, triggers  # noqa: E402

NOW = datetime(2026, 1, 5, 10, 0, 0)


def config(**extra):
    return {"global_interval": 120, "airing": {"enabled": True, "reminders": [15]},
            "triggers": {"enabled": True, "port": 8737, "token": "t", "min_repeat_min": 30,
                         "spacing_min": 10, **extra}}


class RulesTest(unittest.TestCase):
    def setUp(self):
        scheduler.current_config = config()
        scheduler.paused_until = None
        scheduler._last_done.clear()
        scheduler._waiting.clear()
        scheduler._snoozes.clear()
        scheduler._window_seen = None
        self.gate = mock.patch.object(scheduler, "gate").start()
        self.gate.window_open = False
        self.gate.pending = None
        self.gate.request.return_value = "shown"
        mock.patch.object(scheduler, "emit").start()
        self.addCleanup(mock.patch.stopall)

    def test_due_shows_at_once(self):
        self.assertEqual(scheduler.on_trigger("airing", "due", NOW), ("shown", None))
        self.gate.request.assert_called_once_with("airing", scheduler.current_config["airing"], trigger="external")

    def test_due_waits_after_another_reminder(self):
        scheduler._window_seen = NOW - timedelta(minutes=2)
        self.assertEqual(scheduler.on_trigger("airing", "due", NOW), ("waiting", "spacing"))
        self.assertEqual(scheduler.on_trigger("airing", "due", NOW), ("ignored", "already_waiting"))
        scheduler.release_waiting(NOW + timedelta(minutes=7))
        self.gate.request.assert_not_called()
        scheduler.release_waiting(NOW + timedelta(minutes=8))
        self.gate.request.assert_called_once()

    def test_done_drops_a_waiting_due_and_blocks_repeats(self):
        scheduler._window_seen = NOW
        scheduler.on_trigger("airing", "due", NOW)
        self.assertEqual(scheduler.on_trigger("airing", "done", NOW), ("done", None))
        self.gate.cancel.assert_called_once_with("airing")
        self.assertEqual(scheduler._waiting, [])
        self.assertEqual(scheduler.on_trigger("airing", "due", NOW + timedelta(minutes=29)), ("ignored", "recent"))
        self.assertEqual(scheduler.on_trigger("airing", "due", NOW + timedelta(minutes=30)), ("shown", None))

    def test_due_refused_when_disabled_or_paused(self):
        self.assertEqual(scheduler.on_trigger("stretch", "due", NOW), ("ignored", "disabled"))
        scheduler.paused_until = datetime.now() + timedelta(minutes=5)
        self.assertEqual(scheduler.on_trigger("airing", "due", NOW), ("ignored", "paused"))

    def test_regular_time_left_out_within_half_the_gap(self):
        scheduler._last_done["airing"] = NOW
        self.assertTrue(scheduler.covered("airing", 15, NOW + timedelta(minutes=59)))
        self.assertFalse(scheduler.covered("airing", 15, NOW + timedelta(minutes=60)))

    def test_nothing_is_left_out_while_triggers_are_off(self):
        scheduler.current_config = config(enabled=False)
        scheduler._last_done["airing"] = NOW
        self.assertFalse(scheduler.covered("airing", 15, NOW))


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.server = triggers.TriggerServer(lambda m, a: self.calls.append((m, a)) or ("shown", None),
                                             {"airing": {}}, host="127.0.0.1")
        self.server.configure({"enabled": True, "port": 0, "token": "secret"})
        self.addCleanup(self.server.stop)

    def post(self, path):
        request = urllib.request.Request(f"http://127.0.0.1:{self.server.port}{path}", data=b"", method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as e:
            return e.code, None

    def test_accepts_the_secret_only(self):
        self.assertEqual(self.post("/trigger/secret/airing/due"), (200, {"result": "shown", "reason": None}))
        for path in ("/trigger/wrong/airing/due", "/trigger/secret/nope/due", "/trigger/secret/airing/x", "/"):
            self.assertEqual(self.post(path)[0], 404)
        self.assertEqual(self.calls, [("airing", "due")])

    def test_off_stops_listening(self):
        self.assertTrue(self.server.configure({"enabled": False, "port": 0, "token": "secret"}))
        self.assertIsNone(self.server.port)

    def test_stalled_slowloris_client_is_aborted(self):
        with mock.patch.object(triggers._Handler, "timeout", 0.15):
            with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as sock:
                sock.sendall(b"POST /trigger/")
                sock.setblocking(False)
                deadline = time.monotonic() + 1.5
                closed = False
                while time.monotonic() < deadline:
                    try:
                        sock.sendall(b"x")
                        if sock.recv(1) == b"":
                            closed = True
                            break
                    except BlockingIOError:
                        pass
                    except OSError:
                        closed = True
                        break
                    time.sleep(0.05)
                self.assertTrue(closed)
        self.assertEqual(self.post("/trigger/secret/airing/due"), (200, {"result": "shown", "reason": None}))

    def test_excess_concurrent_clients_rejected_and_slots_recovered(self):
        self.server.stop()
        with mock.patch.object(triggers, "MAX_CLIENTS", 1), \
             mock.patch.object(triggers._Handler, "timeout", 0.2):
            self.assertTrue(self.server.configure({"enabled": True, "port": 0, "token": "secret"}))
            with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as holder:
                holder.sendall(b"POST /trigger/")
                time.sleep(0.05)
                with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as extra:
                    extra.sendall(b"POST /trigger/secret/airing/due HTTP/1.0\r\n\r\n")
                    self.assertEqual(extra.recv(1024), b"")
            time.sleep(0.25)
            self.assertEqual(self.post("/trigger/secret/airing/due"), (200, {"result": "shown", "reason": None}))

    def test_bind_failure_reports_no_change_and_no_trigger_url(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        busy_port = blocker.getsockname()[1]

        failing = triggers.TriggerServer(lambda m, a: ("shown", None), {"airing": {}}, host="127.0.0.1")
        self.assertFalse(failing.configure({"enabled": True, "port": busy_port, "token": "secret"}))
        self.assertIsNone(failing.port)

        with mock.patch.object(scheduler, "current_config", config(port=busy_port)), \
             mock.patch.object(scheduler, "trigger_server", failing):
            self.assertEqual(scheduler.trigger_fields(), {})


if __name__ == "__main__":
    unittest.main()
