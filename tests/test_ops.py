import tempfile
import unittest
from pathlib import Path

from company import ops
from company.dead_letter import archive_if_exhausted
from company.store import TaskStore


class OpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TaskStore(Path(self.tmp.name) / "t.db")

    def failed_task(self, task_id, approval_required=False, error="HTTP 429 RESOURCE_EXHAUSTED api_key=sk-secret1234567890"):
        self.store.create_task("Analyse the Acme network, contact it@acme.example", task_id=task_id,
                               approval_required=approval_required)
        with self.store._connect() as db:  # fail_task only transitions running tasks
            db.execute("UPDATE tasks SET status='running' WHERE task_id=?", (task_id,))
        self.store.fail_task(task_id, "GeminiAPIError", error)
        archive_if_exhausted(self.store, task_id, max_retries=0, min_age_minutes=-1)

    def events(self, task_id, kind):
        return [e for e in self.store.get_task(task_id)["events"] if e["event_type"] == kind]

    def test_replay_requeues_failed_task_once_and_audits(self):
        self.failed_task("t1")
        result = ops.replay_task(self.store, "t1")
        self.assertEqual(result["status"], "planned")
        self.assertEqual(self.store.get_task("t1")["status"], "planned")
        self.assertEqual(len(self.events("t1", "agent_task_replayed")), 1)
        self.assertEqual(self.events("t1", "agent_task_replayed")[0]["actor"], "operator")

    def test_second_replay_is_blocked_not_duplicated(self):
        self.failed_task("t1")
        ops.replay_task(self.store, "t1")
        with self.assertRaises(ops.ReplayBlocked):
            ops.replay_task(self.store, "t1")
        self.assertEqual(len(self.events("t1", "agent_task_replayed")), 1)

    def test_approval_gated_task_is_never_replayed(self):
        self.failed_task("t2", approval_required=True)
        with self.assertRaises(ops.ReplayBlocked):
            ops.replay_task(self.store, "t2")
        self.assertEqual(self.store.get_task("t2")["status"], "failed")
        self.assertEqual(self.events("t2", "agent_task_replayed"), [])

    def test_unknown_task_and_non_failed_task(self):
        with self.assertRaises(ops.TaskNotFound):
            ops.replay_task(self.store, "nope")
        self.store.create_task("Planned only", task_id="t3", approval_required=False)
        with self.assertRaises(ops.ReplayBlocked):
            ops.replay_task(self.store, "t3")

    def test_listing_is_redacted_and_flags_replayability(self):
        self.failed_task("t1")
        self.failed_task("t2", approval_required=True)
        items = {i["task_id"]: i for i in ops.list_dead_letters(self.store)}
        self.assertTrue(items["t1"]["replayable"])
        self.assertFalse(items["t2"]["replayable"])
        self.assertIn("approval", items["t2"]["blocked_reason"])
        self.assertTrue(items["t1"]["quota_related"])
        blob = str(items)
        self.assertNotIn("sk-secret1234567890", blob)
        self.assertNotIn("it@acme.example", blob)

    def test_empty_listing_without_dead_letters(self):
        self.assertEqual(ops.list_dead_letters(self.store), [])


class OpsApiTests(unittest.TestCase):
    def test_routes_require_api_key_and_map_errors(self):
        import app
        from fastapi import HTTPException
        for path in ("/api/ops/dead-letters", "/api/ops/dead-letters/{task_id}/replay"):
            route = next(r for r in app.app.routes if getattr(r, "path", "") == path)
            self.assertTrue(route.dependant.dependencies)
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "t.db")
            with patch.object(app, "store", store):
                with self.assertRaises(HTTPException) as ctx:
                    app.ops_replay("missing")
                self.assertEqual(ctx.exception.status_code, 404)
                store.create_task("x", task_id="g1", approval_required=True)
                with store._connect() as db:
                    db.execute("UPDATE tasks SET status='running' WHERE task_id='g1'")
                store.fail_task("g1", "E", "boom")
                with self.assertRaises(HTTPException) as ctx:
                    app.ops_replay("g1")
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(app.ops_dead_letters(), {"items": []})


if __name__ == "__main__":
    unittest.main()
