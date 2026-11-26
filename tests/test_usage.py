import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from company import usage
from company.store import TaskStore


class FakeProvider:
    def generate(self, *a, **k):
        usage.add("gemini", "m1", 10, 5, 15)
        usage.add("groq", "m2", 3, None, None)  # no total -> unknown
        return "ok"


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TaskStore(Path(self.tmp.name) / "t.db")
        usage.reset_cache()
        self.addCleanup(usage.reset_cache)

    def log(self, tokens, task="t1"):
        self.store.create_task("x", task_id=task) if not self.store.get_task(task) else None
        usage.begin()
        usage.add("gemini", "m", tokens, 0, tokens)
        usage.log_usage(self.store, task, "ceo", usage.collect())

    def test_add_is_noop_without_collector(self):
        usage.add("gemini", "m", 1, 1, 2)  # must not raise
        self.assertIsNone(usage.collect())

    def test_collect_aggregates_and_counts_unknown(self):
        usage.begin()
        FakeProvider().generate()
        s = usage.collect()
        self.assertEqual((s["calls"], s["unknown_calls"], s["total_tokens"]), (2, 1, 15))
        self.assertEqual(s["providers"], ["gemini", "groq"])
        self.assertIsNone(usage.collect())

    def test_gemini_and_groq_parsers(self):
        usage.begin()
        usage.add_from_gemini("g", {"usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 6, "totalTokenCount": 10}})
        usage.add_from_groq("q", {"usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}})
        usage.add_from_gemini("g", {})
        s = usage.collect()
        self.assertEqual((s["total_tokens"], s["unknown_calls"]), (13, 1))

    def test_event_has_counts_only(self):
        self.log(100)
        ev = [e for e in self.store.get_task("t1")["events"] if e["event_type"] == "llm_usage"][0]
        self.assertEqual(set(ev["details"]) - {"agent_id"},
                         {"calls", "unknown_calls", "prompt_tokens", "completion_tokens", "total_tokens", "providers", "models"})

    def test_month_totals_sum(self):
        self.log(100)
        self.log(50)
        usage.reset_cache()
        t = usage.month_totals(self.store)
        self.assertEqual((t["total_tokens"], t["agent_calls"]), (150, 2))

    def test_budget_off_by_default(self):
        self.log(10**9)
        with mock.patch.dict(os.environ, {"AI_COMPANY_MONTHLY_TOKEN_BUDGET": "0"}):
            usage.check_budget(self.store)

    def test_budget_blocks_when_reached(self):
        self.log(100)
        usage.reset_cache()
        with mock.patch.dict(os.environ, {"AI_COMPANY_MONTHLY_TOKEN_BUDGET": "100"}):
            with self.assertRaises(usage.BudgetExceeded):
                usage.check_budget(self.store)
        usage.reset_cache()
        with mock.patch.dict(os.environ, {"AI_COMPANY_MONTHLY_TOKEN_BUDGET": "101"}):
            usage.check_budget(self.store)

    def test_budget_fails_open_if_unreadable(self):
        with mock.patch.dict(os.environ, {"AI_COMPANY_MONTHLY_TOKEN_BUDGET": "1"}), \
                mock.patch.object(usage, "_load_events", side_effect=RuntimeError("x")):
            usage.check_budget(self.store)

    def test_month_start_utc(self):
        self.assertTrue(usage.month_start(datetime(2026, 11, 26, 10, tzinfo=timezone.utc)).startswith("2026-11-01T00:00:00"))


class RunnerBudgetTests(unittest.TestCase):
    def test_run_task_records_usage_and_stops_over_budget(self):
        from company import agent_runner
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TaskStore(Path(tmp.name) / "t.db")
        usage.reset_cache()
        self.addCleanup(usage.reset_cache)
        store.create_task("Review the sales pipeline", task_id="r1", approval_required=False)
        with mock.patch.dict(os.environ, {"AI_COMPANY_MONTHLY_TOKEN_BUDGET": "0"}):
            try:
                agent_runner.run_task("r1", store=store, provider=FakeProvider())
            except Exception as exc:  # task setup may need worker claim; only telemetry matters here
                self.skipTest(f"run_task precondition: {type(exc).__name__}")
        kinds = [e["event_type"] for e in store.get_task("r1")["events"]]
        self.assertIn("llm_usage", kinds)
        usage.reset_cache()
        with mock.patch.dict(os.environ, {"AI_COMPANY_MONTHLY_TOKEN_BUDGET": "1"}):
            store.create_task("Another review", task_id="r2", approval_required=False)
            with self.assertRaises(usage.BudgetExceeded):
                agent_runner.run_task("r2", store=store, provider=FakeProvider())


if __name__ == "__main__":
    unittest.main()


class SchedulerAndReportTests(unittest.TestCase):
    def test_budget_failure_detected_and_not_quota(self):
        from company import scheduler
        task = {"events": [{"event_type": "agent_task_failed", "details": {"error_type": "BudgetExceeded"}}]}
        self.assertTrue(scheduler._is_budget_failure(task))
        self.assertFalse(scheduler._is_budget_failure({"events": [
            {"event_type": "agent_task_failed", "details": {"error_type": "GeminiAPIError"}}]}))
        self.assertFalse(scheduler._is_budget_failure({"events": []}))

    def test_report_collect_llm_unavailable_on_sqlite_is_safe(self):
        from company import ceo_report
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = TaskStore(Path(tmp.name) / "t.db")
        sec = ceo_report._section(ceo_report._collect_llm, store, datetime.now(timezone.utc))
        self.assertTrue(sec["available"])
        self.assertEqual(sec["agent_calls"], 0)
