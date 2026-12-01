"""Fee-model parity with the old hard-coded values, env overrides, and paged payment summary."""
import os
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

import app


class FeeModelTests(unittest.TestCase):
    def test_defaults_match_previous_hard_coded_formulas(self):
        for gross in (Decimal("69"), Decimal("12.50"), Decimal("0.99"), Decimal("1000")):
            platform, processing, payout = app.estimate_fees(gross)
            self.assertEqual(platform, (gross * Decimal("0.05")).quantize(Decimal("0.01")))
            self.assertEqual(processing, (gross * Decimal("0.034") + Decimal("0.30")).quantize(Decimal("0.01")))
            self.assertEqual(payout, (gross * Decimal("0.005")).quantize(Decimal("0.01")))

    def test_reported_platform_fee_is_kept(self):
        platform, _, _ = app.estimate_fees(Decimal("10"), Decimal("0.50"))
        self.assertEqual(platform, Decimal("0.50"))

    def test_env_overrides_and_invalid_values_fall_back(self):
        with patch.dict(os.environ, {"BMC_PLATFORM_FEE_RATE": "0.10", "BMC_PROCESSING_FEE_FIXED": "abc",
                                     "BMC_PAYOUT_FEE_RATE": "-1"}):
            model = app.fee_assumptions()
            platform, processing, payout = app.estimate_fees(Decimal("100"))
        self.assertEqual(model["platform_fee_rate"], Decimal("0.10"))
        self.assertEqual(model["processing_fee_fixed"], Decimal("0.30"))
        self.assertEqual(model["payout_fee_rate"], Decimal("0.005"))
        self.assertEqual(platform, Decimal("10.00"))
        self.assertEqual(payout, Decimal("0.50"))


class PagedSummaryTests(unittest.TestCase):
    def _store(self, total):
        fake = MagicMock()

        def request(table, params=None, **_):
            offset, limit = int(params["offset"]), int(params["limit"])
            return [{"i": n} for n in range(offset, min(total, offset + limit))]

        fake._request.side_effect = request
        return fake

    def test_reads_every_page_beyond_the_old_2000_row_slice(self):
        fake = self._store(2500)
        with patch.object(app, "store", fake):
            rows, truncated = app._fetch_all_rows("payment_ledger", "received_at.desc")
        self.assertEqual(len(rows), 2500)
        self.assertFalse(truncated)
        self.assertEqual({int(c.kwargs["params"]["limit"]) for c in fake._request.call_args_list}, {1000})
        self.assertEqual(fake._request.call_count, 3)

    def test_page_size_never_exceeds_supabase_default_max_rows(self):
        fake = self._store(3000)
        with patch.object(app, "store", fake):
            app._fetch_all_rows("payment_ledger", "received_at.desc")
        self.assertTrue(all(int(c.kwargs["params"]["limit"]) <= 1000 for c in fake._request.call_args_list))

    def test_cap_marks_result_truncated(self):
        fake = self._store(5000)
        with patch.object(app, "store", fake):
            rows, truncated = app._fetch_all_rows("payment_ledger", "received_at.desc", cap=1500)
        self.assertEqual(len(rows), 1500)
        self.assertTrue(truncated)

    def test_empty_table(self):
        fake = self._store(0)
        with patch.object(app, "store", fake):
            self.assertEqual(app._fetch_all_rows("provider_payouts", "created_at.desc"), ([], False))

    def test_summary_reports_totals_across_pages_and_fee_assumptions(self):
        def request(table, params=None, **_):
            offset, limit = int(params["offset"]), int(params["limit"])
            total = 1200 if table == "payment_ledger" else 0
            return [{"received_at": "2026-11-01T00:00:00+00:00", "currency": "USD", "gross_amount": "1",
                     "platform_fee_amount": "0", "processing_fee_estimate": "0", "net_estimate": "1"}
                    for _ in range(offset, min(total, offset + limit))]
        fake = MagicMock()
        fake._request.side_effect = request
        with patch.object(app, "store", fake):
            result = app.payments_summary(months=12)
        self.assertEqual(result["ledger_entries"], 1200)
        self.assertEqual(result["totals_by_currency"]["USD"]["gross"], "1200.00")
        self.assertEqual(result["truncated"], {"ledger": False, "provider_payouts": False, "bank_settlements": False})
        self.assertEqual(result["fee_assumptions"]["platform_fee_rate"], "0.05")


if __name__ == "__main__":
    unittest.main()
