import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import app


class CloudApiImportTests(unittest.TestCase):
    def test_health_endpoint_reports_fourteen_agents(self):
        result = app.healthz()
        self.assertTrue(result["ok"])
        self.assertEqual(result["agents"], 14)

    def test_provider_is_not_assumed_configured(self):
        # CI must not need an API key or a local Ollama instance.
        with patch.dict("os.environ", {"GEMINI_API_KEY": "", "AI_COMPANY_OLLAMA_URL": ""}):
            self.assertFalse(app.provider_status()["ready"])

    def test_readiness_exposes_safe_provider_and_database_state(self):
        with patch("app.database_status", return_value={
            "backend": "supabase", "connected": True, "error": None
        }), patch("app.provider_status", return_value={
            "gemini": True, "ollama": False, "model": "gemini-2.5-flash", "ready": True
        }), patch("app.worker_status", return_value={
            "enabled": True, "running": True, "mode": "embedded_supabase_poll", "poll_seconds": 15
        }):
            result = app.readiness()
        self.assertTrue(result["ready"])
        self.assertEqual(result["agents"], 14)
        self.assertEqual(result["database"]["backend"], "supabase")
        self.assertTrue(result["provider"]["gemini"])
        self.assertFalse(result["external_actions_enabled"])
        self.assertTrue(result["worker"]["running"])
        self.assertIn("bmc_webhook_configured", result["commerce"])
        self.assertIn("smtp_configured", result["commerce"])

    def test_readiness_is_not_ready_when_worker_enabled_but_stopped(self):
        with patch("app.database_status", return_value={
            "backend": "supabase", "connected": True, "error": None
        }), patch("app.provider_status", return_value={
            "gemini": True, "ollama": False, "model": "gemini-3.8-flash", "ready": True
        }), patch("app.worker_status", return_value={
            "enabled": True, "running": False, "mode": "embedded_supabase_poll", "poll_seconds": 15
        }):
            result = app.readiness()
        self.assertFalse(result["ready"])

    def test_readiness_is_not_ready_without_model(self):
        with patch("app.database_status", return_value={
            "backend": "supabase", "connected": True, "error": None
        }), patch("app.provider_status", return_value={
            "gemini": False, "ollama": False, "model": "gemini-2.5-flash", "ready": False
        }), patch("app.worker_status", return_value={
            "enabled": True, "running": True, "mode": "embedded_supabase_poll", "poll_seconds": 15
        }):
            result = app.readiness()
        self.assertFalse(result["ready"])




class QueueActivityTests(unittest.TestCase):
    NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)

    def _activity(self, row, enabled=True):
        with patch.object(app.store, "latest_task_activity", return_value=row), \
             patch("app.auto_tasks_enabled", return_value=enabled):
            return app.queue_activity(self.NOW)

    def test_reports_age_for_iso_timestamp(self):
        result = self._activity({"updated_at": "2026-11-15T11:30:00+00:00"})
        self.assertEqual(result["age_minutes"], 30)
        self.assertIsNone(result["error"])
        self.assertTrue(result["auto_tasks_enabled"])

    def test_sqlite_naive_utc_and_created_at_fallback(self):
        self.assertEqual(self._activity({"updated_at": "2026-11-15 11:30:00"})["age_minutes"], 30)
        self.assertEqual(
            self._activity({"updated_at": None, "created_at": "2026-11-15T10:00:00Z"})["age_minutes"], 120)

    def test_garbage_timestamp_and_empty_queue_have_no_age(self):
        for row in (None, {"updated_at": "garbage"}):
            result = self._activity(row)
            self.assertIsNone(result["age_minutes"])
            self.assertIsNone(result["last_task_activity_at"])

    def test_reports_auto_tasks_disabled(self):
        self.assertFalse(self._activity(None, enabled=False)["auto_tasks_enabled"])

    def test_store_error_is_reported_by_type_only(self):
        with patch.object(app.store, "latest_task_activity", side_effect=RuntimeError("token=abc")), \
             patch("app.auto_tasks_enabled", return_value=True):
            result = app.queue_activity(self.NOW)
        self.assertEqual(result["error"], "RuntimeError")
        self.assertNotIn("abc", repr(result))

    def test_readiness_includes_queue_but_does_not_change_ready(self):
        queue = {"last_task_activity_at": None, "age_minutes": 99999,
                 "auto_tasks_enabled": True, "error": None}
        with patch("app.database_status", return_value={
            "backend": "supabase", "connected": True, "error": None
        }), patch("app.provider_status", return_value={
            "groq": True, "model": "m", "ready": True
        }), patch("app.worker_status", return_value={
            "enabled": False, "running": False, "mode": "disabled"
        }), patch("app.queue_activity", return_value=queue):
            result = app.readiness()
        self.assertEqual(result["queue"], queue)
        self.assertTrue(result["ready"])


class LatestTaskActivityStoreTests(unittest.TestCase):
    def test_sqlite_returns_newest_updated_at_even_for_old_created_task(self):
        import tempfile, os
        from company.store import TaskStore
        with tempfile.TemporaryDirectory() as d:
            store = TaskStore(os.path.join(d, "t.db"))
            self.assertIsNone(store.latest_task_activity())
            with store._connect() as db:
                for tid, created, updated in (
                    ("old", "2026-01-01 00:00:00", "2026-11-15 11:00:00"),
                    ("new", "2026-11-01 00:00:00", "2026-11-02 00:00:00"),
                ):
                    db.execute(
                        "INSERT INTO tasks(task_id,description,status,owner,execution_mode,"
                        "approval_required,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                        (tid, "d", "planned", "o", "dry_run", 1, created, updated))
            self.assertEqual(store.latest_task_activity()["updated_at"], "2026-11-15 11:00:00")


class CommerceStatusTests(unittest.TestCase):
    def test_commerce_status_reports_presence_without_values(self):
        with patch.dict("os.environ", {
            "BMC_WEBHOOK_SECRET": "secret-value",
            "BMC_EXTRA_PRODUCT_MAP": "{\"shop-id\":\"product\"}",
            "MAIL_SMTP_HOST": "smtp.example",
            "MAIL_USER": "owner@example.com",
            "MAIL_PASSWORD": "mail-secret",
            "MAIL_FROM": "owner@example.com",
            "AI_COMPANY_MAIL_MODE": "draft",
        }, clear=True):
            status = app.commerce_status()
        self.assertTrue(status["bmc_webhook_configured"])
        self.assertTrue(status["bmc_shop_mapping_configured"])
        self.assertTrue(status["smtp_configured"])
        self.assertEqual(status["mail_mode"], "draft")
        self.assertNotIn("secret-value", repr(status))
        self.assertNotIn("mail-secret", repr(status))

if __name__ == "__main__":
    unittest.main()
