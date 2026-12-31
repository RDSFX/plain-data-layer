import unittest, importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location("m", Path(__file__).resolve().parents[1] / "main.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
class T(unittest.TestCase):
    def test_build(self):
        cfg = mod.build_site_config(base_url="https://api.example.com", page_endpoint="/articles", offset_step=50)
        self.assertEqual(cfg["pagination"]["mode"], "offset_query")
        self.assertEqual(cfg["pagination"]["offset_step"], 50)
if __name__ == "__main__": unittest.main()
