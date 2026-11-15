import io
import json
import unittest
from unittest.mock import patch

from scripts.worker_mode_guard import should_run_actions_worker


class WorkerModeGuardTests(unittest.TestCase):
    def response(self, payload, status=200):
        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return json.dumps(payload).encode()
            def __getattribute__(self, name):
                if name == "status":
                    return status
                return object.__getattribute__(self, name)
        return FakeResponse()

    def test_embedded_worker_owns_queue(self):
        with patch("scripts.worker_mode_guard.urlopen", return_value=self.response(
            {"worker": {"enabled": True, "running": True}}
        )):
            self.assertEqual(
                should_run_actions_worker("https://service.example/readyz"),
                (False, "embedded_worker_is_owner"),
            )

    def test_actions_fallback_only_when_embedded_worker_explicitly_disabled(self):
        with patch("scripts.worker_mode_guard.urlopen", return_value=self.response(
            {"worker": {"enabled": False, "running": False}}
        )):
            self.assertEqual(
                should_run_actions_worker("https://service.example/readyz"),
                (True, "embedded_worker_disabled"),
            )

    def test_unknown_or_unavailable_readiness_fails_closed(self):
        with patch("scripts.worker_mode_guard.urlopen", side_effect=TimeoutError):
            self.assertFalse(should_run_actions_worker("https://service.example/readyz")[0])
        with patch("scripts.worker_mode_guard.urlopen", return_value=self.response({})):
            self.assertFalse(should_run_actions_worker("https://service.example/readyz")[0])

    def test_missing_url_fails_closed(self):
        self.assertEqual(should_run_actions_worker(""), (False, "readiness_url_missing"))


if __name__ == "__main__":
    unittest.main()
