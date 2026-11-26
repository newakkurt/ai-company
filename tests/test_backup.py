import json
import tempfile
import unittest
from pathlib import Path

from company import backup
from company.store import TaskStore


class FakeHosted:
    """Supabase-style store with paging, one broken table and a secret-looking column."""

    def __init__(self, big=0):
        self.tables = {
            "tasks": [{"task_id": f"t{i:04d}", "description": "d", "status": "planned"} for i in range(big or 2)],
            "memberships": [{"subscription_id": "s1", "supporter_email": "b@example.com", "status": "active",
                             "webhook_secret": "SHOULD-NOT-BE-WRITTEN"}],
            "product_download_tokens": [{"token_hash": "x" * 64}],
        }
        self.broken = set()

    def _request(self, table, method="GET", params=None, body=None, prefer=None):
        if table in self.broken:
            raise RuntimeError("boom")
        rows = self.tables.get(table, [])
        params = params or {}
        off, lim = int(params.get("offset", 0)), int(params.get("limit", 1000))
        return [dict(r) for r in rows[off:off + lim]]


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "b1"

    def test_round_trip_verifies_and_pages_through_all_rows(self):
        manifest = backup.export_backup(FakeHosted(big=2503), self.out)
        self.assertTrue(manifest["complete"])
        self.assertEqual(manifest["tables"]["tasks"]["rows"], 2503)
        report = backup.verify_backup(self.out)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["rows"], 2503 + 1)

    def test_secret_columns_and_token_table_never_written(self):
        manifest = backup.export_backup(FakeHosted(), self.out)
        text = "".join(p.read_text() for p in self.out.iterdir())
        self.assertNotIn("SHOULD-NOT-BE-WRITTEN", text)
        self.assertEqual(manifest["tables"]["memberships"]["dropped_columns"], ["webhook_secret"])
        self.assertFalse((self.out / "product_download_tokens.jsonl").exists())
        self.assertIn("product_download_tokens", manifest["excluded_tables"])

    def test_tampering_missing_and_truncated_files_are_detected(self):
        backup.export_backup(FakeHosted(big=3), self.out)
        path = self.out / "tasks.jsonl"
        original = path.read_text()
        path.write_text(original.replace("t0001", "tXXXX"))
        self.assertIn("tasks: checksum mismatch", backup.verify_backup(self.out)["problems"])
        path.unlink()
        self.assertIn("tasks: file missing", backup.verify_backup(self.out)["problems"])

    def test_row_count_mismatch_is_detected(self):
        manifest = backup.export_backup(FakeHosted(big=3), self.out)
        mpath = self.out / "manifest.json"
        manifest["tables"]["tasks"]["rows"] = 99
        mpath.write_text(json.dumps(manifest))
        self.assertTrue(any("row count" in p or "checksum" in p for p in backup.verify_backup(self.out)["problems"]))

    def test_one_broken_table_is_reported_not_hidden(self):
        store = FakeHosted()
        store.broken.add("memberships")
        manifest = backup.export_backup(store, self.out)
        self.assertFalse(manifest["complete"])
        self.assertEqual(manifest["errors"], {"memberships": "RuntimeError"})
        report = backup.verify_backup(self.out)
        self.assertFalse(report["ok"])
        self.assertTrue(any("incomplete" in p for p in report["problems"]))

    def test_refuses_to_overwrite_existing_backup(self):
        backup.export_backup(FakeHosted(), self.out)
        with self.assertRaises(backup.BackupError):
            backup.export_backup(FakeHosted(), self.out)

    def test_files_are_private(self):
        backup.export_backup(FakeHosted(), self.out)
        for p in self.out.iterdir():
            self.assertEqual(p.stat().st_mode & 0o077, 0, p.name)

    def test_restore_plan_orders_parents_first_and_lists_regeneration_notes(self):
        backup.export_backup(FakeHosted(), self.out)
        plan = backup.restore_plan(self.out)
        self.assertTrue(plan["ok"])
        self.assertLess(plan["load_order"].index("tasks"), plan["load_order"].index("memberships"))
        self.assertTrue(any("product_download_tokens" in n for n in plan["notes"]))

    def test_sqlite_store_export_and_missing_manifest(self):
        store = TaskStore(Path(self.tmp.name) / "t.db")
        store.create_task("local task", task_id="t1")
        manifest = backup.export_backup(store, self.out)
        self.assertEqual(manifest["source"], "sqlite")
        self.assertEqual(manifest["tables"]["tasks"]["rows"], 1)
        self.assertIn("crm_companies", manifest["missing_tables"])
        self.assertTrue(backup.verify_backup(self.out)["ok"])
        self.assertFalse(backup.verify_backup(Path(self.tmp.name) / "nope")["ok"])


if __name__ == "__main__":
    unittest.main()
