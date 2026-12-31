import unittest, importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location("m", Path(__file__).resolve().parents[1] / "main.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
class T(unittest.TestCase):
    def test_build(self):
        cfg = mod.build_site_config(base_url="https://api.example.com", page_endpoint="/flash?c=1")
        self.assertEqual(cfg["pagination"]["mode"], "item_cursor")
        self.assertEqual(cfg["pagination"]["cursor_param"], "max_time")
    def test_invalid(self):
        with self.assertRaises(ValueError):
            mod.build_site_config(base_url="https://api.example.com", page_endpoint="", cursor_param="")
if __name__ == "__main__": unittest.main()
