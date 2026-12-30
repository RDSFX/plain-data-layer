"""Add reusable probe templates extracted from docs/example/0-collect (Beisen, Feishu, JSON page API, strip_replay)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.templates import TemplateLibrary
from plain_data_layer.runner.utils import utc_now_iso, write_json

EXTRA_PROBE_TEMPLATES: list[dict] = [
    {
        "role": "probe",
        "kind": "basic",
        "name": "http_post_json",
        "version": "v1",
        "readme": (
            "# http_post_json (v1)\n\n"
            "发送普通 HTTP POST JSON 请求（L0），返回状态码、响应头与解析后的 JSON（适用于北森/飞书/通用 JSON 接口）。\n\n"
            "- 输入：`url`, `payload`, `headers`, `timeout_sec`\n"
            "- 输出：`{'status': int, 'text': str, 'json': Any | None}`\n"
        ),
        "main": '''from __future__ import annotations
import json
import urllib.error
import urllib.request
from typing import Any


def http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    hdrs = {"Accept": "application/json", "Content-Type": "application/json", **(headers or {})}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            return {"status": getattr(resp, "status", 200), "text": text, "json": parsed}
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return {"status": exc.code, "text": text, "json": None}
''',
        "test": '''import json, threading, unittest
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
''',
    },
    {
        "role": "probe",
        "kind": "basic",
        "name": "strip_replay",
        "version": "v1",
        "readme": (
            "# strip_replay (v1)\n\n"
            "三级 HTTP 剥离重放与列表样例命中判定（`bare` → `+headers` → `+cookies`），定位最轻可用运行维度（L0/L1）。\n\n"
            "- 提炼自 `docs/example/0-collect/_probe/probe_evidence.py`\n"
            "- 输入：请求规格与目标样例关键词；输出：最低可行级别与排序漂移检测证据。\n"
        ),
        "main": '''from __future__ import annotations
import json
import urllib.error
import urllib.request
from typing import Any


def sample_in_list(data: Any, sample: str) -> bool:
    if isinstance(data, dict):
        return any(sample_in_list(v, sample) for v in data.values())
    if isinstance(data, list):
        return any(isinstance(it, dict) and sample in json.dumps(it, ensure_ascii=False) for it in data)
    return False


def _send(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float = 15.0) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return getattr(resp, "status", 200), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace") if exc.fp else ""


def strip_replay(
    *,
    method: str,
    url: str,
    sample_text: str,
    captured_headers: dict[str, str] | None = None,
    cookies: str = "",
    post_data: str | None = None,
) -> dict[str, Any]:
    body = post_data.encode("utf-8") if post_data is not None else None
    base_hdrs = {"Content-Type": "application/json"} if body is not None else {}
    non_cookie_hdrs = {k: v for k, v in (captured_headers or {}).items() if k.lower() != "cookie"}
    with_cookie_hdrs = dict(non_cookie_hdrs)
    if cookies:
        with_cookie_hdrs["Cookie"] = cookies

    tiers = [
        ("L0_bare_http", base_hdrs),
        ("L0_with_headers", {**base_hdrs, **non_cookie_hdrs}),
        ("L1_with_cookies", {**base_hdrs, **with_cookie_hdrs}),
    ]
    results = []
    chosen = None
    for name, hdrs in tiers:
        status, text = _send(method, url, hdrs, body)
        matched = False
        if status == 200 and sample_text:
            try:
                matched = sample_in_list(json.loads(text), sample_text)
            except ValueError:
                matched = sample_text in text
        results.append({"tier": name, "status": status, "list_sample_matched": matched})
        if matched and chosen is None:
            chosen = name
            break
    return {"recommended_tier": chosen or "L2_or_higher", "tiers": results}
''',
        "test": '''import json, threading, unittest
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
''',
    },
    {
        "role": "probe",
        "kind": "basic",
        "name": "csrf_session",
        "version": "v1",
        "readme": (
            "# csrf_session (v1)\n\n"
            "L1 带会话 HTTP：执行 CSRF 握手并保留 CookieJar 与 `x-csrf-token`（适用于飞书招聘等站点）。\n\n"
            "- 提炼自 `docs/example/0-collect/_common/feishu_collector.py`\n"
        ),
        "main": '''from __future__ import annotations
import http.cookiejar
import json
import urllib.request
from typing import Any
from plain_data_layer.runner.utils import read_dotted_path


def create_csrf_session(
    csrf_url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    token_path: str = "data.token",
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    hdrs = {"Accept": "application/json", "Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(
        csrf_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=hdrs,
        method="POST",
    )
    with opener.open(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    found, token = read_dotted_path(data, token_path)
    if not found or not token:
        raise ValueError(f"CSRF token not found at '{token_path}'")
    return {"opener": opener, "token": str(token), "cookie_count": len(jar)}
''',
        "test": '''import json, threading, unittest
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
''',
    },
    {
        "role": "probe",
        "kind": "composite",
        "name": "beisen_zhiye",
        "version": "v1",
        "depends_on": ["basic/http_post_json/v1"],
        "readme": (
            "# beisen_zhiye (v1)\n\n"
            "北森招聘（`*.zhiye.com` / `GetJobAdPageList`，如喜茶、迈瑞）L0 两页探测组合模板，校验总数、分页推进与重复首屏。\n\n"
            "- 提炼自 `docs/example/0-collect/_common/beisen_collector.py` 与 `heytea_jobs/spec.yaml`\n"
        ),
        "main": '''from __future__ import annotations
import json
import urllib.request
from typing import Any


def _post(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def probe_beisen(cfg: dict[str, Any]) -> dict[str, Any]:
    url = cfg["list_endpoint"]
    headers = dict(cfg.get("headers") or {})
    tpl = dict(cfg.get("payload_template") or {})
    idx_field = cfg.get("page_index_field", "PageIndex")
    size_field = cfg.get("page_size_field", "PageSize")
    start_idx = int(cfg.get("start_index", 0))
    page_size = int(cfg.get("page_size", 10))

    p1 = dict(tpl, **{idx_field: start_idx, size_field: page_size})
    d1 = _post(url, p1, headers)
    if d1.get("Code") != 200 or not isinstance(d1.get("Data"), list):
        return {"ok": False, "issue": f"page1_invalid_code_{d1.get('Code')}", "ready_for_build": False}
    ids1 = [str(r.get("Id") or r.get("JobAdId") or "") for r in d1["Data"]]
    total = d1.get("Count") if d1.get("Count") is not None else d1.get("Total")

    ids2: list[str] = []
    dup_page = False
    if total is None or total > len(ids1):
        p2 = dict(tpl, **{idx_field: start_idx + 1, size_field: page_size})
        d2 = _post(url, p2, headers)
        if d2.get("Code") != 200 or not isinstance(d2.get("Data"), list):
            return {"ok": False, "issue": "page2_invalid", "ready_for_build": False}
        ids2 = [str(r.get("Id") or r.get("JobAdId") or "") for r in d2["Data"]]
        if ids2 and not [i for i in ids2 if i not in set(ids1)]:
            dup_page = True

    unique_ids = list(dict.fromkeys(ids1 + ids2))
    return {
        "ok": not dup_page,
        "issue": "duplicate_first_page" if dup_page else None,
        "ready_for_build": not dup_page,
        "runtime_level": "L0",
        "declared_total": total,
        "first_ids": ids1,
        "second_ids": ids2,
        "unique_ids": unique_ids,
    }
''',
        "test": '''import json, threading, unittest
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
''',
    },
    {
        "role": "probe",
        "kind": "composite",
        "name": "feishu_hire",
        "version": "v1",
        "depends_on": ["basic/csrf_session/v1", "basic/http_post_json/v1"],
        "readme": (
            "# feishu_hire (v1)\n\n"
            "飞书招聘（`*.jobs.feishu.cn`，如拓竹、延趣游戏）L1 CSRF 会话握手 + `offset/limit` 两页探测组合模板。\n\n"
            "- 提炼自 `docs/example/0-collect/_common/feishu_collector.py` 与 `bambulab_jobs/spec.yaml`\n"
        ),
        "main": '''from __future__ import annotations
import http.cookiejar
import json
import urllib.request
from typing import Any


def probe_feishu_hire(cfg: dict[str, Any]) -> dict[str, Any]:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    base_hdrs = {"Accept": "application/json", "Content-Type": "application/json", **(cfg.get("headers") or {})}

    r1 = urllib.request.Request(
        cfg["csrf_endpoint"],
        data=json.dumps(cfg.get("csrf_payload") or {"portal_entrance": 1}).encode("utf-8"),
        headers=base_hdrs,
        method="POST",
    )
    with opener.open(r1, timeout=15.0) as resp:
        cj = json.loads(resp.read().decode("utf-8", errors="replace"))
    token = (cj.get("data") or {}).get("token")
    if not token:
        return {"ok": False, "issue": "csrf_token_missing", "ready_for_build": False}

    req_hdrs = {**base_hdrs, "x-csrf-token": token}
    limit = int(cfg.get("limit", 10))
    tpl = dict(cfg.get("payload_template") or {})

    def fetch_offset(offset: int) -> dict[str, Any]:
        body = dict(tpl, limit=limit, offset=offset)
        rq = urllib.request.Request(cfg["list_endpoint"], data=json.dumps(body).encode("utf-8"), headers=req_hdrs, method="POST")
        with opener.open(rq, timeout=15.0) as rp:
            return json.loads(rp.read().decode("utf-8", errors="replace"))

    j1 = fetch_offset(0)
    if j1.get("code") != 0:
        return {"ok": False, "issue": f"page1_code_{j1.get('code')}", "ready_for_build": False}
    posts1 = (j1.get("data") or {}).get("job_post_list") or []
    total = (j1.get("data") or {}).get("count")
    ids1 = [str(x.get("id") or "") for x in posts1]

    ids2: list[str] = []
    dup_page = False
    if total is None or total > len(ids1):
        j2 = fetch_offset(limit)
        if j2.get("code") != 0:
            return {"ok": False, "issue": f"page2_code_{j2.get('code')}", "ready_for_build": False}
        posts2 = (j2.get("data") or {}).get("job_post_list") or []
        ids2 = [str(x.get("id") or "") for x in posts2]
        if ids2 and not [i for i in ids2 if i not in set(ids1)]:
            dup_page = True

    return {
        "ok": not dup_page,
        "issue": "duplicate_first_page" if dup_page else None,
        "ready_for_build": not dup_page,
        "runtime_level": "L1",
        "declared_total": total,
        "first_ids": ids1,
        "second_ids": ids2,
        "unique_ids": list(dict.fromkeys(ids1 + ids2)),
    }
''',
        "test": '''import json, threading, unittest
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
''',
    },
    {
        "role": "probe",
        "kind": "composite",
        "name": "page_json_api",
        "version": "v1",
        "depends_on": ["basic/http_get/v1"],
        "readme": (
            "# page_json_api (v1)\n\n"
            "通用 GET JSON 页码分页探测组合模板（适用于小米、腾讯、B 站等公开招聘列表接口），支持独立页码两页复现与重复首屏识别。\n\n"
            "- 提炼自 `docs/example/0-collect/xiaomi_jobs/` 与 `tencent_jobs/`\n"
        ),
        "main": '''from __future__ import annotations
import json
import urllib.request
from typing import Any
from urllib.parse import urlencode
from plain_data_layer.runner.utils import read_dotted_path


def _get_json(url: str, params: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    sep = "&" if "?" in url else "?"
    full = f"{url}{sep}{urlencode(params)}"
    req = urllib.request.Request(full, headers={"Accept": "application/json", **headers}, method="GET")
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def probe_page_json_api(cfg: dict[str, Any]) -> dict[str, Any]:
    url = cfg["list_endpoint"]
    headers = dict(cfg.get("headers") or {})
    q_tpl = dict(cfg.get("query_template") or {})
    page_param = cfg.get("page_param", "pageIndex")
    start_page = int(cfg.get("start_page", 1))
    items_path = cfg.get("items_path", "Data.Posts")
    total_path = cfg.get("total_path", "Data.Count")
    id_field = cfg.get("id_field", "PostId")

    d1 = _get_json(url, {**q_tpl, page_param: start_page}, headers)
    ok1, items1 = read_dotted_path(d1, items_path)
    if not ok1 or not isinstance(items1, list):
        return {"ok": False, "issue": f"page1_missing_{items_path}", "ready_for_build": False}
    _, total = read_dotted_path(d1, total_path)
    ids1 = [str(it.get(id_field) or "") for it in items1 if isinstance(it, dict)]

    ids2: list[str] = []
    dup_page = False
    if total is None or int(total) > len(ids1):
        d2 = _get_json(url, {**q_tpl, page_param: start_page + 1}, headers)
        ok2, items2 = read_dotted_path(d2, items_path)
        if not ok2 or not isinstance(items2, list):
            return {"ok": False, "issue": f"page2_missing_{items_path}", "ready_for_build": False}
        ids2 = [str(it.get(id_field) or "") for it in items2 if isinstance(it, dict)]
        if ids2 and not [i for i in ids2 if i not in set(ids1)]:
            dup_page = True

    return {
        "ok": not dup_page,
        "issue": "duplicate_first_page" if dup_page else None,
        "ready_for_build": not dup_page,
        "runtime_level": "L0",
        "declared_total": int(total) if total is not None else None,
        "first_ids": ids1,
        "second_ids": ids2,
        "unique_ids": list(dict.fromkeys(ids1 + ids2)),
        "sample_item": items1[0] if items1 else None,
    }
''',
        "test": '''import json, threading, unittest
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
''',
    },
]


def main() -> None:
    lib = TemplateLibrary(ROOT)
    for tpl in EXTRA_PROBE_TEMPLATES:
        tdir = ROOT / "agents" / tpl["role"] / "templates" / tpl["kind"] / tpl["name"] / tpl["version"]
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "README.md").write_text(tpl["readme"], encoding="utf-8")
        (tdir / "main.py").write_text(tpl["main"], encoding="utf-8")
        (tdir / "tests").mkdir(exist_ok=True)
        (tdir / "tests" / "test_main.py").write_text(tpl["test"], encoding="utf-8")
        res = lib.run_template_tests(tdir)
        assert res["passed"], f"Failed {tpl['name']}:\n{res['output']}"
        write_json(
            tdir / "meta.json",
            {
                "role": tpl["role"],
                "kind": tpl["kind"],
                "name": tpl["name"],
                "version": tpl["version"],
                "depends_on": tpl.get("depends_on", []),
                "admitted_at": utc_now_iso(),
                "last_test": {"passed": True, "at": utc_now_iso()},
            },
        )
        print(f"  [PASS] {tpl['role']}/{tpl['kind']}/{tpl['name']}/{tpl['version']}")
    idx = lib.rebuild_index("probe")
    print(f"Probe index updated: {len(idx['basic'])} basic, {len(idx['composite'])} composite")


if __name__ == "__main__":
    main()
