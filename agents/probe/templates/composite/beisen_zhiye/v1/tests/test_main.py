import json, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from main import probe_beisen


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        idx = body["PageIndex"]
        rows = [{"Id": "1"}, {"Id": "2"}] if idx == 0 else [{"Id": "3"}]
        self.send_response(200); self.end_headers()
        self.wfile.write(json.dumps({"Code": 200, "Count": 3, "Data": rows}).encode("utf-8"))


class TestBeisen(unittest.TestCase):
    def test_two_pages(self):
        srv = HTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            r = probe_beisen({"list_endpoint": f"http://127.0.0.1:{srv.server_port}/api/Jobad/GetJobAdPageList", "page_size": 2})
            self.assertTrue(r["ok"])
            self.assertEqual(r["unique_ids"], ["1", "2", "3"])
            self.assertEqual(r["declared_total"], 3)
        finally:
            srv.shutdown(); srv.server_close()
