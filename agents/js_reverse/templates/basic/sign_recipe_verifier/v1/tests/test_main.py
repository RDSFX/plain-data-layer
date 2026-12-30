import unittest
from main import compute_recipe, verify_signature_offline


class TestSignRecipeVerifier(unittest.TestCase):
    def test_hmac_and_md5_match(self):
        sig1 = compute_recipe(
            "md5_sorted_params_plus_secret",
            params={"page": 1, "limit": 20},
            secret="s3cr3t",
        )
        r1 = verify_signature_offline(sig1, params={"limit": 20, "page": 1}, secret="s3cr3t")
        self.assertTrue(r1["matched"])
        self.assertEqual(r1["recipe"], "md5_sorted_params_plus_secret")

        sig2 = compute_recipe(
            "hmac_sha256_hex_canonical",
            method="POST",
            path="/api/jobs",
            body='{"page":1}',
            timestamp="1735550000",
            nonce="n1",
            secret="k99",
        )
        r2 = verify_signature_offline(
            sig2,
            method="POST",
            path="/api/jobs",
            body='{"page":1}',
            timestamp="1735550000",
            nonce="n1",
            secret="k99",
        )
        self.assertTrue(r2["matched"])
        self.assertEqual(r2["recipe"], "hmac_sha256_hex_canonical")

        r3 = verify_signature_offline("not-a-real-sig", params={"page": 1}, secret="k99")
        self.assertFalse(r3["matched"])


if __name__ == "__main__":
    unittest.main()
