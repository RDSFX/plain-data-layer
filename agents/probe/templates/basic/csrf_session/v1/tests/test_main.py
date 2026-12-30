import json, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from main import create_csrf_session


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0")); self.rfile.read(n)
        self.send_response(200)
        self.send_header("Set-Cookie", "atsx-csrf=abc; Path=/")
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"code": 0, "data": {"token": "tok_xyz"}}).encode("utf-8"))


class TestCsrfSession(unittest.TestCase):
    def test_handshake(self):
        srv = HTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            s = create_csrf_session(f"http://127.0.0.1:{srv.server_port}/csrf", {"portal_entrance": 1})
            self.assertEqual(s["token"], "tok_xyz")
            self.assertGreaterEqual(s["cookie_count"], 1)
        finally:
            srv.shutdown(); srv.server_close()
