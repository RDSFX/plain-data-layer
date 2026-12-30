import unittest
from main import build_chrome_args, find_free_port


class TestCdpObserve(unittest.TestCase):
    def test_args_and_port(self):
        p = find_free_port()
        self.assertGreater(p, 1024)
        a_headless = build_chrome_args("/usr/bin/chromium", p, headed=False, proxy_url="http://127.0.0.1:20801")
        self.assertIn("--headless=new", a_headless)
        self.assertIn("--proxy-server=http://127.0.0.1:20801", a_headless)
        a_headed = build_chrome_args("/usr/bin/chromium", p, headed=True)
        self.assertNotIn("--headless=new", a_headed)
