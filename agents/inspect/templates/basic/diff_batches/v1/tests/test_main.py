import unittest
from main import diff_window


class TestDiffBatches(unittest.TestCase):
    def test_window_slide(self):
        d = diff_window(["N4", "N3", "N2", "N1"], ["N5", "N4", "N3", "N2"])
        self.assertEqual(d, {"entered": ["N5"], "slid_out": ["N1"], "confirmed_deleted": []})
