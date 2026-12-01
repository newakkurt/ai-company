"""Owner-initiated enabling of approval-gated dry-run tasks ("Analizi başlat")."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

import app
from company.store import SupabaseTaskStore, TaskStore


class SqliteOwnerEnableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TaskStore(Path(self.tmp.name) / "owner.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_manual_task_is_not_claimable_until_owner_enables_it(self):
        task = self.store.create_task("Manual analysis")
        self.assertTrue(task["approval_required"])
        self.assertTrue(self.store.owner_enable_analysis_task(task["task_id"]))
        refreshed = self.store.get_task(task["task_id"])
        self.assertFalse(refreshed["approval_required"])
        self.assertEqual(refreshed["execution_mode"], "dry_run")
        self.assertEqual(refreshed["events"][-1]["event_type"], "owner_analysis_enabled")
        self.assertFalse(refreshed["events"][-1]["details"]["external_actions"])

    def test_second_call_is_a_no_op(self):
        task = self.store.create_task("Manual analysis")
        self.assertTrue(self.store.owner_enable_analysis_task(task["task_id"]))
        self.assertFalse(self.store.owner_enable_analysis_task(task["task_id"]))

    def test_unknown_task_is_not_enabled(self):
        self.assertFalse(self.store.owner_enable_analysis_task("missing"))

    def test_task_with_history_or_output_is_not_enabled(self):
        task = self.store.create_task("Already ran")
        self.store.assign_agents(task["task_id"], ["ceo"])
        self.store.record_agent_output(task["task_id"], "ceo", "output")
        self.assertFalse(self.store.owner_enable_analysis_task(task["task_id"]))
        self.assertTrue(self.store.get_task(task["task_id"])["approval_required"])

    def test_non_dry_run_task_is_not_enabled(self):
        task = self.store.create_task("Not dry run")
        with self.store._connect() as db:
            db.execute("UPDATE tasks SET execution_mode='live' WHERE task_id=?", (task["task_id"],))
        self.assertFalse(self.store.owner_enable_analysis_task(task["task_id"]))


class SupabaseOwnerEnableTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_ANON_KEY": "public-test-key",
            "SUPABASE_DB_GATE_KEY": "private-test-key",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = SupabaseTaskStore()

    @patch.object(SupabaseTaskStore, "_request")
    def test_patch_is_limited_to_planned_dry_run_gated_tasks(self, mocked_request):
        mocked_request.side_effect = [[], [], [{"task_id": "t1"}], []]
        self.assertTrue(self.store.owner_enable_analysis_task("t1"))
        update_filter = mocked_request.call_args_list[2].args[2]
        self.assertEqual(update_filter["status"], "eq.planned")
        self.assertEqual(update_filter["execution_mode"], "eq.dry_run")
        self.assertEqual(update_filter["approval_required"], "eq.true")
        event_body = mocked_request.call_args_list[3].kwargs["body"]
        self.assertEqual(event_body["event_type"], "owner_analysis_enabled")

    @patch.object(SupabaseTaskStore, "_request")
    def test_prior_output_blocks_enabling(self, mocked_request):
        mocked_request.side_effect = [[], [{"output_id": "o1"}]]
        self.assertFalse(self.store.owner_enable_analysis_task("t1"))
        self.assertEqual(mocked_request.call_count, 2)


class RunEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TaskStore(Path(self.tmp.name) / "run.db")
        patcher = patch.object(app, "store", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        ready = patch.object(app, "provider_status", return_value={"ready": True})
        ready.start()
        self.addCleanup(ready.stop)
        worker = patch.object(app, "worker_status", return_value={"enabled": True})
        worker.start()
        self.addCleanup(worker.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_enables_manual_task_and_makes_it_claimable(self):
        task = self.store.create_task("Manual analysis")
        self.store.assign_agents(task["task_id"], ["ceo"])
        result = app.start_analysis(task["task_id"])
        self.assertEqual(result["status"], "queued")
        self.assertFalse(self.store.get_task(task["task_id"])["approval_required"])
        self.assertEqual(self.store.claim_next_task(), task["task_id"])

    def test_run_is_idempotent_for_already_enabled_task(self):
        task = self.store.create_task("Scheduled-like", approval_required=False)
        self.assertEqual(app.start_analysis(task["task_id"])["status"], "queued")

    def test_run_rejects_task_that_cannot_be_enabled(self):
        task = self.store.create_task("Ghost")
        with patch.object(self.store, "owner_enable_analysis_task", return_value=False):
            with self.assertRaises(HTTPException) as ctx:
                app.start_analysis(task["task_id"])
        self.assertEqual(ctx.exception.status_code, 409)

    def test_run_unknown_task_is_404(self):
        with self.assertRaises(HTTPException) as ctx:
            app.start_analysis("missing")
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
