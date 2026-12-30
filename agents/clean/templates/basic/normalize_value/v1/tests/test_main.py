import unittest
from main import normalize_value


class TestNormalizeValue(unittest.TestCase):
    def test_types(self):
        self.assertEqual(normalize_value("北京", "string[]"), (True, ["北京"], None))
        self.assertEqual(normalize_value(0, "int"), (True, 0, None))
        self.assertEqual(normalize_value(False, "bool"), (True, False, None))
