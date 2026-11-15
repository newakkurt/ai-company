import unittest
from unittest.mock import patch, Mock

from company import telegram_ops


class FakeStore:
    def __init__(self, data):
        self.data = data
    def _request(self, table, params=None):
        return self.data.get(table, [])


class TelegramOpsReportTests(unittest.TestCase):
    def test_income_separates_ledger_payout_and_bank(self):
        store = FakeStore({
            "payment_ledger": [{"gross_amount": 100, "currency": "USD"}],
            "provider_payouts": [
                {"amount": 80, "currency": "USD", "status": "paid", "provider_payout_id": "po-1"},
                {"amount": 5, "currency": "USD", "status": "paid", "provider_payout_id": None},
            ],
            "bank_settlements": [
                {"amount": 50, "currency": "USD", "provider_payout_id": "po-1"},
                {"amount": 10, "currency": "USD", "provider_payout_id": None},
            ],
        })
        report = telegram_ops.income_report(store)
        self.assertIn("Ledger kayıtlı satış (brüt): 100.00 USD", report)
        self.assertIn("Provider payout (paid): 85.00 USD", report)
        self.assertIn("ID eşleşmesine göre bankaya geçmeyen payout: 30.00 USD", report)
        self.assertIn("Payout ID bulunmayan paid payout: 5.00 USD", report)
        self.assertIn("Banka girişi: 60.00 USD", report)
        self.assertIn("Payout ID ile eşleşmeyen/fazla banka girişi: 10.00 USD", report)
        self.assertIn("Toplam tutar farkı (yaklaşık): 25.00 USD", report)
        self.assertIn("aynı currency ve provider_payout_id", report)

    def test_crm_report_lists_reviewable_company_and_source(self):
        store = FakeStore({"crm_companies": [{
            "company_id": "co-1", "company_name": "Example Ltd",
            "source_validation_status": "reachable_match", "source_type": "public_web",
            "source_url": "https://example.com/about", "stage": "new",
        }]})
        report = telegram_ops.crm_report(store)
        self.assertIn("Example Ltd", report)
        self.assertIn("https://example.com/about", report)
        self.assertIn("İnsan incelemesi bekleyen kaynak: 1", report)

    def test_errors_report_counts_dead_letters_without_retrying(self):
        store = FakeStore({
            "tasks": [{"task_id": "t-1", "status": "failed"}],
            "dead_letter_tasks": [{"task_id": "t-2", "last_error": {
                "error_type": "GeminiAPIError", "error_summary": "HTTP 429"}}],
        })
        report = telegram_ops.errors_report(store)
        self.assertIn("failed: 1", report)
        self.assertIn("dead-letter: 1", report)
        self.assertIn("GeminiAPIError", report)
        self.assertIn("salt okunurdur", report)

    def test_readyz_reports_live_health(self):
        response = Mock()
        response.status = 200
        response.read.return_value = b'{"ready":true,"database":{"connected":true},"worker":{"enabled":true,"running":true},"provider":{"ready":true}}'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch("company.telegram_ops.urlopen", return_value=response):
            report = telegram_ops.live_status()
        self.assertIn("HTTP 200", report)
        self.assertIn("READY", report)


if __name__ == "__main__":
    unittest.main()
