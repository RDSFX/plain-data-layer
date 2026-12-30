import unittest
from main import build_xhr_fetch_hook_js, extract_signature_headers


class TestXhrFetchHook(unittest.TestCase):
    def test_hook_script_and_signature_headers(self):
        js = build_xhr_fetch_hook_js("/api/jobs")
        self.assertIn("XMLHttpRequest.prototype.setRequestHeader", js)
        self.assertIn("/api/jobs", js)
        sig = extract_signature_headers({
            "Content-Type": "application/json",
            "X-Signature": "deadbeef1234",
            "X-Timestamp": "1735550000",
            "X-Nonce": "abc999",
            "User-Agent": "Mozilla/5.0",
        })
        self.assertEqual(sorted(sig.keys()), ["X-Nonce", "X-Signature", "X-Timestamp"])


if __name__ == "__main__":
    unittest.main()
