"""Lead -> customer funnel on the CRM primitives, in memory.

Proves the guard rails hold across the whole journey: an agent-found company cannot reach a
sales stage or receive an offer until a human verified its source; offers stay drafts; an
unsubscribe reply suppresses the contact for good.
"""
import unittest
from unittest.mock import patch

from company.crm import (
    create_offer, is_suppressed, record_mail, update_company_stage, upsert_company,
    upsert_contact, verify_company, verify_unchecked_companies,
)
from memory_postgrest import MemoryPostgrest

REACHABLE = {
    "source_validation_status": "reachable_match", "source_http_status": 200,
    "source_page_title": "Acme Networks", "source_checked_at": "2026-11-15T00:00:00+00:00",
    "source_validation_note": "HTTP 200; company-name token found in page text.",
}


class MemStore(MemoryPostgrest):
    def __init__(self):
        self._init_memory()


def lead():
    return {
        "company_name": "Acme Networks", "country": "Türkiye", "website": "https://acme.example",
        "industry": "MSP", "need_summary": "multi-site network audit", "fit_reason": "30+ sites",
        "source_name": "Company site", "source_url": "https://acme.example/about",
        "business_email": "info@acme.example",
    }


class CustomerFunnelTests(unittest.TestCase):
    def setUp(self):
        self.store = MemStore()

    def reachable_company(self):
        company = upsert_company(lead(), self.store)
        with patch("company.source_verification.verify_public_source", return_value=REACHABLE):
            verify_unchecked_companies(self.store, limit=2)
        return company["company_id"]

    def test_full_journey_lead_to_won_with_human_gate_and_unsubscribe(self):
        company = upsert_company(lead(), self.store)
        cid = company["company_id"]
        self.assertEqual(company["stage"], "new")
        self.assertEqual(company["score_breakdown"]["source_quality"], 0)

        # Agent-found leads cannot skip human review.
        with self.assertRaises(PermissionError):
            update_company_stage(cid, "qualified", self.store)
        with self.assertRaises(PermissionError):
            create_offer(cid, "NetCmd PRO", self.store)
        with self.assertRaises(ValueError):  # unreachable/unchecked source is not reviewable
            verify_company(cid, self.store)

        # Automated reachability check is evidence, not approval.
        with patch("company.source_verification.verify_public_source", return_value=REACHABLE):
            checked = verify_unchecked_companies(self.store, limit=2)
        self.assertEqual(checked, [{"company_id": cid, "source_validation_status": "reachable_match"}])
        self.assertNotEqual(self.store.rows("crm_companies")[0]["source_type"], "human_verified")

        # Human verification raises the score and unlocks the sales stages.
        verified = verify_company(cid, self.store)
        self.assertEqual(verified["source_type"], "human_verified")
        self.assertEqual(verified["score_breakdown"]["source_quality"], 15)
        self.assertEqual(update_company_stage(cid, "qualified", self.store)["stage"], "qualified")

        contact = upsert_contact(cid, {
            "email": "Buyer@Acme.example", "full_name": "Ali Veli",
            "source_url": "https://acme.example/contact", "legal_basis": "legitimate_interest",
        }, self.store)
        self.assertEqual(contact["email"], "buyer@acme.example")

        # The offer is a draft for the owner; nothing is sent.
        offer = create_offer(cid, "NetCmd PRO", self.store)
        self.assertEqual(offer["status"], "draft")
        self.assertIn("Acme Networks", offer["email_subject"])
        self.assertIn("iletişimden çıkabilirsiniz", offer["email_body"])
        self.assertEqual(self.store.rows("crm_mail_log"), [])

        # The prospect replies with an opt-out: suppressed globally, no more offers.
        reply = record_mail("buyer@acme.example", "inbound", "Re: teklif",
                            "Please unsubscribe me", store=self.store)
        self.assertEqual(reply["category"], "unsubscribe")
        self.assertTrue(is_suppressed("buyer@acme.example", self.store))
        with self.assertRaises(PermissionError):
            create_offer(cid, "NetCmd PRO", self.store)

    def test_won_requires_human_verification(self):
        cid = upsert_company(lead(), self.store)["company_id"]
        with self.assertRaises(PermissionError):
            update_company_stage(cid, "won", self.store)
        verify_company(self.reachable_company(), self.store)
        self.assertEqual(update_company_stage(cid, "won", self.store)["stage"], "won")

    def test_sensitive_inbound_mail_is_escalated_not_auto_handled(self):
        result = record_mail("client@example.com", "inbound", "İade talebi",
                             "Ödemem için iade istiyorum", store=self.store)
        self.assertEqual(result["category"], "sensitive_escalation")
        self.assertTrue(result["action_required"])

    def test_company_without_https_source_is_rejected(self):
        with self.assertRaises(ValueError):
            upsert_company({**lead(), "source_url": "http://acme.example"}, self.store)

    def test_duplicate_company_is_merged_not_duplicated(self):
        upsert_company(lead(), self.store)
        upsert_company({**lead(), "company_name": "ACME  Networks"}, self.store)
        self.assertEqual(len(self.store.rows("crm_companies")), 1)


if __name__ == "__main__":
    unittest.main()
