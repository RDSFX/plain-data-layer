import unittest
from main import next_cursor_task


class TestNextCursor(unittest.TestCase):
    def test_normal_and_dup(self):
        seen = set()
        r1 = next_cursor_task(1, True, "c1", seen)
        self.assertEqual(r1["next_task"]["task_id"], "L2")
        r2 = next_cursor_task(2, True, "c1", seen)
        self.assertEqual(r2["error"], "duplicate_cursor")
