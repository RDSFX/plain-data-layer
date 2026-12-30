import unittest
from main import run_task


class TestRunTask(unittest.TestCase):
    def test_callable(self):
        self.assertTrue(callable(run_task))
