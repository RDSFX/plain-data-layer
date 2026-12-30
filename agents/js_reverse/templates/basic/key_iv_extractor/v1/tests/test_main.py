import unittest
from main import extract_key_iv_candidates


class TestKeyIvExtractor(unittest.TestCase):
    def test_extract_utf8_hex_and_iv(self):
        snippet = """
        const aesKey = CryptoJS.enc.Utf8.parse("1234567890abcdef");
        const iv = "fedcba0987654321";
        const k2 = CryptoJS.enc.Hex.parse("00112233445566778899aabbccddeeff");
        """
        res = extract_key_iv_candidates(snippet)
        self.assertTrue(res["has_16b_aligned_secret"])
        vals = {c["value"] for c in res["candidates"]}
        self.assertIn("1234567890abcdef", vals)
        self.assertIn("fedcba0987654321", vals)
        self.assertIn("00112233445566778899aabbccddeeff", vals)


if __name__ == "__main__":
    unittest.main()
