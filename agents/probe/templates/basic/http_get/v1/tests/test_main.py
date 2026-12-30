import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
from main import http_get


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def do_GET(self):
        if self.path == "/ok":
            self.send_response(200); self.send_header("Content-Type", "text/plain"); self.end_headers()
            self.wfile.write("你好".encode("utf-8"))
        else:
            self.send_response(404); self.end_headers(); self.wfile.write(b"missing")


class TestHttpGet(unittest.TestCase):
    def test_ok_and_404(self):
        srv = HTTPServer(("127.0.0.1", 0), _H)
        t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
        try:
            r1 = http_get(f"http://127.0.0.1:{srv.server_port}/ok")
            self.assertEqual(r1["status"], 200)
            self.assertEqual(r1["text"], "你好")
            r2 = http_get(f"http://127.0.0.1:{srv.server_port}/bad")
            self.assertEqual(r2["status"], 404)
        finally:
            srv.shutdown(); srv.server_close()
