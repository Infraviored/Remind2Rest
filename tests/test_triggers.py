import json
import sys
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


if __name__ == "__main__":
    unittest.main()
