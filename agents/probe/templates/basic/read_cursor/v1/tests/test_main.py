import unittest
from main import read_cursor


class TestReadCursor(unittest.TestCase):
    def test_normal(self):
        r = read_cursor({"has_next": True, "next": "c1"})
        self.assertTrue(r["has_next"]); self.assertEqual(r["cursor"], "c1"); self.assertFalse(r["missing_cursor"])

    def test_last_page(self):
        r = read_cursor({"has_next": False, "next": None})
        self.assertFalse(r["has_next"]); self.assertIsNone(r["cursor"]); self.assertFalse(r["missing_cursor"])

    def test_missing_cursor_when_has_next(self):
        r = read_cursor({"has_next": True, "next": None})
        self.assertTrue(r["missing_cursor"])
