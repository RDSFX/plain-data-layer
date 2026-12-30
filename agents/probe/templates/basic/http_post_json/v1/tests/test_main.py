import json, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from main import http_post_json


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        out = json.dumps({"ok": True, "echo": body}).encode("utf-8")
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(out)


class TestHttpPostJson(unittest.TestCase):
    def test_post(self):
        srv = HTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            r = http_post_json(f"http://127.0.0.1:{srv.server_port}/api", {"page": 1})
            self.assertEqual(r["status"], 200)
            self.assertEqual(r["json"]["echo"]["page"], 1)
        finally:
            srv.shutdown(); srv.server_close()
