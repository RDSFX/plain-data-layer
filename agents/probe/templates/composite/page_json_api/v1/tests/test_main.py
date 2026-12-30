import json, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit
from main import probe_page_json_api


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a): return
    def do_GET(self):
        p = parse_qs(urlsplit(self.path).query).get("pageIndex", ["1"])[0]
        posts = [{"PostId": "P1", "Title": "A"}, {"PostId": "P2", "Title": "B"}] if p == "1" else [{"PostId": "P3", "Title": "C"}]
        self.send_response(200); self.end_headers()
        self.wfile.write(json.dumps({"Data": {"Count": 3, "Posts": posts}}).encode("utf-8"))


class TestPageJsonApi(unittest.TestCase):
    def test_two_pages(self):
        srv = HTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            r = probe_page_json_api({
                "list_endpoint": f"http://127.0.0.1:{srv.server_port}/query",
                "page_param": "pageIndex",
                "items_path": "Data.Posts",
                "total_path": "Data.Count",
                "id_field": "PostId",
            })
            self.assertTrue(r["ok"])
            self.assertEqual(r["unique_ids"], ["P1", "P2", "P3"])
        finally:
            srv.shutdown(); srv.server_close()
