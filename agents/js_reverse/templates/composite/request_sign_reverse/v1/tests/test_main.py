import hashlib
import unittest
from main import analyze_signed_request


class TestRequestSignReverse(unittest.TestCase):
    def test_verify_md5_signed_request(self):
        expected = hashlib.md5(b"limit=20&page=1my_secret").hexdigest()
        res = analyze_signed_request(
            method="GET",
            path="/api/jobs",
            headers={"X-Signature": expected, "X-Timestamp": "1735550000"},
            params={"page": 1, "limit": 20},
            js_bundle_source="function sign(p){return CryptoJS.MD5(p)}",
            candidate_secret="my_secret",
        )
        self.assertTrue(res["offline_verified"])
        self.assertEqual(res["matched_recipe"], "md5_sorted_params_plus_secret")


if __name__ == "__main__":
    unittest.main()
