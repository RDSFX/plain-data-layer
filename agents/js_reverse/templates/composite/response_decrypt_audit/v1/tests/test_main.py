import base64
import unittest
from main import audit_encrypted_response


class TestResponseDecryptAudit(unittest.TestCase):
    def test_audit_finds_static_clues(self):
        c = base64.b64encode(b"X" * 32).decode("ascii")
        js = '(self.webpackChunkX=[]).push([[1],{10:function(){var k=CryptoJS.enc.Utf8.parse("0123456789abcdef");return CryptoJS.AES.decrypt(d,k)}}]);'
        res = audit_encrypted_response(c, js)
        self.assertEqual(res["bundler"], "webpack5")
        self.assertTrue(res["static_clues_found"])
        self.assertIn("__PDL_CRYPTO_LOGS__", res["runtime_hook_js"])


if __name__ == "__main__":
    unittest.main()
