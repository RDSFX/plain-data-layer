import json, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from main import probe_feishu_hire


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        if self.path == "/csrf":
            self.send_response(200); self.send_header("Set-Cookie", "sid=1; Path=/"); self.end_headers()
            self.wfile.write(json.dumps({"code": 0, "data": {"token": "t123"}}).encode("utf-8"))
        else:
            assert self.headers.get("x-csrf-token") == "t123"
            off = body["offset"]
            rows = [{"id": "F1"}, {"id": "F2"}] if off == 0 else [{"id": "F3"}]
            self.send_response(200); self.end_headers()
            self.wfile.write(json.dumps({"code": 0, "data": {"count": 3, "job_post_list": rows}}).encode("utf-8"))


class TestFeishu(unittest.TestCase):
    def test_feishu_probe(self):
        srv = HTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            r = probe_feishu_hire({
                "csrf_endpoint": f"http://127.0.0.1:{srv.server_port}/csrf",
                "list_endpoint": f"http://127.0.0.1:{srv.server_port}/list",
                "limit": 2,
            })
            self.assertTrue(r["ok"])
            self.assertEqual(r["runtime_level"], "L1")
            self.assertEqual(r["unique_ids"], ["F1", "F2", "F3"])
        finally:
            srv.shutdown(); srv.server_close()
