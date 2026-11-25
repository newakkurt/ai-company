import io
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from company import ceo_report
from memory_postgrest import MemoryPostgrest

NOW = datetime(2026, 11, 15, 4, 30, tzinfo=timezone.utc)
RECENT = (NOW - timedelta(hours=2)).isoformat()
OLD = (NOW - timedelta(days=5)).isoformat()


class MemStore(MemoryPostgrest):
    def __init__(self):
        self._init_memory()


def seeded() -> MemStore:
    s = MemStore()
    s.tables = {
        "tasks": [
            {"task_id": "t1", "description": "Market scan", "status": "completed", "created_at": OLD, "updated_at": RECENT},
            {"task_id": "t2", "description": "Content draft", "status": "failed", "created_at": RECENT, "updated_at": RECENT},
            {"task_id": "t3", "description": "Backlog", "status": "planned", "created_at": RECENT, "updated_at": RECENT},
        ],
        "agent_outputs": [{"output_id": "o1", "created_at": RECENT}, {"output_id": "o2", "created_at": OLD}],
        "events": [{"event_type": "agent_task_failed", "created_at": RECENT,
                    "details_json": {"error_type": "RateLimit"}}],
        "dead_letter_tasks": [{"task_id": "t9"}],
        "crm_companies": [
            {"company_id": "c1", "stage": "new", "source_type": "agent_research_unverified",
             "source_validation_status": "reachable_match"},
            {"company_id": "c2", "stage": "qualified", "source_type": "human_verified",
             "source_validation_status": "reachable_match"},
        ],
        "crm_offers": [{"status": "draft", "created_at": RECENT}],
        "crm_followups": [{"status": "pending", "due_at": OLD}],
        "crm_mail_log": [{"category": "sales_inquiry", "direction": "inbound", "created_at": RECENT}],
        "payment_ledger": [{"gross_amount": "69", "net_estimate": "62.56", "currency": "USD",
                            "entry_status": "recognized_estimate", "received_at": RECENT}],
        "memberships": [{"status": "active", "supporter_email": "secret.buyer@example.com"}],
        "product_releases": [{"product_id": "p1", "release_status": "review_required", "created_at": RECENT}],
        "product_entitlements": [{"status": "active", "delivery_status": "pending"}],
    }
    return s


class CeoReportAgentsTests(unittest.TestCase):
    def test_agent_section_lists_active_and_silent_roles(self):
        store = MemStore()
        store.tables = {"agent_outputs": [
            {"output_id": "o1", "agent_id": "ceo", "created_at": RECENT},
            {"output_id": "o2", "agent_id": "qa_testing", "created_at": RECENT},
            {"output_id": "o3", "agent_id": "finance_revenue_ops", "created_at": OLD},  # 5 days old: still inside the 7-day window
        ]}
        section = ceo_report._collect_agents(store, NOW)
        self.assertEqual(section["roster"], 14)
        self.assertEqual(section["active"], ["ceo", "finance_revenue_ops", "qa_testing"])
        self.assertIn("security_compliance", section["silent"])

    def test_report_line_is_present_and_survives_failures(self):
        data = ceo_report.collect(seeded(), now=NOW)
        text = ceo_report.format_report(data)
        self.assertIn("🤖 Ajanlar (son 7 gün)", text)
        data["agents"] = {"available": False, "error": "RuntimeError"}
        self.assertNotIn("🤖", ceo_report.format_report(data))


