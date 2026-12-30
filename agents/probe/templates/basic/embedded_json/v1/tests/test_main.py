import unittest
from main import embedded_json


class TestEmbeddedJson(unittest.TestCase):
    def test_normal(self):
        html = '<html><body><script id="jobs" type="application/json">{"total": 2, "items": [{"id": "J01"}]}</script></body></html>'
        data = embedded_json(html, "script#jobs")
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["items"][0]["id"], "J01")

    def test_missing_block(self):
        with self.assertRaises(ValueError):
            embedded_json("<html><body>no script</body></html>", "script#jobs")

    def test_malformed_json(self):
        html = '<script id="jobs">{not valid json}</script>'
        with self.assertRaises(ValueError):
            embedded_json(html, "script#jobs")
