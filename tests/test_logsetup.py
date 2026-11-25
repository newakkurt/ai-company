import logging
import unittest
from unittest.mock import patch

from company import logsetup


class LogSetupTests(unittest.TestCase):
    def test_default_level_is_info(self):
        with patch.dict("os.environ", {}, clear=False):
            with patch.dict("os.environ", {"COMPANY_LOG_LEVEL": ""}):
                self.assertEqual(logsetup._level(), logging.INFO)

    def test_level_from_env_and_invalid_falls_back(self):
        with patch.dict("os.environ", {"COMPANY_LOG_LEVEL": "warning"}):
            self.assertEqual(logsetup._level(), logging.WARNING)
        with patch.dict("os.environ", {"COMPANY_LOG_LEVEL": "nonsense"}):
            self.assertEqual(logsetup._level(), logging.INFO)

    def test_configure_is_idempotent_and_keeps_message_shape(self):
        logsetup.configure_logging()
        logsetup.configure_logging()
        root = logging.getLogger("company")
        self.assertEqual(len(root.handlers), 1)
        with self.assertLogs("company.worker", level="INFO") as cm:
            logsetup.get_logger("worker").info("agent_worker: queue idle; no planned task")
        self.assertEqual(cm.records[0].getMessage(), "agent_worker: queue idle; no planned task")


if __name__ == "__main__":
    unittest.main()
