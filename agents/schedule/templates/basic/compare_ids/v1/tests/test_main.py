import unittest
from main import compare_ids


class TestCompareIds(unittest.TestCase):
    def test_compare(self):
        self.assertTrue(compare_ids(["J01", "J02", "J03"], ["J03", "J01", "J02"])["eligible"])
        r = compare_ids(["J01", "J02", "J03"], ["J01", "J02"])
        self.assertFalse(r["eligible"])
        self.assertEqual(r["missing_detail"], ["J03"])
