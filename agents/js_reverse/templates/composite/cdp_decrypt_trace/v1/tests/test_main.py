import unittest
from main import parse_stack_caller


class TestCdpDecryptTrace(unittest.TestCase):
    def test_parse_stack_caller(self):
        st = "Error\n    at JSON.parse (<anonymous>:10:15)\n    at Object.decrypt (https://cdn.example.com/app.abc.js:1:42891)"
        c = parse_stack_caller(st)
        self.assertEqual(c["script_url"], "https://cdn.example.com/app.abc.js")
        self.assertEqual(c["line"], 1)
        self.assertEqual(c["column"], 42891)


if __name__ == "__main__":
    unittest.main()
