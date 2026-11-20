"""SQLite dev store must follow the same contracts as the hosted Supabase store."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

import app
from company.store import TaskStore


class SqliteParityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "parity.db"
        self.store = TaskStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_claim_skips_approval_gated_tasks_like_supabase(self):
        gated = self.store.create_task("gated")
        free = self.store.create_task("free", approval_required=False)
        self.assertEqual(self.store.claim_next_task(), free["task_id"])
        self.assertIsNone(self.store.claim_next_task())
        self.assertEqual(self.store.get_task(gated["task_id"])["status"], "planned")

    def test_list_tasks_returns_real_booleans_and_clamps_limit(self):
        self.store.create_task("a")
        self.store.create_task("b", approval_required=False)
        rows = self.store.list_tasks(limit=1000)
        self.assertEqual({r["approval_required"] for r in rows}, {True, False})
        self.assertTrue(all(isinstance(r["approval_required"], bool) for r in rows))
        self.assertEqual(len(self.store.list_tasks(limit=0)), 1)

    def test_connection_is_closed_after_with_block(self):
        with self.store._connect() as db:
            db.execute("SELECT 1")
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")

    def test_with_block_still_rolls_back_on_error(self):
        task = self.store.create_task("rollback")
        with self.assertRaises(RuntimeError):
            with self.store._connect() as db:
                db.execute("UPDATE tasks SET description='changed' WHERE task_id=?", (task["task_id"],))
                raise RuntimeError("boom")
        self.assertEqual(self.store.get_task(task["task_id"])["description"], "rollback")

    def test_old_schema_gets_period_column_inside_init(self):
        legacy = Path(self.tmp.name) / "legacy.db"
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE memberships (subscription_id TEXT PRIMARY KEY)")
        TaskStore(legacy)
        with sqlite3.connect(legacy) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(memberships)")}
        self.assertIn("current_period_start", columns)

    def test_wal_and_busy_timeout_are_configured(self):
        with self.store._connect() as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertGreaterEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 15000)


class SupabaseOnlyEndpointTests(unittest.TestCase):
    def test_guard_returns_503_on_sqlite_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            from unittest.mock import patch
            with patch.object(app, "store", TaskStore(Path(tmp) / "g.db")):
                with self.assertRaises(HTTPException) as ctx:
                    app.require_supabase_backend()
        self.assertEqual(ctx.exception.status_code, 503)

    def test_guard_passes_for_hosted_store(self):
        from unittest.mock import MagicMock, patch
        with patch.object(app, "store", MagicMock()):
            self.assertIsNone(app.require_supabase_backend())

    def test_guard_is_attached_to_every_ledger_and_crm_read_route(self):
        expected = {("/api/payments/summary", "GET"), ("/api/payments/payouts", "POST"),
                    ("/api/payments/bank-settlements", "POST"), ("/api/crm/offers", "GET"),
                    ("/api/crm/followups", "GET"), ("/api/crm/followups", "POST"),
                    ("/api/crm/mail", "GET")}
        found = set()
        for route in app.app.routes:
            deps = {d.dependency for d in getattr(route, "dependencies", [])}
            if app.require_supabase_backend in deps:
                for method in route.methods:
                    found.add((route.path, method))
        self.assertTrue(expected <= found, expected - found)


if __name__ == "__main__":
    unittest.main()
