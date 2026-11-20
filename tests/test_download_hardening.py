"""Download token hardening: rate limit, refund on corrupt artifact, masked buyer address."""
import asyncio
import base64
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

import app
from company.ratelimit import SlidingWindowLimiter
from company.store import SupabaseTaskStore, TaskStore


class LimiterTests(unittest.TestCase):
    def test_blocks_after_limit_and_recovers_after_window(self):
        now = [0.0]
        limiter = SlidingWindowLimiter(2, 10, clock=lambda: now[0])
        self.assertEqual(limiter.check("ip"), (True, 0))
        self.assertEqual(limiter.check("ip"), (True, 0))
        allowed, retry = limiter.check("ip")
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry, 1)
        now[0] = 11.0
        self.assertTrue(limiter.check("ip")[0])

    def test_keys_are_independent(self):
        limiter = SlidingWindowLimiter(1, 60, clock=lambda: 0.0)
        self.assertTrue(limiter.check("a")[0])
        self.assertTrue(limiter.check("b")[0])
        self.assertFalse(limiter.check("a")[0])

    def test_memory_is_bounded(self):
        limiter = SlidingWindowLimiter(1, 60, max_keys=16, clock=lambda: 0.0)
        for index in range(200):
            limiter.check(f"ip-{index}")
        self.assertLessEqual(len(limiter._hits), 16)


class MaskEmailTests(unittest.TestCase):
    def test_mask_hides_local_part_and_domain(self):
        masked = app._mask_email("buyer@example.com")
        self.assertEqual(masked, "b***@e***.com")
        self.assertNotIn("buyer", masked)
        self.assertNotIn("example", masked)

    def test_invalid_values_are_fully_masked(self):
        self.assertEqual(app._mask_email(""), "***")
        self.assertEqual(app._mask_email("no-at-sign"), "***")


class DownloadEndpointHardeningTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(app, "_download_limiter", SlidingWindowLimiter(3, 600))
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _item(artifact=b"zip-data", sha=None, size=None):
        return {
            "product_id": "prd-abcdef123456", "name": "NetCmd PRO", "version": "1.0.0",
            "artifact_base64": base64.b64encode(artifact).decode("ascii"),
            "sha256": sha or hashlib.sha256(artifact).hexdigest(),
            "artifact_bytes": size if size is not None else len(artifact),
        }

    def test_rate_limit_returns_429_with_retry_after(self):
        fake = MagicMock()
        fake.consume_product_download.return_value = None
        with patch.object(app, "store", fake):
            for _ in range(3):
                with self.assertRaises(HTTPException) as ctx:
                    app.download_product("guess")
                self.assertEqual(ctx.exception.status_code, 404)
            with self.assertRaises(HTTPException) as ctx:
                app.download_product("guess")
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertIn("Retry-After", ctx.exception.headers)
        self.assertEqual(fake.consume_product_download.call_count, 3)

    def test_corrupt_base64_gives_the_download_back(self):
        item = self._item()
        item["artifact_base64"] = "%%not-base64%%"
        fake = MagicMock()
        fake.consume_product_download.return_value = item
        with patch.object(app, "store", fake):
            with self.assertRaises(HTTPException) as ctx:
                app.download_product("token-1")
        self.assertEqual(ctx.exception.status_code, 503)
        fake.release_product_download.assert_called_once_with(
            hashlib.sha256(b"token-1").hexdigest())

    def test_checksum_mismatch_gives_the_download_back(self):
        fake = MagicMock()
        fake.consume_product_download.return_value = self._item(sha="0" * 64)
        with patch.object(app, "store", fake):
            with self.assertRaises(HTTPException) as ctx:
                app.download_product("token-2")
        self.assertEqual(ctx.exception.status_code, 503)
        fake.release_product_download.assert_called_once()

    def test_failed_refund_does_not_mask_the_503(self):
        fake = MagicMock()
        fake.consume_product_download.return_value = self._item(sha="0" * 64)
        fake.release_product_download.side_effect = RuntimeError("db down")
        with patch.object(app, "store", fake):
            with self.assertRaises(HTTPException) as ctx:
                app.download_product("token-3")
        self.assertEqual(ctx.exception.status_code, 503)

    def test_successful_download_is_not_refunded(self):
        fake = MagicMock()
        fake.consume_product_download.return_value = self._item()
        with patch.object(app, "store", fake):
            response = app.download_product("token-4")
        self.assertEqual(response.body, b"zip-data")
        fake.release_product_download.assert_not_called()

    def test_client_ip_uses_rightmost_forwarded_entry(self):
        request = MagicMock()
        request.headers = {"x-forwarded-for": "6.6.6.6, 10.0.0.9"}
        self.assertEqual(app._client_ip(request), "10.0.0.9")
        request.headers = {}
        request.client.host = "127.0.0.1"
        self.assertEqual(app._client_ip(request), "127.0.0.1")
        self.assertEqual(app._client_ip(None), "unknown")


class DeliveryNotificationTests(unittest.TestCase):
    def test_owner_notification_masks_buyer_email(self):
        sent = []

        class FakeStore:
            def get_product_download_token_for_entitlement(self, _id):
                return None

            def create_product_download_token(self, *args, **kwargs):
                return True

            def update_product_entitlement_delivery(self, *args):
                pass

        entitlement = {"entitlement_id": "e1", "subscription_id": "s1",
                       "buyer_email": "buyer@example.com", "buyer_name": "Buyer"}
        release = {"release_status": "approved_for_sale", "name": "NetCmd PRO"}
        with patch.object(app, "store", FakeStore()), \
                patch.object(app, "send_product_delivery_email", return_value=False), \
                patch.object(app, "notify_owner", side_effect=lambda text: sent.append(text)):
            status = asyncio.run(app._deliver_product_entitlement(entitlement, release))
        self.assertEqual(status, "manual_required")
        self.assertEqual(len(sent), 1)
        self.assertNotIn("buyer@example.com", sent[0])
        self.assertIn("b***@e***.com", sent[0])
        self.assertIn("/download/", sent[0])  # manual-delivery fallback is unchanged


class ReleaseDownloadStoreTests(unittest.TestCase):
    def test_sqlite_release_decrements_but_never_below_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TaskStore(Path(tmp) / "dl.db")
            with store._connect() as db:
                db.execute(
                    "INSERT INTO product_download_tokens (token_hash, entitlement_id, status, "
                    "download_count, max_downloads, expires_at, created_at) "
                    "VALUES ('h','e','active',2,5,'2099-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')")
            self.assertTrue(store.release_product_download("h"))
            self.assertTrue(store.release_product_download("h"))
            self.assertFalse(store.release_product_download("h"))
            self.assertFalse(store.release_product_download("missing"))

    def test_supabase_release_uses_optimistic_filter(self):
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_ANON_KEY": "public-test-key",
            "SUPABASE_DB_GATE_KEY": "private-test-key",
        }):
            store = SupabaseTaskStore()
        with patch.object(SupabaseTaskStore, "_request") as mocked:
            mocked.side_effect = [[{"download_count": 3}], [{"token_hash": "h"}]]
            self.assertTrue(store.release_product_download("h"))
            patch_filter, patch_body = mocked.call_args_list[1].args[2], mocked.call_args_list[1].args[3]
            self.assertEqual(patch_filter["download_count"], "eq.3")
            self.assertEqual(patch_body, {"download_count": 2})
        with patch.object(SupabaseTaskStore, "_request", return_value=[{"download_count": 0}]) as mocked:
            self.assertFalse(store.release_product_download("h"))
            self.assertEqual(mocked.call_count, 1)


if __name__ == "__main__":
    unittest.main()
