import unittest
from main import map_field


class TestMapField(unittest.TestCase):
    def test_map(self):
        self.assertEqual(map_field({"requirement": "熟悉 SQL"}, "requirement"), {"found": True, "value": "熟悉 SQL"})
        self.assertFalse(map_field({"requirement": "熟悉 SQL"}, "qualifications")["found"])
