import unittest, importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location("m", Path(__file__).resolve().parents[1] / "main.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
class T(unittest.TestCase):
    def test_rule(self):
        r = mod.build_title_rule()
        self.assertIn("data.vip_title", r["fallback_paths"])
        self.assertEqual(r["derive_title_from"], "data.content")
if __name__ == "__main__": unittest.main()