class CeoReportTests(unittest.TestCase):
    def test_sections_reflect_database_rows(self):
        data = ceo_report.collect(seeded(), now=NOW)
        tasks, crm, pay, prod = data["tasks"], data["crm"], data["payments"], data["products"]
        self.assertEqual((tasks["completed_window"], tasks["failed_window"], tasks["outputs_window"]), (1, 1, 1))
        self.assertEqual(tasks["error_types"], {"RateLimit": 1})
        self.assertEqual(tasks["dead_letter_total"], 1)
        self.assertEqual((crm["companies"], crm["human_verified"], crm["awaiting_review"]), (2, 1, 1))
        self.assertEqual((crm["followups_pending"], crm["followups_overdue"]), (1, 1))
        self.assertEqual(str(pay["gross_recorded"]["USD"]), "69")
        self.assertEqual(pay["bank_received"], {})
        self.assertEqual(prod["delivery_pending"], 1)

    def test_text_report_separates_recorded_from_verified_revenue_and_hides_pii(self):
        text = ceo_report.format_report(ceo_report.collect(seeded(), now=NOW))
        self.assertIn("Doğrulanmış gelir (banka girişi): 0.00", text)
        self.assertIn("Kayıtlı satış (webhook, brüt): 69.00 USD", text)
        self.assertIn("RateLimit×1", text)
        self.assertIn("1 şirket kaynağı insan incelemesi bekliyor", text)
        self.assertIn("07:30", text)  # Türkiye time
        self.assertNotIn("secret.buyer", text)
        self.assertLessEqual(len(text), ceo_report.MAX_REPORT_LEN)

    def test_one_broken_section_does_not_hide_the_others(self):
        store = seeded()
        original = store._request

        def flaky(table, *a, **k):
            if table == "crm_companies":
                raise RuntimeError("boom")
            return original(table, *a, **k)

        store._request = flaky
        data = ceo_report.collect(store, now=NOW)
        self.assertFalse(data["crm"]["available"])
        self.assertTrue(data["tasks"]["available"])
        text = ceo_report.format_report(data)
        self.assertIn("crm bölümü okunamadı (RuntimeError)", text)
        self.assertIn("Doğrulanmış gelir", text)

    def test_local_sqlite_store_degrades_gracefully(self):
        class Sqlite:  # no _request, like the local TaskStore
            pass
        text = ceo_report.format_report(ceo_report.collect(Sqlite(), now=NOW))
        self.assertIn("veri alınamadı: LookupError", text)

    def test_readiness_gaps_are_listed_for_the_owner(self):
        payload = {"commerce": {"bmc_webhook_configured": True, "bmc_membership_level_configured": False,
                                "bmc_product_mapping_configured": False, "smtp_configured": False,
                                "mail_mode": "draft", "telegram_owner_notifications_configured": False},
                   "worker": {"enabled": False}, "database": {"connected": True}, "provider": {"ready": True}}
        response = MagicMock()
        response.read.return_value = json.dumps(payload).encode()
        response.__enter__.return_value = response
        with patch("company.ceo_report.urlopen", return_value=response):
            data = ceo_report.collect(seeded(), readyz_url="https://example.test/readyz", now=NOW)
        text = ceo_report.format_report(data)
        self.assertIn("BMC_PRO_MEMBERSHIP_LEVEL_ID tanımsız", text)
        self.assertIn("SMTP/destek mailbox tanımsız", text)
        self.assertNotIn("BMC webhook secret tanımsız", text)


class TelegramCeoCommandTests(unittest.TestCase):
    def bot(self):
        from company.telegram import TelegramIntake
        bot = TelegramIntake(token="t", allowed_chat_ids=["1"], store=seeded())
        bot.send_message = MagicMock()
        return bot

    def test_ceo_command_replies_with_the_report_to_allowed_chat(self):
        bot = self.bot()
        with patch("company.ceo_report.urlopen", side_effect=OSError("offline")):
            for command in ("/ceo", "/rapor"):
                self.assertTrue(bot.handle_update({"message": {"chat": {"id": 1}, "text": command}}))
        self.assertEqual(bot.send_message.call_count, 2)
        text = bot.send_message.call_args.args[1]
        self.assertIn("günlük rapor", text)
        self.assertIn("Doğrulanmış gelir (banka girişi)", text)

    def test_ceo_command_is_ignored_for_unknown_chats(self):
        bot = self.bot()
        self.assertFalse(bot.handle_update({"message": {"chat": {"id": 999}, "text": "/ceo"}}))
        bot.send_message.assert_not_called()

    def test_report_failure_never_leaks_details(self):
        bot = self.bot()
        with patch("company.ceo_report.build_report", side_effect=RuntimeError("token=SECRET")):
            bot.handle_update({"message": {"chat": {"id": 1}, "text": "/ceo"}})
        sent = bot.send_message.call_args.args[1]
        self.assertEqual(sent, "Rapor oluşturulamadı: RuntimeError")


class CeoReportCliTests(unittest.TestCase):
    def run_cli(self, configured, sent):
        out = io.StringIO()
        argv = ["ai-company", "ceo-report", "--send"]
        with patch.object(sys, "argv", argv), patch("sys.stdout", out), \
                patch("company.ceo_report.build_report", return_value="REPORT"), \
                patch("company.notifier.notifier_configured", return_value=configured), \
                patch("company.notifier.notify_owner", return_value=sent) as notify:
            from company.cli import main
            try:
                main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), notify

    def test_sends_report_when_configured(self):
        code, out, notify = self.run_cli(True, True)
        self.assertEqual(code, 0)
        notify.assert_called_once_with("REPORT")
        self.assertIn("delivered", out)

    def test_skips_quietly_when_telegram_is_not_configured(self):
        code, out, notify = self.run_cli(False, True)
        self.assertEqual(code, 0)
        notify.assert_not_called()
        self.assertIn("skipped", out)

    def test_fails_loudly_when_delivery_fails(self):
        code, out, _ = self.run_cli(True, False)
        self.assertEqual(code, 1)
        self.assertIn("FAILED", out)


if __name__ == "__main__":
    unittest.main()
