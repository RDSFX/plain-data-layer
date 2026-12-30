"""Unit tests for probe/composite/csrf_auto_downgrade/v1."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import build_csrf_candidates


class TestCsrfAutoDowngrade(unittest.TestCase):
    def test_observed_endpoint_and_cookie_priority(self) -> None:
        cands = build_csrf_candidates(
            "https://talent.alibaba.com/off-campus/position-list",
            csrf_hints={
                "endpoints": [{"endpoint": "/api/auth/v1/csrf/token", "method": "GET", "token_path": "data"}],
                "cookies": ["XSRF-TOKEN"],
            },
            list_req_headers={"X-CSRF": "abc"},
        )
        self.assertEqual(cands[0]["endpoint"], "/api/auth/v1/csrf/token")
        self.assertEqual(cands[0]["header_name"], "X-CSRF")
        self.assertTrue(any(c.get("cookie_name") == "XSRF-TOKEN" and c.get("query_param") == "_csrf" for c in cands))

    def test_empty_hints_fallback(self) -> None:
        fallback = build_csrf_candidates("https://jobs.example.com/")
        self.assertGreaterEqual(len(fallback), 3)


if __name__ == "__main__":
    unittest.main()
