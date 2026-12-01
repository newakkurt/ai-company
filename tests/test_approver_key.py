import unittest
from unittest.mock import patch

from fastapi import HTTPException

import app


class ApproverKeyTests(unittest.TestCase):
    def _call(self, header, key):
        with patch.dict("os.environ", {"AI_COMPANY_APPROVER_KEY": key}):
            return app.require_approver_key(x_approver_key=header)

    def test_unset_key_keeps_old_behaviour(self):
        self.assertIsNone(self._call(None, ""))
        self.assertIsNone(self._call("anything", ""))

    def test_correct_key_is_accepted(self):
        self.assertIsNone(self._call("appr-key", "appr-key"))

    def test_missing_or_wrong_key_is_403(self):
        for header in (None, "", "wrong"):
            with self.assertRaises(HTTPException) as ctx:
                self._call(header, "appr-key")
            self.assertEqual(ctx.exception.status_code, 403)

    def test_non_ascii_header_is_403_not_a_crash(self):
        with self.assertRaises(HTTPException) as ctx:
            self._call("şifre-é", "appr-key")
        self.assertEqual(ctx.exception.status_code, 403)

    def test_decision_route_depends_on_approver_key(self):
        route = next(r for r in app.app.routes
                     if getattr(r, "path", "") == "/api/approvals/{approval_id}/decision")
        calls = [d.call for d in route.dependant.dependencies]
        self.assertIn(app.require_approver_key, calls)
        self.assertIn(app.require_api_key, calls)


if __name__ == "__main__":
    unittest.main()
