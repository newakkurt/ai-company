"""End-to-end payment flow on the hosted (Supabase) code path, in memory.

signed BMC webhook -> membership + onboarding task -> ledger -> entitlement/delivery
-> owner notification -> provider payout -> bank settlement -> CEO report.
Calls the real FastAPI handlers; only the network (PostgREST, SMTP, Telegram) is faked.
"""
import asyncio
import hashlib
import hmac
import json
import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import app
from company import ceo_report
from company.store import SupabaseTaskStore
from memory_postgrest import MemoryPostgrest

SECRET = "e2e-webhook-secret"
SUB = "sub-e2e-1"


class FakeSupabase(MemoryPostgrest, SupabaseTaskStore):
    def __init__(self):
        self._init_memory()


class FakeRequest:
    def __init__(self, raw: bytes):
        self._raw = raw

    async def body(self):
        return self._raw


def signed(event: dict):
    raw = json.dumps(event).encode()
    return FakeRequest(raw), hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()


def membership_event(event_type="membership.started", amount="69", level=42, sub=SUB, event_id="9001"):
    return {
        "event_id": event_id, "type": event_type, "live_mode": True, "created": 1763000000,
        "data": {
            "id": sub, "supporter_email": "buyer@example.com", "supporter_name": "Buyer",
            "membership_level_id": level, "membership_level_name": "NetCmd PRO",
            "amount": amount, "currency": "USD", "status": "active",
            "started_at": 1763000000, "current_period_start": 1763000000,
            "current_period_end": 1765600000,
        },
    }


class PaymentFlowTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeSupabase()
        env = {
            "BMC_WEBHOOK_SECRET": SECRET, "BMC_PRO_MEMBERSHIP_LEVEL_ID": "42",
            "BMC_PRO_PRICE_USD": "69", "BMC_PRO_PRODUCT_ID": "prd-e2e",
            "BMC_PRODUCT_LEVEL_MAP": "", "BMC_EXTRA_PRODUCT_MAP": "",
        }
        patch.dict(os.environ, env).start()
        patch.object(app, "store", self.store).start()
        self.sale = patch.object(app, "notify_sale").start()
        self.owner = patch.object(app, "notify_owner").start()
        self.unexpected = patch.object(app, "notify_unexpected_payment").start()
        self.cancelled = patch.object(app, "notify_cancellation").start()
        self.email = patch.object(app, "send_product_delivery_email", return_value=True).start()
        self.addCleanup(patch.stopall)

    # -- helpers
    def post(self, event, signature=None):
        request, good = signed(event)
        return asyncio.run(app.buymeacoffee_webhook(
            request, signature=good if signature is None else signature))

    def seed_release(self, status):
        self.store.rows("product_releases").append({
            "product_id": "prd-e2e", "name": "NetCmd PRO", "version": "1.0.0",
            "release_status": status, "sha256": "a" * 64, "artifact_bytes": 10,
        })

    # -- webhook gate
    def test_bad_signature_is_rejected_and_nothing_is_recorded(self):
        with self.assertRaises(app.HTTPException) as ctx:
            self.post(membership_event(), signature="0" * 64)
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(self.store.rows("payment_ledger"), [])
        self.assertEqual(self.store.rows("memberships"), [])

    def test_test_mode_events_are_ignored(self):
        event = {**membership_event(), "live_mode": False}
        self.assertEqual(self.post(event), {"ok": True, "ignored": "test_event"})
        self.assertEqual(self.store.rows("payment_ledger"), [])

    # -- sale
    def test_paid_sale_with_approved_release_is_recorded_delivered_and_notified_once(self):
        self.seed_release("approved_for_sale")
        result = self.post(membership_event())
        self.assertEqual(result["membership_status"], "active")
        self.assertEqual(result["delivery_status"], "sent")

        self.assertEqual(self.store.rows("memberships")[0]["status"], "active")
        ledger = self.store.rows("payment_ledger")
        self.assertEqual(len(ledger), 1)
        self.assertEqual((ledger[0]["gross_amount"], ledger[0]["currency"]), ("69", "USD"))
        self.assertEqual(ledger[0]["entry_status"], "recognized_estimate")
        self.assertEqual(Decimal(ledger[0]["net_estimate"]), Decimal("62.56"))

        task = self.store.get_task(f"bmc-sub-{SUB}")
        self.assertEqual(len(task["assignments"]), 4)
        entitlement = self.store.rows("product_entitlements")[0]
        self.assertEqual((entitlement["status"], entitlement["delivery_status"]), ("active", "sent"))
        tokens = self.store.rows("product_download_tokens")
        self.assertEqual(len(tokens), 1)
        self.assertEqual(len(tokens[0]["token_hash"]), 64)  # only the hash is stored
        self.email.assert_called_once()
        self.assertEqual(self.email.call_args.args[0], "buyer@example.com")
        self.sale.assert_called_once()

    def test_replayed_webhook_is_idempotent(self):
        self.seed_release("approved_for_sale")
        self.post(membership_event())
        self.assertEqual(self.post(membership_event()), {"ok": True, "duplicate": True})
        self.assertEqual(len(self.store.rows("payment_ledger")), 1)
        self.sale.assert_called_once()
        self.email.assert_called_once()

    def test_unpublished_release_records_the_sale_but_holds_delivery_until_publish(self):
        # Current production state: product is review_required.
        self.seed_release("review_required")
        result = self.post(membership_event())
        self.assertEqual(result["delivery_status"], "pending")
        self.assertEqual(len(self.store.rows("payment_ledger")), 1)
        self.assertEqual(self.store.rows("product_download_tokens"), [])
        self.email.assert_not_called()
        self.assertIn("yayın onayını bekliyor", self.owner.call_args.args[0])

        self.store.update_product_release_status("prd-e2e", "approved_for_sale")
        delivered = asyncio.run(app.deliver_pending_product_entitlement(SUB))
        self.assertEqual(delivered["delivery_status"], "sent")
        self.email.assert_called_once()

    def test_wrong_price_or_unknown_plan_is_not_activated(self):
        self.seed_release("approved_for_sale")
        mismatch = self.post(membership_event(amount="59", event_id="9002"))
        self.assertEqual(mismatch["ignored"], "product_or_price_mismatch")
        unmapped = self.post(membership_event(level=7, sub="sub-other", event_id="9003"))
        self.assertEqual(unmapped["ignored"], "unmapped_product_level")
        self.assertEqual(self.store.rows("memberships"), [])
        self.assertEqual(self.store.rows("payment_ledger"), [])
        self.unexpected.assert_called_once()  # owner is told about the price mismatch
        self.sale.assert_not_called()

    def test_yearly_membership_price_is_accepted_when_configured(self):
        self.seed_release("approved_for_sale")
        with patch.dict(os.environ, {"BMC_PRO_YEARLY_PRICE_USD": "690"}):
            yearly = self.post(membership_event(amount="690", event_id="9004"))
            wrong = self.post(membership_event(amount="700", sub="sub-yearly-bad", event_id="9005"))
        self.assertEqual(yearly["membership_status"], "active")
        self.assertEqual(yearly["delivery_status"], "sent")
        self.assertEqual(wrong["ignored"], "product_or_price_mismatch")
        ledger = self.store.rows("payment_ledger")
        self.assertEqual(len(ledger), 1)
        self.assertEqual((ledger[0]["gross_amount"], ledger[0]["currency"]), ("690", "USD"))
        self.sale.assert_called_once()
        self.unexpected.assert_called_once()

    def test_product_level_map_can_set_yearly_price(self):
        self.seed_release("approved_for_sale")
        level_map = json.dumps({"42": {"product_id": "prd-e2e", "price_usd": "69", "yearly_price_usd": "690"}})
        with patch.dict(os.environ, {"BMC_PRODUCT_LEVEL_MAP": level_map, "BMC_PRO_YEARLY_PRICE_USD": ""}):
            yearly = self.post(membership_event(amount="690", event_id="9006"))
        self.assertEqual(yearly["membership_status"], "active")
        self.assertEqual(yearly["delivery_status"], "sent")
        self.assertEqual(self.store.rows("payment_ledger")[0]["gross_amount"], "690")

    def test_refund_is_ledgered_as_negative_and_revokes_entitlement(self):
        self.seed_release("approved_for_sale")
        self.post(membership_event())
        refund = {"event_id": "9100", "type": "membership.refunded", "live_mode": True,
                  "created": 1763100000,
                  "data": {"id": SUB, "subscription_id": SUB, "amount": "69", "currency": "USD",
                           "refunded_at": 1763100000}}
        self.assertEqual(self.post(refund)["refund_recorded"], True)
        ledger = {r["entry_status"]: r for r in self.store.rows("payment_ledger")}
        self.assertEqual(ledger["refund_reported"]["gross_amount"], "-69")
        self.assertEqual(self.store.rows("product_entitlements")[0]["status"], "refunded")
        self.unexpected.assert_called_once()

    def test_cancellation_updates_membership_and_entitlement(self):
        self.seed_release("approved_for_sale")
        self.post(membership_event())
        cancel = membership_event("membership.cancelled", event_id="9200")
        cancel["data"]["current_period_start"] = 1764000000
        self.assertEqual(self.post(cancel)["membership_status"], "updated")
        self.assertEqual(self.store.rows("memberships")[0]["status"], "canceled")
        self.assertEqual(self.store.rows("product_entitlements")[0]["status"], "cancelled")
        self.cancelled.assert_called_once()

    # -- reconciliation
    def test_revenue_is_verified_only_after_a_bank_settlement(self):
        self.seed_release("approved_for_sale")
        self.post(membership_event())
        now = datetime.now(timezone.utc)

        summary = app.payments_summary()
        self.assertEqual(summary["gross_recorded"], {"USD": "69.00"})
        self.assertEqual(summary["bank_received_total"], {})
        report = ceo_report.format_report(ceo_report.collect(self.store, now=now))
        self.assertIn("Doğrulanmış gelir (banka girişi): 0.00", report)
        self.assertIn("Kayıtlı satış (webhook, brüt): 69.00 USD", report)

        app.record_provider_payout(app.ProviderPayoutInput(
            provider_payout_id="po-1", amount=Decimal("62.00"), status="paid"))
        report = ceo_report.format_report(ceo_report.collect(self.store, now=now))
        self.assertIn("Doğrulanmış gelir (banka girişi): 0.00", report)  # payout alone is not revenue
        self.assertIn("Provider payout ödenmiş ama bankaya geçtiği kayıtlı değil", report)

        settlement = app.BankSettlementInput(
            provider_payout_id="po-1", amount=Decimal("62.00"), bank_reference="BANK-1", received_at=now)
        self.assertFalse(app.record_bank_settlement(settlement)["duplicate"])
        self.assertTrue(app.record_bank_settlement(settlement)["duplicate"])  # idempotent
        report = ceo_report.format_report(ceo_report.collect(self.store, now=now))
        self.assertIn("Doğrulanmış gelir (banka girişi): 62.00 USD", report)
        self.assertNotIn("Provider payout ödenmiş ama bankaya", report)
        self.assertNotIn("buyer@example.com", report)


if __name__ == "__main__":
    unittest.main()
