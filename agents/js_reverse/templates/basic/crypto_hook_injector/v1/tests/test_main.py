import unittest
from main import build_crypto_hook_js


class TestCryptoHookInjector(unittest.TestCase):
    def test_contains_expected_hooks(self):
        js = build_crypto_hook_js(max_records=20)
        self.assertIn("__PDL_CRYPTO_LOGS__", js)
        self.assertIn("CryptoJS.AES", js)
        self.assertIn("TextDecoder.prototype.decode", js)
        self.assertIn("< 20", js)


if __name__ == "__main__":
    unittest.main()
