import unittest
from plain_data_layer.runner.collect import TaskLedger
from main import register_detail


class TestDetailTask(unittest.TestCase):
    def test_multi_parent(self):
        led = TaskLedger()
        t1, n1 = register_detail(led, "J02", "L1", "L1:row2")
        t2, n2 = register_detail(led, "J02", "L2", "L2:row1")
        self.assertTrue(n1); self.assertFalse(n2)
        self.assertEqual(t2["parents"], ["L1", "L2"])
