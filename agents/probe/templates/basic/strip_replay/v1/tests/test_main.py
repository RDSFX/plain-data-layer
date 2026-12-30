import json, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from main import strip_replay


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def do_GET(self):
        if self.headers.get("X-Need") == "1":
            out = json.dumps({"items": [{"id": "1", "title": "高级算法工程师"}]}).encode("utf-8")
            self.send_response(200); self.end_headers(); self.wfile.write(out)
        else:
            self.send_response(403); self.end_headers(); self.wfile.write(b"denied")


class TestStripReplay(unittest.TestCase):
    def test_downgrade_to_headers(self):
        srv = HTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            r = strip_replay(
                method="GET",
                url=f"http://127.0.0.1:{srv.server_port}/jobs",
                sample_text="高级算法工程师",
                captured_headers={"X-Need": "1"},
            )
            self.assertEqual(r["recommended_tier"], "L0_with_headers")
        finally:
            srv.shutdown(); srv.server_close()
