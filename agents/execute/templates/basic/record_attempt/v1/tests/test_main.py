import unittest, tempfile
from pathlib import Path
from plain_data_layer.runner.utils import read_jsonl
from main import record_attempt


class TestRecordAttempt(unittest.TestCase):
    def test_redacts_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "attempts.jsonl"
            record_attempt(f, {"attempt_id": "D02:attempt1", "url": "https://x.test/a?api_key=secret123&id=J02"})
            rows = read_jsonl(f)
            self.assertNotIn("secret123", rows[0]["url"])
