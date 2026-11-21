"""A draft that keeps failing must stop being retried every poll cycle."""
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

from company import mailbox
from company.mailbox import MAX_DRAFT_ATTEMPTS, MailConfig, process_inbox
from company.store import TaskStore


def _raw(message_id="<m1@example.com>", sender="buyer@example.com", body="How do I install the tool?"):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = sender, "support@ours.test", "Install help", message_id
    msg.set_content(body)
    return msg.as_bytes()


class FakeImap:
    def __init__(self, raws):
        self.raws, self.flags, self.logged_out = raws, [], False

    def select(self, _box):
        return "OK", [b""]

    def search(self, *_args):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.raws)))]

    def fetch(self, num, _spec):
        return "OK", [(b"hdr", self.raws[int(num) - 1])]

    def store(self, num, _op, flag):
        self.flags.append((int(num), flag))

    def logout(self):
        self.logged_out = True


class FailingProvider:
    def __init__(self):
        self.calls = 0

    def generate(self, *_args, **_kwargs):
        self.calls += 1
        raise RuntimeError("quota exceeded")


class GoodProvider:
    def generate(self, *_args, **_kwargs):
        return "Thanks for writing. Please see the README."


class DraftRetryLimitTests(unittest.TestCase):
    def setUp(self):
        mailbox._draft_failures.clear()
        self.addCleanup(mailbox._draft_failures.clear)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = TaskStore(Path(self.tmp.name) / "mail.db")
        self.cfg = MailConfig(imap_host="i", smtp_host="s", user="support@ours.test", password="x",
                              from_addr="support@ours.test", mode="draft")
        self.notes = []

    def _cycle(self, imap, provider):
        return process_inbox(cfg=self.cfg, provider=provider, imap_factory=lambda _c: imap,
                             smtp_factory=lambda _c: None, notifier=self.notes.append, store=self.store)

    def test_failing_draft_is_retried_then_flagged_and_owner_notified_once(self):
        provider = FailingProvider()
        for cycle in range(MAX_DRAFT_ATTEMPTS):
            imap = FakeImap([_raw()])
            stats = self._cycle(imap, provider)
            if cycle < MAX_DRAFT_ATTEMPTS - 1:
                self.assertEqual(imap.flags, [])          # still unread: next cycle retries
                self.assertEqual(stats["escalated"], 0)
        self.assertEqual(provider.calls, MAX_DRAFT_ATTEMPTS)
        self.assertEqual(imap.flags, [(1, "\\Flagged")])  # flagged on the last attempt
        self.assertEqual(stats["escalated"], 1)
        self.assertEqual(len(self.notes), 1)
        self.assertIn("RuntimeError", self.notes[0])
        self.assertNotIn("quota exceeded", self.notes[0])  # no provider/message detail leaked
        self.assertNotIn("How do I install", self.notes[0])  # mail body never goes to the notifier

    def test_flagged_message_is_not_fetched_again_so_no_more_llm_calls(self):
        provider = FailingProvider()
        for _ in range(MAX_DRAFT_ATTEMPTS):
            self._cycle(FakeImap([_raw()]), provider)
        calls_after_flag = provider.calls
        # real IMAP search uses UNFLAGGED: a flagged message no longer appears
        self._cycle(FakeImap([]), provider)
        self.assertEqual(provider.calls, calls_after_flag)

    def test_success_resets_the_counter(self):
        self._cycle(FakeImap([_raw()]), FailingProvider())
        self.assertEqual(mailbox._draft_failures, {"<m1@example.com>": 1})
        self._cycle(FakeImap([_raw()]), GoodProvider())
        self.assertEqual(mailbox._draft_failures, {})

    def test_tracked_failures_are_bounded(self):
        for index in range(mailbox._MAX_TRACKED_FAILURES + 50):
            mailbox._record_draft_failure(f"k{index}")
        self.assertLessEqual(len(mailbox._draft_failures), mailbox._MAX_TRACKED_FAILURES)


class SupabaseRequeueThrottleTests(unittest.TestCase):
    def setUp(self):
        import os
        from unittest.mock import patch
        env = patch.dict(os.environ, {"SUPABASE_URL": "https://example.supabase.co",
                                      "SUPABASE_ANON_KEY": "public-test-key",
                                      "SUPABASE_DB_GATE_KEY": "private-test-key"})
        env.start()
        self.addCleanup(env.stop)

    def test_stale_scan_runs_first_then_at_most_once_per_interval(self):
        from unittest.mock import patch
        from company import store as store_module
        hosted = store_module.SupabaseTaskStore()
        clock = [1000.0]
        with patch.object(store_module.time, "monotonic", lambda: clock[0]), \
                patch.object(hosted, "requeue_stale_tasks") as requeue, \
                patch.object(hosted, "_request", return_value=[]):
            self.assertIsNone(hosted.claim_next_task())
            clock[0] += 15
            self.assertIsNone(hosted.claim_next_task())
            clock[0] += 15
            self.assertIsNone(hosted.claim_next_task())
            self.assertEqual(requeue.call_count, 1)
            clock[0] += store_module.REQUEUE_CHECK_SECONDS
            hosted.claim_next_task()
            self.assertEqual(requeue.call_count, 2)

    def test_throttle_state_is_per_instance(self):
        from unittest.mock import patch
        from company import store as store_module
        first, second = store_module.SupabaseTaskStore(), store_module.SupabaseTaskStore()
        with patch.object(first, "requeue_stale_tasks") as r1, patch.object(first, "_request", return_value=[]), \
                patch.object(second, "requeue_stale_tasks") as r2, patch.object(second, "_request", return_value=[]):
            first.claim_next_task()
            second.claim_next_task()
        self.assertEqual((r1.call_count, r2.call_count), (1, 1))


if __name__ == "__main__":
    unittest.main()
