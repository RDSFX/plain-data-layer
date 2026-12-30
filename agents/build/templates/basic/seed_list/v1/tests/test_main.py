import unittest
from main import seed_list


class TestSeedList(unittest.TestCase):
    def test_cursor_and_page(self):
        t1 = seed_list({"pagination": {"mode": "cursor"}}, {"scope": {"mode": "snapshot"}})
        self.assertEqual([t["task_id"] for t in t1], ["L1"])
        t2 = seed_list({"pagination": {"mode": "page", "pages": [1, 2]}}, {"scope": {"mode": "snapshot"}})
        self.assertEqual([t["task_id"] for t in t2], ["P1", "P2"])
