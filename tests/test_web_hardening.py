"""Security headers, /readyz error exposure, tolerant mail env parsing, payments.html escaping."""
import asyncio
import os
import re
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.responses import Response

import app
from company.mailbox import MailConfig


class SecurityHeaderTests(unittest.TestCase):
    def _run(self, response):
        async def call_next(_request):
            return response
        return asyncio.run(app.add_security_headers(MagicMock(), call_next))

    def test_headers_are_added(self):
        result = self._run(Response("ok"))
        csp = result.headers["content-security-policy"]
        for directive in ("frame-ancestors 'none'", "base-uri 'none'", "object-src 'none'",
                          "connect-src 'self'", "form-action 'self'"):
            self.assertIn(directive, csp)
        self.assertEqual(result.headers["x-frame-options"], "DENY")
        self.assertEqual(result.headers["x-content-type-options"], "nosniff")
        self.assertEqual(result.headers["referrer-policy"], "no-referrer")

    def test_existing_headers_are_not_overridden(self):
        response = Response("zip", headers={"Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN"})
        result = self._run(response)
        self.assertEqual(result.headers["x-frame-options"], "SAMEORIGIN")
        self.assertEqual(result.headers["cache-control"], "no-store")

    def test_csp_does_not_allow_remote_scripts(self):
        csp = app._SECURITY_HEADERS["Content-Security-Policy"]
        script_src = re.search(r"script-src ([^;]+)", csp).group(1)
        self.assertNotIn("http", script_src)
        self.assertNotIn("*", script_src)


class ReadyzExposureTests(unittest.TestCase):
    def test_database_error_exposes_only_the_exception_class(self):
        secret = "sb-super-secret-key-123"
        with patch.dict(os.environ, {"SUPABASE_ANON_KEY": secret}), \
                patch.object(app.store, "list_tasks",
                             side_effect=RuntimeError(f"HTTP 401 for https://x.supabase.co key={secret}")):
            result = app.database_status()
        self.assertFalse(result["connected"])
        self.assertEqual(result["error"], "RuntimeError")
        self.assertNotIn(secret, str(result))

    def test_healthy_database_keeps_error_null_for_the_health_monitor(self):
        with patch.object(app.store, "list_tasks", return_value=[]):
            self.assertIsNone(app.database_status()["error"])


class MailEnvTests(unittest.TestCase):
    def test_invalid_integers_fall_back_to_defaults(self):
        env = {"MAIL_IMAP_PORT": "abc", "MAIL_SMTP_PORT": "", "MAIL_MAX_REPLIES_PER_DAY": "x1",
               "MAIL_MAX_REPLIES_PER_SENDER_PER_DAY": " "}
        with patch.dict(os.environ, env):
            config = MailConfig.from_env()
        self.assertEqual((config.imap_port, config.smtp_port), (993, 465))
        self.assertEqual((config.max_per_day, config.max_per_sender_per_day), (20, 2))

    def test_valid_integers_are_still_honoured(self):
        with patch.dict(os.environ, {"MAIL_IMAP_PORT": "143", "MAIL_MAX_REPLIES_PER_DAY": "5"}):
            config = MailConfig.from_env()
        self.assertEqual((config.imap_port, config.max_per_day), (143, 5))


class PaymentsPageTests(unittest.TestCase):
    def test_monthly_rows_escape_webhook_derived_fields(self):
        html = (Path(app.WEB_DIR) / "payments.html").read_text(encoding="utf-8")
        self.assertIn("function esc(", html)
        for field in ("x.month", "x.currency", "x.gross", "x.net_estimate", "x.events"):
            self.assertIn(f"esc({field})", html)
            self.assertNotRegex(html, r'\+\s*' + re.escape(field) + r'\s*\+')


if __name__ == "__main__":
    unittest.main()
