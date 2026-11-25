import os
import unittest
from unittest.mock import patch

from company import notifier


class Recorder:
    def __init__(self):
        self.sent = []

    def __call__(self, token, chat_id, text, reply_markup=None):
        self.sent.append(text)
        return True


ENV = {"TELEGRAM_BOT_TOKEN": "123456:TESTTOKEN", "TELEGRAM_OWNER_CHAT_ID": "42"}


class NotifyModeTests(unittest.TestCase):
    def run_with(self, mode, fn):
        env = dict(ENV)
        if mode is not None:
            env["TELEGRAM_NOTIFY_MODE"] = mode
        rec = Recorder()
        with patch.dict(os.environ, env, clear=False):
            if mode is None:
                os.environ.pop("TELEGRAM_NOTIFY_MODE", None)
            fn(rec)
        return rec.sent

    def test_default_mode_delivers_everything(self):
        sent = self.run_with(None, lambda r: notifier.notify_owner("rapor", sender=r))
        self.assertEqual(sent, ["rapor"])

    def test_sales_only_suppresses_info_digests_and_failures(self):
        def go(r):
            self.assertFalse(notifier.notify_owner("genel bilgi", sender=r))
            self.assertFalse(notifier.notify_task_failed("t1", "RuntimeError", sender=r))
            self.assertFalse(notifier.notify_task_result(
                {"task_id": "t1", "agent_outputs": [{"agent_id": "ceo", "output_text": "ozet"}]}, sender=r))
        self.assertEqual(self.run_with("sales_only", go), [])

    def test_sales_only_still_delivers_sale_with_check_account_text(self):
        def go(r):
            self.assertTrue(notifier.notify_sale("extra_purchase.created", {
                "membership_level_name": "NetCmd PRO", "amount": "30.00", "currency": "USD",
                "supporter_email": "buyer@example.com", "supporter_name": "Buyer"}, sender=r))
        sent = self.run_with("sales_only", go)
        self.assertEqual(len(sent), 1)
        self.assertIn("Satış tamamlandı", sent[0])
        self.assertIn("hesabınızı kontrol edin", sent[0])
        self.assertIn("webhook", sent[0])  # not presented as a bank settlement
        self.assertNotIn("buyer@example.com", sent[0])
        self.assertNotIn("Buyer", sent[0])

    def test_sales_only_keeps_approval_gate_and_payment_alerts_reachable(self):
        def go(r):
            self.assertTrue(notifier.notify_approval_request(
                {"approval_id": "apv-1", "action": "outreach.send", "scope_json": {}, "requested_by": "x",
                 "expires_at": "2026-12-01"}, sender=r))
            self.assertTrue(notifier.notify_cancellation("sub-1", "cancelled", sender=r))
            self.assertTrue(notifier.notify_unexpected_payment(
                "membership.started", "unmapped", {"amount": "1", "currency": "USD"}, sender=r))
        self.assertEqual(len(self.run_with("sales_only", go)), 3)

    def test_unknown_mode_falls_back_to_all(self):
        sent = self.run_with("whatever", lambda r: notifier.notify_owner("x", sender=r))
        self.assertEqual(sent, ["x"])

    def test_forced_category_passes_in_sales_only(self):
        sent = self.run_with("sales_only", lambda r: notifier.notify_owner("rapor", sender=r, category="forced"))
        self.assertEqual(sent, ["rapor"])


class CeoReportSalesOnlyTests(unittest.TestCase):
    def run_cli(self, extra_args):
        import io
        import sys
        out = io.StringIO()
        argv = ["ai-company", "ceo-report", "--send", *extra_args]
        env = {"TELEGRAM_NOTIFY_MODE": "sales_only"}
        with patch.dict(os.environ, env), patch.object(sys, "argv", argv), patch("sys.stdout", out), \
                patch("company.ceo_report.build_report", return_value="REPORT"), \
                patch("company.notifier.notifier_configured", return_value=True), \
                patch("company.notifier.notify_owner", return_value=True) as notify:
            from company.cli import main
            main()
        return out.getvalue(), notify

    def test_report_is_not_sent_in_sales_only_mode(self):
        out, notify = self.run_cli([])
        notify.assert_not_called()
        self.assertIn("sales_only", out)

    def test_force_sends_report_in_sales_only_mode(self):
        _, notify = self.run_cli(["--force"])
        notify.assert_called_once_with("REPORT", category="forced")


if __name__ == "__main__":
    unittest.main()
