import base64
import unittest
from main import fingerprint_ciphertext


class TestCipherFingerprint(unittest.TestCase):
    def test_base64_aes_aligned(self):
        c = base64.b64encode(b"A" * 32).decode("ascii")
        r = fingerprint_ciphertext(
            c,
            "CryptoJS.AES.decrypt(x, key, {mode: CryptoJS.mode.CBC, padding: CryptoJS.pad.Pkcs7})",
        )
        self.assertEqual(r["encoding"], "base64")
        self.assertEqual(r["decoded_bytes"], 32)
        self.assertTrue(r["aes_block_aligned"])
        self.assertIn("CryptoJS", r["js_crypto_signals"])
        self.assertIn("AES", r["js_crypto_signals"])


if __name__ == "__main__":
    unittest.main()
