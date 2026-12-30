import unittest
from main import build_chrome_args, find_free_port


class TestCdpObserve(unittest.TestCase):
    def test_headed_incognito_args(self):
        p = find_free_port()
        self.assertGreater(p, 1024)
        a_headed = build_chrome_args("/usr/bin/google-chrome-stable", p, headed=True, incognito=True, proxy_url="http://127.0.0.1:20801")
        self.assertIn("--incognito", a_headed)
        self.assertNotIn("--headless=new", a_headed)
        self.assertIn("--proxy-server=http://127.0.0.1:20801", a_headed)
