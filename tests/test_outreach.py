import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from company import outreach
from company.approvals import ApprovalRequiredError, ApprovalDeniedError
from company.mailbox import MailConfig
from company.store import TaskStore


class Combined:
    """In-memory CRM tables (Supabase-style _request) + a real SQLite store for approvals/limits."""

    def __init__(self, tmp):
        self.sql = TaskStore(Path(tmp) / "t.db")
        self.t = {
            "crm_offers": [{"offer_id": "of-1", "company_id": "co-1", "contact_id": "ct-1",
                            "status": "draft", "email_subject": "NetCmd | Acme",
                            "email_body": "Merhaba,\n\nKısa değerlendirme.\n\nİlgilenmiyorsanız yanıtlayarak çıkabilirsiniz."}],
            "crm_companies": [{"company_id": "co-1", "company_name": "Acme", "stage": "qualified",
                               "source_type": "human_verified"}],
            "crm_contacts": [{"contact_id": "ct-1", "company_id": "co-1", "email": "it@acme.example",
                              "normalized_email": "it@acme.example", "legal_basis": "public_business_contact",
                              "consent_status": "unknown", "do_not_contact": False}],
            "crm_suppressions": [], "crm_mail_log": [],
        }

    def __getattr__(self, name):
        return getattr(self.sql, name)

    def _match(self, row, params):
        for k, v in (params or {}).items():
            if k in ("select", "limit", "order", "on_conflict"):
                continue
            if isinstance(v, str) and v.startswith("eq."):
                want = v[3:]
                have = row.get(k)
                if str(have).lower() != want.lower() and str(have) != want:
                    return False
        return True

    def _request(self, table, method="GET", params=None, body=None, prefer=None):
        rows = self.t.setdefault(table, [])
        if method == "GET":
            return [dict(r) for r in rows if self._match(r, params)]
        if method == "POST":
            rows.append(dict(body))
            return []
        if method == "PATCH":
            changed = []
            for r in rows:
                if self._match(r, params):
                    r.update(body)
                    changed.append(dict(r))
            return changed if prefer and "representation" in prefer else []
        return []


class FakeSMTP:
    sent = []
    fail = False

    def __init__(self, cfg):
        pass

    def send_message(self, msg):
        if FakeSMTP.fail:
            raise ConnectionError("down")
        FakeSMTP.sent.append(msg)

    def quit(self):
        pass


CFG = MailConfig(smtp_host="smtp.example", user="support@co.example", password="pw", from_addr="support@co.example")


class OutreachTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Combined(self.tmp.name)
        FakeSMTP.sent, FakeSMTP.fail = [], False
        patcher = patch.dict(os.environ, {"AI_COMPANY_OUTREACH_SEND": "true"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def approved(self, **override):
        ctx = outreach.preflight("of-1", self.db)
        scope = outreach.approval_scope("of-1", ctx["to"], ctx["digest"])
        scope.update(override)
        item = self.db.create_approval_request(outreach.ACTION, scope, "test", 24)
        self.db.decide_approval_request(item["approval_id"], "approved", "owner")
        return item["approval_id"]

    def send(self, approval_id):
        return outreach.send_offer("of-1", approval_id, store=self.db, cfg=CFG, smtp_factory=FakeSMTP)

    def offer_status(self):
        return self.db.t["crm_offers"][0]["status"]

    def test_disabled_by_default(self):
        with patch.dict(os.environ, {"AI_COMPANY_OUTREACH_SEND": ""}):
            with self.assertRaises(outreach.OutreachDisabled):
                self.send(self.approved())
        self.assertEqual(FakeSMTP.sent, [])

    def test_no_approval_means_no_send_and_draft_is_restored(self):
        with self.assertRaises(ApprovalRequiredError):
            self.send(None)
        self.assertEqual(FakeSMTP.sent, [])
        self.assertEqual(self.offer_status(), "draft")

    def test_pending_unapproved_request_cannot_send(self):
        ctx = outreach.preflight("of-1", self.db)
        item = self.db.create_approval_request(
            outreach.ACTION, outreach.approval_scope("of-1", ctx["to"], ctx["digest"]), "test", 24)
        with self.assertRaises(ApprovalDeniedError):
            self.send(item["approval_id"])
        self.assertEqual(FakeSMTP.sent, [])

    def test_approval_bound_to_exact_content(self):
        approval = self.approved(content_sha256="0" * 64)
        with self.assertRaises(ApprovalDeniedError):
            self.send(approval)
        self.assertEqual(FakeSMTP.sent, [])

    def test_approved_send_goes_once_and_logs_outbound(self):
        result = self.send(self.approved())
        self.assertEqual(result["status"], "sent")
        self.assertEqual(len(FakeSMTP.sent), 1)
        msg = FakeSMTP.sent[0]
        self.assertEqual(msg["To"], "it@acme.example")
        self.assertIn("unsubscribe", msg["List-Unsubscribe"])
        self.assertEqual(self.offer_status(), "sent")
        self.assertEqual(self.db.t["crm_mail_log"][0]["direction"], "outbound")
        self.assertEqual(self.db.t["crm_companies"][0]["stage"], "proposal")

    def test_approval_is_one_time_and_sent_offer_cannot_resend(self):
        approval = self.approved()
        self.send(approval)
        with self.assertRaises(outreach.OutreachBlocked):
            self.send(approval)
        self.assertEqual(len(FakeSMTP.sent), 1)

    def test_suppressed_contact_is_blocked(self):
        self.db.t["crm_suppressions"].append({"normalized_email": "it@acme.example"})
        with self.assertRaises(outreach.OutreachBlocked):
            outreach.preflight("of-1", self.db)

    def test_unverified_legal_basis_is_blocked(self):
        self.db.t["crm_contacts"][0]["legal_basis"] = "unverified"
        with self.assertRaises(outreach.OutreachBlocked):
            outreach.preflight("of-1", self.db)

    def test_unverified_company_is_blocked(self):
        self.db.t["crm_companies"][0]["source_type"] = "agent_research_unverified"
        with self.assertRaises(outreach.OutreachBlocked):
            outreach.preflight("of-1", self.db)

    def test_opted_out_contact_is_blocked(self):
        self.db.t["crm_contacts"][0]["do_not_contact"] = True
        with self.assertRaises(outreach.OutreachBlocked):
            outreach.preflight("of-1", self.db)

    def test_smtp_failure_restores_draft_and_spends_approval(self):
        FakeSMTP.fail = True
        approval = self.approved()
        with self.assertRaises(outreach.OutreachError):
            self.send(approval)
        self.assertEqual(self.offer_status(), "draft")
        FakeSMTP.fail = False
        with self.assertRaises(ApprovalDeniedError):  # old approval is consumed; no silent retry
            self.send(approval)
        self.assertEqual(FakeSMTP.sent, [])

    def test_opt_out_footer_added_when_missing(self):
        self.db.t["crm_offers"][0]["email_body"] = "Merhaba, kısa bir tanıtım."
        ctx = outreach.preflight("of-1", self.db)
        self.assertIn("unsubscribe", ctx["body"])

    def test_request_send_approval_notifies_with_scope(self):
        seen = []
        item = outreach.request_send_approval("of-1", self.db, notify=lambda i, extra="": seen.append((i, extra)))
        self.assertEqual(item["action"], outreach.ACTION)
        self.assertEqual(item["scope_json"]["to"], "it@acme.example")
        self.assertEqual(len(seen), 1)

    def test_per_recipient_daily_cap_is_enforced(self):
        cfg = MailConfig(smtp_host="s", user="u", password="p", from_addr="u@x.example",
                         max_per_sender_per_day=0)
        with self.assertRaises(outreach.OutreachBlocked):
            outreach.send_offer("of-1", self.approved(), store=self.db, cfg=cfg, smtp_factory=FakeSMTP)
        self.assertEqual(self.offer_status(), "draft")


if __name__ == "__main__":
    unittest.main()


class OutreachApiTests(unittest.TestCase):
    def test_routes_require_api_key_and_map_errors(self):
        import app
        from fastapi import HTTPException
        for path in ("/api/crm/offers/{offer_id}/send", "/api/crm/offers/{offer_id}/request-send"):
            route = next(r for r in app.app.routes if getattr(r, "path", "") == path)
            self.assertTrue(route.dependant.dependencies)
        with patch.dict(os.environ, {"AI_COMPANY_OUTREACH_SEND": ""}):
            with self.assertRaises(HTTPException) as ctx:
                app.crm_offer_send("of-1", app.OutreachSendInput(approval_id="apv-x"))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_status_reports_real_outbound_flag(self):
        import app
        with patch.dict(os.environ, {"AI_COMPANY_OUTREACH_SEND": ""}):
            self.assertFalse(app.crm_status()["outbound_sending"])
        with patch.dict(os.environ, {"AI_COMPANY_OUTREACH_SEND": "true"}):
            self.assertTrue(app.crm_status()["outbound_sending"])
