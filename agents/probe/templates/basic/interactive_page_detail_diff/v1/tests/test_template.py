"""Unit tests for probe/basic/interactive_page_detail_diff/v1."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from main import build_detail_config_from_capture, diff_page_requests


class TestInteractivePageDetailDiff(unittest.TestCase):
    def test_diff_page_requests(self) -> None:
        p_meta = diff_page_requests(
            {"url": "https://a.example/api/jobs", "method": "POST", "post_data": json.dumps({"PageIndex": 0, "PageSize": 20})},
            {"url": "https://a.example/api/jobs", "method": "POST", "post_data": json.dumps({"PageIndex": 1, "PageSize": 20})},
        )
        self.assertIsNotNone(p_meta)
        self.assertEqual(p_meta["kind"], "body_page")
        self.assertEqual(p_meta["param"], "PageIndex")
        self.assertEqual(p_meta["page_base"], 0)

        o_meta = diff_page_requests(
            {"url": "https://a.example/api/jobs?offset=0&limit=15", "method": "GET"},
            {"url": "https://a.example/api/jobs?offset=15&limit=15", "method": "GET"},
        )
        self.assertIsNotNone(o_meta)
        self.assertEqual(o_meta["kind"], "query_offset")
        self.assertEqual(o_meta["step"], 15)

        self.assertIsNone(
            diff_page_requests({"url": "https://a.example/a", "method": "GET"}, {"url": "https://a.example/b", "method": "GET"})
        )

    def test_build_detail_config(self) -> None:
        d1 = build_detail_config_from_capture({"url": "https://a.example/api/detail?postId=J998&lang=zh", "method": "GET"}, "J998")
        self.assertIsNotNone(d1)
        self.assertEqual(d1["detail_endpoint"], "/api/detail?postId={id}&lang=zh")

        d2 = build_detail_config_from_capture(
            {"url": "https://a.example/api/detail", "method": "POST", "post_data": json.dumps({"jobId": "J998", "site": 1})},
            "J998",
        )
        self.assertIsNotNone(d2)
        self.assertEqual(d2["detail_body_template"]["jobId"], "{id}")


if __name__ == "__main__":
    unittest.main()
