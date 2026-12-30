import unittest
from main import classify_response


class TestClassifyResponse(unittest.TestCase):
    def test_signals(self):
        r1 = classify_response(403, '{"message":"请完成人机验证 CAPTCHA"}')
        self.assertEqual(r1["category"], "human_verification")
        self.assertTrue(r1["stop_retry"])
        r2 = classify_response(429, "Too many requests, rate limit exceeded")
        self.assertEqual(r2["category"], "rate_limited")
        self.assertFalse(r2["stop_retry"])
        r3 = classify_response(200, '{"items": []}')
        self.assertEqual(r3["category"], "ok")
