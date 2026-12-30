import unittest
from main import compare_keys


class TestCompareKeys(unittest.TestCase):
    def test_missing_and_extra(self):
        r1 = compare_keys(["J01", "J02", "J03"], ["J01", "J02"])
        self.assertEqual(r1["missing"], ["J03"]); self.assertEqual(r1["required_denominator"], 3)
        r2 = compare_keys(["J01", "J02", "J03"], ["J01", "J02", "J04"])
        self.assertEqual(r2["missing"], ["J03"]); self.assertEqual(r2["extra"], ["J04"])
