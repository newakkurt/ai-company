import unittest
from datetime import datetime, timezone

from company.funnel import build_funnel


class FakeStore:
    def __init__(self, tables, fail=()):
        self.tables, self.fail = tables, set(fail)

    def _request(self, table, method="GET", params=None, body=None, prefer=None):
        if table in self.fail:
            raise RuntimeError("boom")
        return self.tables.get(table, [])


NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def by_key(funnel):
    return {s["key"]: s for s in funnel["stages"]}


class FunnelTests(unittest.TestCase):
    def tables(self):
        return {
            "crm_companies": [
                {"company_id": "a", "stage": "new", "source_type": "human_verified",
                 "source_validation_status": "reachable_match"},
                {"company_id": "b", "stage": "new", "source_type": "ai", "source_validation_status": "unreachable"},
                {"company_id": "c", "stage": "new", "source_type": "ai", "source_validation_status": "unchecked"},
            ],
            "crm_offers": [{"status": "draft", "created_at": NOW.isoformat()}],
            "crm_followups": [],
            "crm_mail_log": [{"direction": "inbound", "category": "inquiry"},
                             {"direction": "outbound", "category": "offer"}],
            "payment_ledger": [{"currency": "USD", "gross_amount": "30", "net_estimate": "27",
                                "received_at": NOW.isoformat()}],
            "provider_payouts": [], "bank_settlements": [], "memberships": [],
        }

    def test_each_stage_is_counted_separately(self):
        s = by_key(build_funnel(FakeStore(self.tables()), now=NOW))
        self.assertEqual(s["candidates"]["count"], 3)
        self.assertEqual(s["source_checked"]["count"], 2)
        self.assertEqual(s["human_verified"]["count"], 1)
        self.assertEqual(s["offers_drafted"]["count"], 1)
        self.assertEqual(s["outreach_sent"]["count"], 1)
        self.assertEqual(s["replies"]["count"], 1)
        self.assertEqual(s["paid_webhook"]["count"], 1)

    def test_webhook_sale_is_not_counted_as_payout_or_bank_revenue(self):
        s = by_key(build_funnel(FakeStore(self.tables()), now=NOW))
        self.assertEqual(s["provider_paid"]["count"], 0)
        self.assertEqual(s["bank_received"]["count"], 0)

    def test_untracked_checkout_is_unavailable_not_zero(self):
        s = by_key(build_funnel(FakeStore(self.tables()), now=NOW))
        self.assertFalse(s["checkout_started"]["available"])
        self.assertIsNone(s["checkout_started"]["count"])

    def test_failed_source_is_unavailable_not_zero(self):
        f = build_funnel(FakeStore(self.tables(), fail={"payment_ledger"}), now=NOW)
        s = by_key(f)
        self.assertFalse(s["paid_webhook"]["available"])
        self.assertIsNone(s["paid_webhook"]["count"])
        self.assertIn("payments", f["errors"])
        self.assertTrue(s["candidates"]["available"])

    def test_sqlite_mode_reports_unavailable(self):
        class Sqlite:  # no _request -> hosted data only
            pass
        s = by_key(build_funnel(Sqlite(), now=NOW))
        self.assertTrue(all(not v["available"] for v in s.values()))


class FunnelEndpointTests(unittest.TestCase):
    def test_endpoint_uses_store_and_requires_api_key(self):
        from unittest.mock import patch
        import app
        route = next(r for r in app.app.routes if getattr(r, "path", "") == "/api/sales/funnel")
        self.assertTrue(route.dependant.dependencies, "funnel must require the API key")
        with patch.object(app, "store", FakeStore(FunnelTests().tables())):
            body = app.sales_funnel()
        self.assertEqual(by_key(body)["candidates"]["count"], 3)


if __name__ == "__main__":
    unittest.main()
