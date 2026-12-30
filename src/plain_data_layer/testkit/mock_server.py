"""Local HTTP mock server serving fixtures/jobs and fixtures/news plus A05-A20 fault variants."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit


DEFAULT_FIXTURES_ROOT = (
    Path(__file__).resolve().parents[3]
    / "docs"
    / "design"
    / "Agent协作采集_B阶段开发交接包_v0.5"
    / "fixtures"
)


class FixtureMockServer:
    """Thread-safe HTTP mock server for recruitment jobs & news fixtures."""

    def __init__(self, fixtures_root: str | Path | None = None, host: str = "127.0.0.1", port: int = 0) -> None:
        self.fixtures_root = Path(fixtures_root) if fixtures_root else DEFAULT_FIXTURES_ROOT
        self.jobs_dir = self.fixtures_root / "jobs"
        self.news_dir = self.fixtures_root / "news"

        self.jobs_raw = {
            "L1.html": (self.jobs_dir / "raw" / "L1.html").read_text(encoding="utf-8"),
            "L2.json": (self.jobs_dir / "raw" / "L2.json").read_text(encoding="utf-8"),
            "D01.json": (self.jobs_dir / "raw" / "D01.json").read_text(encoding="utf-8"),
            "D02.json": (self.jobs_dir / "raw" / "D02.json").read_text(encoding="utf-8"),
            "D03.json": (self.jobs_dir / "raw" / "D03.json").read_text(encoding="utf-8"),
        }
        self.news_batches = {
            b["batch"]: b for b in json.loads((self.news_dir / "responses.json").read_text(encoding="utf-8"))
        }

        self._lock = threading.Lock()
        self.variant: str = "normal"
        self.news_batch: str = "N01"
        self.attempt_counters: dict[str, int] = {}
        self.official_request_count: int = 0
        self.probe_request_count: int = 0
        self.request_log: list[dict[str, Any]] = []

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: str, content_type: str = "application/json; charset=utf-8") -> None:
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                payload = json.loads(raw) if raw.strip() else {}
                parsed = urlsplit(self.path)
                if parsed.path == "/__reset":
                    parent.reset()
                    self._send(200, json.dumps({"ok": True}))
                    return
                if parsed.path == "/__config":
                    with parent._lock:
                        if "variant" in payload:
                            parent.variant = str(payload["variant"])
                        if "news_batch" in payload:
                            parent.news_batch = str(payload["news_batch"])
                        if payload.get("reset", True):
                            parent.attempt_counters.clear()
                    self._send(200, json.dumps({"ok": True, "variant": parent.variant, "news_batch": parent.news_batch}))
                    return
                self._send(404, json.dumps({"error": "not found"}))

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                qs = parse_qs(parsed.query)
                path = parsed.path

                if path == "/__stats":
                    with parent._lock:
                        self._send(
                            200,
                            json.dumps(
                                {
                                    "official_requests": parent.official_request_count,
                                    "probe_requests": parent.probe_request_count,
                                    "variant": parent.variant,
                                    "news_batch": parent.news_batch,
                                    "attempt_counters": dict(parent.attempt_counters),
                                }
                            ),
                        )
                    return

                # Probe-only false pagination endpoint (never counted in official requests)
                if path == "/api/list" and "page" in qs and "cursor" not in qs:
                    with parent._lock:
                        parent.probe_request_count += 1
                    self._send(200, parent.jobs_raw["L1.html"], "text/html; charset=utf-8")
                    return

                with parent._lock:
                    parent.official_request_count += 1
                    parent.request_log.append({"path": self.path, "variant": parent.variant})
                    variant = parent.variant
                    news_batch_id = parent.news_batch

                # Independent page-number endpoint for A05 page-mode test
                if path == "/api/pages":
                    page = qs.get("page", ["1"])[0]
                    if page == "1":
                        body = json.dumps(
                            {
                                "total": 3,
                                "items": [
                                    {"id": "J01", "name": "数据工程师", "city": "上海"},
                                    {"id": "J02", "name": "数据分析师", "city": "北京"},
                                ],
                                "has_next": True,
                            },
                            ensure_ascii=False,
                        )
                        self._send(200, body)
                        return
                    if page == "2":
                        self._send(200, parent.jobs_raw["L2.json"])
                        return
                    self._send(200, json.dumps({"total": 3, "items": [], "has_next": False}))
                    return

                # Jobs Site 2 (A15 composite reuse: different HTML selector & field paths, same cursor pattern)
                if path == "/site2/open":
                    html = (
                        '<!doctype html><html><head><meta charset="utf-8"></head><body>'
                        '<script id="positions" type="application/json">'
                        + json.dumps(
                            {
                                "meta": {"count": 3},
                                "data": {
                                    "records": [
                                        {"code": "S01", "job_name": "后端工程师", "loc": "杭州"},
                                        {"code": "S02", "job_name": "算法工程师", "loc": "上海"},
                                    ],
                                    "more": True,
                                    "next_token": "tok_2",
                                },
                            },
                            ensure_ascii=False,
                        )
                        + "</script></body></html>"
                    )
                    self._send(200, html, "text/html; charset=utf-8")
                    return

                if path == "/site2/api/list":
                    tok = qs.get("token", [""])[0]
                    if tok == "tok_2":
                        if variant == "A15_site2_dup":
                            # Duplicate first-page records!
                            payload = {
                                "meta": {"count": 3},
                                "data": {
                                    "records": [
                                        {"code": "S01", "job_name": "后端工程师", "loc": "杭州"},
                                        {"code": "S02", "job_name": "算法工程师", "loc": "上海"},
                                    ],
                                    "more": False,
                                    "next_token": None,
                                },
                            }
                        else:
                            payload = {
                                "meta": {"count": 3},
                                "data": {
                                    "records": [
                                        {"code": "S02", "job_name": "算法工程师", "loc": "上海"},
                                        {"code": "S03", "job_name": "数据架构师", "loc": "北京"},
                                    ],
                                    "more": False,
                                    "next_token": None,
                                },
                            }
                        self._send(200, json.dumps(payload, ensure_ascii=False))
                        return
                    self._send(404, json.dumps({"error": "invalid token"}))
                    return

                # Jobs Site 1 (canonical fixture)
                if path == "/open":
                    self._send(200, parent.jobs_raw["L1.html"], "text/html; charset=utf-8")
                    return

                if path == "/api/list":
                    cursor = qs.get("cursor", [""])[0]
                    if cursor == "c1":
                        if variant == "A05_dup_cursor":
                            l2 = json.loads(parent.jobs_raw["L2.json"])
                            l2["has_next"] = True
                            l2["next"] = "c1"
                            self._send(200, json.dumps(l2, ensure_ascii=False))
                            return
                        self._send(200, parent.jobs_raw["L2.json"])
                        return
                    self._send(404, json.dumps({"error": f"unknown cursor {cursor}"}))
                    return

                if path.startswith("/api/detail/"):
                    job_id = path.rsplit("/", 1)[-1]
                    if variant == "A14_headed_detail":
                        if self.headers.get("X-Browser-Mode") != "headed_cdp":
                            self._send(403, json.dumps({"error": "headed CDP interaction required"}))
                            return
                    if job_id == "J01":
                        self._send(200, parent.jobs_raw["D01.json"])
                        return
                    if job_id == "J02":
                        with parent._lock:
                            cnt = parent.attempt_counters.get("D02", 0) + 1
                            parent.attempt_counters["D02"] = cnt
                        if cnt == 1:
                            # First attempt times out (HTTP 504 -> collector maps to TimeoutError)
                            self._send(504, json.dumps({"error": "timeout"}))
                            return
                        if variant == "A11_empty_req":
                            d2 = json.loads(parent.jobs_raw["D02.json"])
                            d2["requirement"] = ""
                            self._send(200, json.dumps(d2, ensure_ascii=False))
                            return
                        self._send(200, parent.jobs_raw["D02.json"])
                        return
                    if job_id == "J03":
                        if variant == "A06_drop_j03":
                            self._send(503, json.dumps({"error": "rate_limited_concurrency_4"}))
                            return
                        self._send(200, parent.jobs_raw["D03.json"])
                        return
                    self._send(404, json.dumps({"error": f"unknown job {job_id}"}))
                    return

                # News endpoints (N01, N02, N03)
                if path == "/latest":
                    batch = parent.news_batches[news_batch_id]
                    first = dict(batch["first"])
                    http_code = int(first.pop("http", 200))
                    self._send(http_code, json.dumps(first, ensure_ascii=False))
                    return

                if path == "/api/news":
                    cursor = qs.get("cursor", [""])[0]
                    batch = parent.news_batches[news_batch_id]
                    sec = batch["second"]
                    if cursor == sec["input_cursor"]:
                        with parent._lock:
                            key = f"news:{news_batch_id}:{cursor}"
                            idx = parent.attempt_counters.get(key, 0)
                            parent.attempt_counters[key] = idx + 1
                        atts = sec["attempts"]
                        chosen = dict(atts[min(idx, len(atts) - 1)])
                        http_code = int(chosen.pop("http", 200))
                        self._send(http_code, json.dumps(chosen, ensure_ascii=False))
                        return
                    self._send(404, json.dumps({"error": f"unknown news cursor {cursor}"}))
                    return

                self._send(404, json.dumps({"error": f"unknown path {path}"}))

        self._server = ThreadingHTTPServer((host, port), Handler)
        self.host, self.port = self._server.server_address
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> str:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def reset(self) -> None:
        with self._lock:
            self.attempt_counters.clear()

    def reset_all(self) -> None:
        with self._lock:
            self.attempt_counters.clear()
            self.official_request_count = 0
            self.probe_request_count = 0
            self.request_log.clear()

    def set_variant(self, variant: str) -> None:
        with self._lock:
            self.variant = variant
            self.attempt_counters.clear()

    def set_news_batch(self, batch: str) -> None:
        with self._lock:
            self.news_batch = batch
            self.attempt_counters.clear()

    def __enter__(self) -> "FixtureMockServer":
        self.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.stop()
