import unittest
from main import MOKA_OBSERVER_INIT_SCRIPT, extract_mokahr_batches


class TestMokaHrSpa(unittest.TestCase):
    def test_extract_and_dup(self):
        self.assertIn("__MOKA_LIST_BATCHES__", MOKA_OBSERVER_INIT_SCRIPT)
        ok = extract_mokahr_batches([
            {"total": 3, "jobs": [{"id": "M1"}, {"id": "M2"}]},
            {"total": 3, "jobs": [{"id": "M3"}]},
        ])
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["unique_ids"], ["M1", "M2", "M3"])
        self.assertEqual(ok["runtime_level"], "L3")

        dup = extract_mokahr_batches([
            {"total": 3, "jobs": [{"id": "M1"}, {"id": "M2"}]},
            {"total": 3, "jobs": [{"id": "M1"}, {"id": "M2"}]},
        ])
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["issue"], "duplicate_first_page")
