import unittest, tempfile
from pathlib import Path
from main import save_response


class TestSaveResponse(unittest.TestCase):
    def test_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            rel = save_response(tmp, "L1_a1.html", "<html>测试</html>")
            self.assertEqual(rel, "raw/L1_a1.html")
            self.assertEqual((Path(tmp) / "L1_a1.html").read_text(encoding="utf-8"), "<html>测试</html>")
