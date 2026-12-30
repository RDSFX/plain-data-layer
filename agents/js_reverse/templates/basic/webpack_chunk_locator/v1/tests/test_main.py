import unittest
from main import detect_bundler, locate_crypto_snippets


class TestWebpackChunkLocator(unittest.TestCase):
    def test_webpack5_and_crypto_hit(self):
        js = (
            '(self.webpackChunkApp=self.webpackChunkApp||[]).push([[12],{'
            '9841:function(e,t,n){var r=n(201);function decryptResponse(c){return CryptoJS.AES.decrypt(c,k)}},'
            '201:function(){}}]);'
        )
        self.assertEqual(detect_bundler(js), "webpack5")
        res = locate_crypto_snippets(js)
        self.assertGreaterEqual(res["hit_count"], 2)
        self.assertEqual(res["hits"][0]["module_hint"], "9841")


if __name__ == "__main__":
    unittest.main()
