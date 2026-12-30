import unittest, json
from pathlib import Path
from main import select_dispatch


class TestCompareDispatch(unittest.TestCase):
    def test_rejects_parallelism_4_with_missing_j03(self):
        runs = [
            {"details_parallelism": 1, "complete_ids": ["J01", "J02", "J03"], "seconds": 9},
            {"details_parallelism": 2, "complete_ids": ["J01", "J02", "J03"], "seconds": 6},
            {"details_parallelism": 4, "complete_ids": ["J01", "J02"], "missing_detail": ["J03"], "seconds": 4},
        ]
        res = select_dispatch(runs)
        self.assertEqual(res["selected"]["details_parallelism"], 2)
        ev4 = next(e for e in res["evaluations"] if e["details_parallelism"] == 4)
        self.assertFalse(ev4["eligible"])
        self.assertEqual(ev4["missing_detail"], ["J03"])
