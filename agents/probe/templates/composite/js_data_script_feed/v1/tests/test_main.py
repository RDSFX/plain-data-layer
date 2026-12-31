import unittest, importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location("m", Path(__file__).resolve().parents[1] / "main.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
class T(unittest.TestCase):
    def test_build(self):
        cfg = mod.build_site_config(base_url="https://www.example.com", page_endpoint="/flash_newest.js")
        self.assertEqual(cfg["items_path"], "items")
        self.assertEqual(cfg["pagination"]["pages"], [1])
if __name__ == "__main__": unittest.main()
