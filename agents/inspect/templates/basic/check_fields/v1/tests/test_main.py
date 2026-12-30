import unittest
from main import check_field_rate


class TestCheckFields(unittest.TestCase):
    def test_rates(self):
        self.assertFalse(check_field_rate(1, 3, 0.05)["passed"])
        self.assertTrue(check_field_rate(0, 3, 0.05)["passed"])
        self.assertEqual(check_field_rate(0, 0, 0.05)["status"], "not_applicable")
