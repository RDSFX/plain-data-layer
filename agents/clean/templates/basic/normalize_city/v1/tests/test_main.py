import unittest
from main import normalize_city, normalize_cities


class TestNormalizeCity(unittest.TestCase):
    def test_mappings(self):
        self.assertEqual(normalize_city("广东省·深圳市"), "深圳市")
        self.assertEqual(normalize_city("南山区"), "深圳市")
        self.assertEqual(normalize_city("上海"), "上海市")
        self.assertEqual(normalize_city("法兰克福"), "法兰克福")
        self.assertEqual(normalize_city(""), "未知")
        self.assertEqual(normalize_cities(["上海", "浦东新区", "北京"]), (["上海市", "北京市"], "上海市"))
