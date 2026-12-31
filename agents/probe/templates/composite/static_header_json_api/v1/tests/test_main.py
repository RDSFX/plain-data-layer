import unittest, importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location("m", Path(__file__).resolve().parents[1] / "main.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
class T(unittest.TestCase):
    def test_build(self):
        cfg = mod.build_site_config(base_url="https://api.example.com/", page_endpoint="/list", request_headers={"x-app-id": "abc"})
        self.assertEqual(cfg["base_url"], "https://api.example.com")
        self.assertEqual(cfg["request_headers"]["x-app-id"], "abc")
    def test_invalid(self):
        with self.assertRaises(ValueError):
            mod.build_site_config(base_url="", page_endpoint="")
if __name__ == "__main__": unittest.main()
