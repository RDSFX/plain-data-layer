"""Bootstrap agents/{role}/system_prompt.md from v0.5 handoff and populate verified initial templates."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.prompts import PromptManager
from plain_data_layer.agents.templates import TemplateLibrary
from plain_data_layer.runner.utils import utc_now_iso, write_json

HANDOFF_AGENTS = ROOT / "docs" / "design" / "Agent协作采集_B阶段开发交接包_v0.5" / "agents"


TEMPLATES: list[dict] = [
    # ==================== PROBE ====================
    {
        "role": "probe",
        "kind": "basic",
        "name": "http_get",
        "version": "v1",
        "readme": (
            "# http_get (v1)\n\n"
            "发送普通 HTTP GET 请求并返回状态码、Content-Type 与 UTF-8 正文（L0 最小依赖）。\n\n"
            "- 输入：`url: str`, `headers: dict | None`, `timeout_sec: float`\n"
            "- 输出：`{'status': int, 'content_type': str, 'text': str}`\n"
            "- 限制：不执行前端 JS；需会话或有头交互时需改用更高级模板。\n"
        ),
        "main": '''from __future__ import annotations
import urllib.error
import urllib.request
from typing import Any


def http_get(url: str, headers: dict[str, str] | None = None, timeout_sec: float = 10.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return {
                "status": getattr(resp, "status", 200),
                "content_type": resp.headers.get("Content-Type", ""),
                "text": resp.read().decode("utf-8", errors="replace"),
            }
    except urllib.error.HTTPError as exc:
        return {
            "status": exc.code,
            "content_type": exc.headers.get("Content-Type", "") if exc.headers else "",
            "text": exc.read().decode("utf-8", errors="replace") if exc.fp else "",
        }
''',
        "test": '''import unittest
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
''',
    },
    {
        "role": "probe",
        "kind": "basic",
        "name": "embedded_json",
        "version": "v1",
        "readme": (
            "# embedded_json (v1)\n\n"
            "从静态 HTML 的指定 `<script id=\"...\">` 块中提取并解析内嵌 JSON 数据。\n\n"
            "- 输入：`html_text: str`, `selector: str`（如 `script#jobs`）\n"
            "- 输出：解析后的 Python dict/list\n"
            "- 失败表现：缺块或 JSON 格式错误时抛出 `ValueError`。\n"
        ),
        "main": '''from __future__ import annotations
from typing import Any
from plain_data_layer.runner.utils import extract_embedded_json


def embedded_json(html_text: str, selector: str) -> Any:
    return extract_embedded_json(html_text, selector)
''',
        "test": '''import unittest
from main import embedded_json


class TestEmbeddedJson(unittest.TestCase):
    def test_normal(self):
        html = '<html><body><script id="jobs" type="application/json">{"total": 2, "items": [{"id": "J01"}]}</script></body></html>'
        data = embedded_json(html, "script#jobs")
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["items"][0]["id"], "J01")

    def test_missing_block(self):
        with self.assertRaises(ValueError):
            embedded_json("<html><body>no script</body></html>", "script#jobs")

    def test_malformed_json(self):
        html = '<script id="jobs">{not valid json}</script>'
        with self.assertRaises(ValueError):
            embedded_json(html, "script#jobs")
''',
    },
    {
        "role": "probe",
        "kind": "basic",
        "name": "read_cursor",
        "version": "v1",
        "readme": (
            "# read_cursor (v1)\n\n"
            "按配置路径读取分页游标与是否还有下一页的判断依据。\n\n"
            "- 输入：`data: dict`, `has_next_path: str`, `next_path: str`\n"
            "- 输出：`{'has_next': bool, 'cursor': str | None, 'missing_cursor': bool}`\n"
        ),
        "main": '''from __future__ import annotations
from typing import Any
from plain_data_layer.runner.utils import read_dotted_path


def read_cursor(data: dict[str, Any], has_next_path: str = "has_next", next_path: str = "next") -> dict[str, Any]:
    found_hn, hn_val = read_dotted_path(data, has_next_path)
    _, cursor = read_dotted_path(data, next_path)
    has_next = bool(hn_val) if found_hn else (cursor is not None and str(cursor).strip() != "")
    missing_cursor = bool(has_next and (cursor is None or str(cursor).strip() == ""))
    return {
        "has_next": has_next,
        "cursor": str(cursor) if (cursor is not None and str(cursor).strip() != "") else None,
        "missing_cursor": missing_cursor,
    }
''',
        "test": '''import unittest
from main import read_cursor


class TestReadCursor(unittest.TestCase):
    def test_normal(self):
        r = read_cursor({"has_next": True, "next": "c1"})
        self.assertTrue(r["has_next"]); self.assertEqual(r["cursor"], "c1"); self.assertFalse(r["missing_cursor"])

    def test_last_page(self):
        r = read_cursor({"has_next": False, "next": None})
        self.assertFalse(r["has_next"]); self.assertIsNone(r["cursor"]); self.assertFalse(r["missing_cursor"])

    def test_missing_cursor_when_has_next(self):
        r = read_cursor({"has_next": True, "next": None})
        self.assertTrue(r["missing_cursor"])
''',
    },
    {
        "role": "probe",
        "kind": "composite",
        "name": "jobs_cursor",
        "version": "v1",
        "depends_on": ["basic/http_get/v1", "basic/embedded_json/v1", "basic/read_cursor/v1"],
        "readme": (
            "# jobs_cursor (v1)\n\n"
            "静态首屏内嵌 JSON 与游标续页探测组合模板，自动验证两页记录、检测重复首屏与缺游标问题（支持 A14/A15）。\n\n"
            "- 输入：`cfg: dict`（含 `start_url`, `selector`, `list_url`, `cursor_param`, `items_path`, `id_field`, `has_next_path`, `next_path`）\n"
            "- 输出：两页样本、唯一 ID、是否检测到重复首屏、可否进入采集开发。\n"
        ),
        "main": '''from __future__ import annotations
import json
from typing import Any
from urllib.parse import urlencode
from plain_data_layer.runner.utils import extract_embedded_json, read_dotted_path
import urllib.request


def _fetch(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return getattr(resp, "status", 200), resp.read().decode("utf-8", errors="replace")


def probe_jobs_cursor(cfg: dict[str, Any]) -> dict[str, Any]:
    headers = cfg.get("headers") or {}
    st1, html1 = _fetch(cfg["start_url"], headers)
    if st1 != 200:
        return {"ok": False, "issue": f"first_page_http_{st1}", "ready_for_build": False}

    first_data = extract_embedded_json(html1, cfg["selector"])
    ok_items1, items1 = read_dotted_path(first_data, cfg.get("items_path", "items"))
    if not ok_items1 or not isinstance(items1, list):
        return {"ok": False, "issue": "first_page_missing_items", "ready_for_build": False}

    id_field = cfg.get("id_field", "id")
    first_ids = [str(x[id_field]) for x in items1 if isinstance(x, dict) and id_field in x]

    found_hn, hn_val = read_dotted_path(first_data, cfg.get("has_next_path", "has_next"))
    _, cursor = read_dotted_path(first_data, cfg.get("next_path", "next"))
    has_next = bool(hn_val) if found_hn else bool(cursor)

    if has_next and not cursor:
        return {
            "ok": False,
            "issue": "missing_cursor",
            "first_ids": first_ids,
            "ready_for_build": False,
        }

    second_ids: list[str] = []
    duplicate_first_page = False
    second_data = None
    if has_next and cursor:
        sep = "&" if "?" in cfg["list_url"] else "?"
        url2 = f"{cfg['list_url']}{sep}{urlencode({cfg.get('cursor_param', 'cursor'): cursor})}"
        st2, body2 = _fetch(url2, headers)
        if st2 != 200:
            return {"ok": False, "issue": f"second_page_http_{st2}", "first_ids": first_ids, "ready_for_build": False}
        second_data = json.loads(body2)
        ok_items2, items2 = read_dotted_path(second_data, cfg.get("items_path", "items"))
        if not ok_items2 or not isinstance(items2, list):
            return {"ok": False, "issue": "second_page_missing_items", "first_ids": first_ids, "ready_for_build": False}
        second_ids = [str(x[id_field]) for x in items2 if isinstance(x, dict) and id_field in x]
        new_ids = [i for i in second_ids if i not in set(first_ids)]
        if second_ids and not new_ids:
            duplicate_first_page = True

    unique_ids = list(dict.fromkeys(first_ids + second_ids))
    return {
        "ok": not duplicate_first_page,
        "issue": "duplicate_first_page" if duplicate_first_page else None,
        "ready_for_build": not duplicate_first_page,
        "runtime_level": "L0",
        "first_ids": first_ids,
        "second_ids": second_ids,
        "unique_ids": unique_ids,
        "cursor": cursor,
        "has_next": has_next,
    }
''',
        "test": '''import unittest
from plain_data_layer.testkit import FixtureMockServer
from main import probe_jobs_cursor


class TestJobsCursor(unittest.TestCase):
    def test_site1_and_site2_reuse(self):
        with FixtureMockServer() as srv:
            r1 = probe_jobs_cursor({
                "start_url": srv.base_url + "/open",
                "selector": "script#jobs",
                "list_url": srv.base_url + "/api/list",
                "cursor_param": "cursor",
                "items_path": "items",
                "id_field": "id",
                "has_next_path": "has_next",
                "next_path": "next",
            })
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["unique_ids"], ["J01", "J02", "J03"])

            # Site 2: different selector & nested paths, same composite template
            r2 = probe_jobs_cursor({
                "start_url": srv.base_url + "/site2/open",
                "selector": "script#positions",
                "list_url": srv.base_url + "/site2/api/list",
                "cursor_param": "token",
                "items_path": "data.records",
                "id_field": "code",
                "has_next_path": "data.more",
                "next_path": "data.next_token",
            })
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["unique_ids"], ["S01", "S02", "S03"])

            # Site 2 duplicate first page detection (A15)
            srv.set_variant("A15_site2_dup")
            r3 = probe_jobs_cursor({
                "start_url": srv.base_url + "/site2/open",
                "selector": "script#positions",
                "list_url": srv.base_url + "/site2/api/list",
                "cursor_param": "token",
                "items_path": "data.records",
                "id_field": "code",
                "has_next_path": "data.more",
                "next_path": "data.next_token",
            })
            self.assertFalse(r3["ok"])
            self.assertEqual(r3["issue"], "duplicate_first_page")
            self.assertFalse(r3["ready_for_build"])
''',
    },
    # ==================== BUILD ====================
    {
        "role": "build",
        "kind": "basic",
        "name": "seed_list",
        "version": "v1",
        "readme": "# seed_list (v1)\n\n生成首批列表任务（游标链仅生成 L1，独立页码生成 P1..Pn）。\n",
        "main": '''from plain_data_layer.runner.collect import seed_tasks


def seed_list(site_cfg, target):
    return seed_tasks(site_cfg, target)
''',
        "test": '''import unittest
from main import seed_list


class TestSeedList(unittest.TestCase):
    def test_cursor_and_page(self):
        t1 = seed_list({"pagination": {"mode": "cursor"}}, {"scope": {"mode": "snapshot"}})
        self.assertEqual([t["task_id"] for t in t1], ["L1"])
        t2 = seed_list({"pagination": {"mode": "page", "pages": [1, 2]}}, {"scope": {"mode": "snapshot"}})
        self.assertEqual([t["task_id"] for t in t2], ["P1", "P2"])
''',
    },
    {
        "role": "build",
        "kind": "basic",
        "name": "next_cursor",
        "version": "v1",
        "readme": "# next_cursor (v1)\n\n依据已校验列表响应生成下一个游标任务，检测重复游标和缺游标。\n",
        "main": '''def next_cursor_task(cur_page: int, has_next: bool, cursor: str | None, visited: set[str]):
    if not has_next:
        return {"next_task": None, "error": None}
    if not cursor:
        return {"next_task": None, "error": "missing_cursor"}
    if cursor in visited:
        return {"next_task": None, "error": "duplicate_cursor"}
    visited.add(cursor)
    return {"next_task": {"task_id": f"L{cur_page + 1}", "input": {"cursor": cursor}}, "error": None}
''',
        "test": '''import unittest
from main import next_cursor_task


class TestNextCursor(unittest.TestCase):
    def test_normal_and_dup(self):
        seen = set()
        r1 = next_cursor_task(1, True, "c1", seen)
        self.assertEqual(r1["next_task"]["task_id"], "L2")
        r2 = next_cursor_task(2, True, "c1", seen)
        self.assertEqual(r2["error"], "duplicate_cursor")
''',
    },
    {
        "role": "build",
        "kind": "basic",
        "name": "detail_task",
        "version": "v1",
        "readme": "# detail_task (v1)\n\n按业务主键去重派生详情任务并保留全部发现父节点。\n",
        "main": '''from plain_data_layer.runner.collect import TaskLedger


def register_detail(ledger: TaskLedger, biz_id: str, parent_id: str, location: str):
    tid = f"D{biz_id[1:]}" if biz_id.startswith("J") and biz_id[1:].isdigit() else f"D_{biz_id}"
    return ledger.register_task(tid, "detail", {"id": biz_id}, parent_id=parent_id, discovery_ref=location)
''',
        "test": '''import unittest
from plain_data_layer.runner.collect import TaskLedger
from main import register_detail


class TestDetailTask(unittest.TestCase):
    def test_multi_parent(self):
        led = TaskLedger()
        t1, n1 = register_detail(led, "J02", "L1", "L1:row2")
        t2, n2 = register_detail(led, "J02", "L2", "L2:row1")
        self.assertTrue(n1); self.assertFalse(n2)
        self.assertEqual(t2["parents"], ["L1", "L2"])
''',
    },
    {
        "role": "build",
        "kind": "composite",
        "name": "list_with_details",
        "version": "v1",
        "depends_on": ["basic/seed_list/v1", "basic/next_cursor/v1", "basic/detail_task/v1"],
        "readme": "# list_with_details (v1)\n\n标准 `seed` / `parse` / `expand` 组合任务生成器（支持幂等展开与多处发现关系，A05/A17）。\n",
        "main": '''from plain_data_layer.runner.collect import TaskLedger, parse_list_response, seed_tasks


def seed(site_cfg, target):
    return seed_tasks(site_cfg, target)


def parse(task, raw_text, site_cfg, http_status=200):
    return parse_list_response(task, raw_text, site_cfg, http_status)


def expand(ledger: TaskLedger, task, attempt_id: str, parsed, site_cfg, target, visited_cursors: set[str]):
    return ledger.expand_list_result(task, attempt_id, parsed, site_cfg, target, visited_cursors)
''',
        "test": '''import unittest
from plain_data_layer.runner.collect import TaskLedger
from main import seed, parse, expand


class TestListWithDetails(unittest.TestCase):
    def test_idempotent_expand_and_multi_parent(self):
        site_cfg = {"first_page_format": "json", "details_required": True, "pagination": {"mode": "cursor"}}
        target = {"source_id": "demo_jobs", "scope": {"mode": "snapshot"}}
        led = TaskLedger()
        l1 = seed(site_cfg, target)[0]
        t_l1, _ = led.register_task("L1", "list", l1["input"], page_index=1)
        p1 = parse(t_l1, '{"total":3,"items":[{"id":"J01"},{"id":"J02"}],"has_next":true,"next":"c1"}', site_cfg)
        visited = set()
        e1 = expand(led, t_l1, "L1:attempt1", p1, site_cfg, target, visited)
        # Replay L1 success event (A17)
        e1_dup = expand(led, t_l1, "L1:attempt1", p1, site_cfg, target, visited)
        self.assertTrue(e1_dup["skipped_duplicate_expand"])
        t_l2 = e1["next_task"]
        p2 = parse(t_l2, '{"total":3,"items":[{"id":"J02"},{"id":"J03"}],"has_next":false,"next":null}', site_cfg)
        expand(led, t_l2, "L2:attempt1", p2, site_cfg, target, visited)
        self.assertEqual(len(led.tasks), 5)
        self.assertEqual(led.tasks["D02"]["parents"], ["L1", "L2"])
''',
    },
    # ==================== SCHEDULE ====================
    {
        "role": "schedule",
        "kind": "basic",
        "name": "trial_run",
        "version": "v1",
        "readme": "# trial_run (v1)\n\n使用同一流程包与固定范围执行单次并发对照试跑并返回指标。\n",
        "main": '''from pathlib import Path
from plain_data_layer.runner import run
from plain_data_layer.runner.utils import read_json


def trial_run(package_dir, config: dict, output_dir):
    res = run(package_dir, config, output_dir, mode="trial")
    q = read_json(Path(res["batch_dir"]) / "quality.json")
    return {
        "run_id": res["run_id"],
        "exit_code": res["exit_code"],
        "duration_ms": res["duration_ms"],
        "ids": q["ids"],
        "missing": q["missing"],
        "failed_tasks": q["failed_tasks"],
        "attempts": q["attempts"],
        "recovered_timeouts": q["recovered_timeouts"],
        "batch_dir": res["batch_dir"],
    }
''',
        "test": '''import unittest, tempfile
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package
from main import trial_run


class TestTrialRun(unittest.TestCase):
    def test_serial_trial(self):
        with FixtureMockServer() as srv, tempfile.TemporaryDirectory() as tmp:
            pkg = f"{tmp}/pkg"
            build_demo_jobs_package(pkg, base_url=srv.base_url)
            r = trial_run(pkg, {"base_url_override": srv.base_url, "details_parallelism": 1, "reset_mock_server": True}, f"{tmp}/out")
            self.assertEqual(r["exit_code"], 0)
            self.assertEqual(sorted(r["ids"]), ["J01", "J02", "J03"])
''',
    },
    {
        "role": "schedule",
        "kind": "basic",
        "name": "compare_ids",
        "version": "v1",
        "readme": "# compare_ids (v1)\n\n比较候选并发方案与串行基线的唯一业务 ID 完整性。\n",
        "main": '''def compare_ids(baseline_ids: list[str], candidate_ids: list[str]) -> dict:
    b_set, c_set = set(baseline_ids), set(candidate_ids)
    missing = sorted(b_set - c_set)
    extra = sorted(c_set - b_set)
    return {"eligible": not missing and not extra, "missing_detail": missing, "extra": extra}
''',
        "test": '''import unittest
from main import compare_ids


class TestCompareIds(unittest.TestCase):
    def test_compare(self):
        self.assertTrue(compare_ids(["J01", "J02", "J03"], ["J03", "J01", "J02"])["eligible"])
        r = compare_ids(["J01", "J02", "J03"], ["J01", "J02"])
        self.assertFalse(r["eligible"])
        self.assertEqual(r["missing_detail"], ["J03"])
''',
    },
    {
        "role": "schedule",
        "kind": "composite",
        "name": "compare_dispatch",
        "version": "v1",
        "depends_on": ["basic/trial_run/v1", "basic/compare_ids/v1"],
        "readme": "# compare_dispatch (v1)\n\n先比较业务完整性（ID/字段/终点），再比较效率；严禁采用任何漏项配置（A06）。\n",
        "main": '''def select_dispatch(trials: list[dict]) -> dict:
    """Select best dispatch from trial results (baseline is details_parallelism==1)."""
    baseline = next((t for t in trials if t.get("details_parallelism") == 1), None)
    if not baseline or baseline.get("exit_code", 0) != 0:
        return {"selected": None, "reason": "Serial baseline failed or missing", "evaluations": []}

    base_ids = set(baseline["complete_ids"])
    evaluations = []
    eligible_candidates = []
    for t in trials:
        cand_ids = set(t.get("complete_ids", []))
        missing = sorted(base_ids - cand_ids)
        extra = sorted(cand_ids - base_ids)
        ok = (t.get("exit_code", 0) == 0) and not missing and not extra and not t.get("missing_detail")
        ev = {
            "details_parallelism": t["details_parallelism"],
            "seconds": t.get("seconds", t.get("duration_ms", 0) / 1000.0),
            "eligible": ok,
            "missing_detail": sorted(set(missing) | set(t.get("missing_detail", []))),
            "extra": extra,
        }
        evaluations.append(ev)
        if ok:
            eligible_candidates.append(ev)

    if not eligible_candidates:
        return {"selected": None, "reason": "No eligible candidate", "evaluations": evaluations}

    # Among strictly complete candidates, choose lowest latency (prefer parallelism > 1 if faster)
    eligible_candidates.sort(key=lambda x: (x["seconds"], x["details_parallelism"]))
    best = eligible_candidates[0]
    return {
        "selected": {
            "list_mode": "serial",
            "details_parallelism": best["details_parallelism"],
            "local_fallback": 1,
            "detail_timeout_retries": 1,
        },
        "evaluations": evaluations,
    }
''',
        "test": '''import unittest, json
from pathlib import Path
from main import select_dispatch


class TestCompareDispatch(unittest.TestCase):
    def test_rejects_parallelism_4_with_missing_j03(self):
        runs = [
            {"details_parallelism": 1, "complete_ids": ["J01", "J02", "J03"], "seconds": 9},
            {"details_parallelism": 2, "complete_ids": ["J01", "J02", "J03"], "seconds": 6},
            {"details_parallelism": 4, "complete_ids": ["J01", "J02"], "missing_detail": ["J03"], "seconds": 4},
        ]
        res = select_dispatch(runs)
        self.assertEqual(res["selected"]["details_parallelism"], 2)
        ev4 = next(e for e in res["evaluations"] if e["details_parallelism"] == 4)
        self.assertFalse(ev4["eligible"])
        self.assertEqual(ev4["missing_detail"], ["J03"])
''',
    },
    # ==================== EXECUTE ====================
    {
        "role": "execute",
        "kind": "basic",
        "name": "run_task",
        "version": "v1",
        "readme": "# run_task (v1)\n\n执行单次 HTTP 采集请求并返回状态码与正文。\n",
        "main": '''from plain_data_layer.runner.collect import _http_fetch


def run_task(url: str, headers=None, timeout_sec: float = 10.0):
    return _http_fetch(url, headers=headers, timeout_sec=timeout_sec)
''',
        "test": '''import unittest
from main import run_task


class TestRunTask(unittest.TestCase):
    def test_callable(self):
        self.assertTrue(callable(run_task))
''',
    },
    {
        "role": "execute",
        "kind": "basic",
        "name": "save_response",
        "version": "v1",
        "readme": "# save_response (v1)\n\n以 UTF-8 保存原始响应文件至批次 `raw/` 目录。\n",
        "main": '''from pathlib import Path


def save_response(raw_dir: str | Path, filename: str, text: str) -> str:
    p = Path(raw_dir) / filename
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return f"raw/{filename}"
''',
        "test": '''import unittest, tempfile
from pathlib import Path
from main import save_response


class TestSaveResponse(unittest.TestCase):
    def test_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            rel = save_response(tmp, "L1_a1.html", "<html>测试</html>")
            self.assertEqual(rel, "raw/L1_a1.html")
            self.assertEqual((Path(tmp) / "L1_a1.html").read_text(encoding="utf-8"), "<html>测试</html>")
''',
    },
    {
        "role": "execute",
        "kind": "basic",
        "name": "record_attempt",
        "version": "v1",
        "readme": "# record_attempt (v1)\n\n向 `attempts.jsonl` 追加脱敏后的请求尝试记录。\n",
        "main": '''from plain_data_layer.runner.utils import append_jsonl, redact_url


def record_attempt(attempts_file, attempt: dict):
    rec = dict(attempt)
    if "url" in rec:
        rec["url"] = redact_url(rec["url"])
    append_jsonl(attempts_file, rec)
    return rec
''',
        "test": '''import unittest, tempfile
from pathlib import Path
from plain_data_layer.runner.utils import read_jsonl
from main import record_attempt


class TestRecordAttempt(unittest.TestCase):
    def test_redacts_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "attempts.jsonl"
            record_attempt(f, {"attempt_id": "D02:attempt1", "url": "https://x.test/a?api_key=secret123&id=J02"})
            rows = read_jsonl(f)
            self.assertNotIn("secret123", rows[0]["url"])
''',
    },
    {
        "role": "execute",
        "kind": "composite",
        "name": "run_batch",
        "version": "v1",
        "depends_on": ["basic/run_task/v1", "basic/save_response/v1", "basic/record_attempt/v1"],
        "readme": "# run_batch (v1)\n\n执行候选流程包并产出完整可追溯批次（`tasks.jsonl`, `attempts.jsonl`, `raw/`, `records.jsonl`）。\n",
        "main": '''from plain_data_layer.runner import run


def run_batch(package_dir, config, output_dir):
    return run(package_dir, config, output_dir, mode="trial")
''',
        "test": '''import unittest, tempfile
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package
from main import run_batch


class TestRunBatch(unittest.TestCase):
    def test_run_batch(self):
        with FixtureMockServer() as srv, tempfile.TemporaryDirectory() as tmp:
            pkg = f"{tmp}/pkg"
            build_demo_jobs_package(pkg, base_url=srv.base_url)
            res = run_batch(pkg, {"base_url_override": srv.base_url, "reset_mock_server": True}, f"{tmp}/out")
            self.assertEqual(res["exit_code"], 0)
''',
    },
    # ==================== CLEAN ====================
    {
        "role": "clean",
        "kind": "basic",
        "name": "map_field",
        "version": "v1",
        "readme": "# map_field (v1)\n\n按路径从原始载荷读取字段并区分路径未匹配与原值为空。\n",
        "main": '''from plain_data_layer.runner.utils import read_dotted_path


def map_field(payload: dict, path: str) -> dict:
    found, val = read_dotted_path(payload, path)
    return {"found": found, "value": val}
''',
        "test": '''import unittest
from main import map_field


class TestMapField(unittest.TestCase):
    def test_map(self):
        self.assertEqual(map_field({"requirement": "熟悉 SQL"}, "requirement"), {"found": True, "value": "熟悉 SQL"})
        self.assertFalse(map_field({"requirement": "熟悉 SQL"}, "qualifications")["found"])
''',
    },
    {
        "role": "clean",
        "kind": "basic",
        "name": "normalize_value",
        "version": "v1",
        "readme": "# normalize_value (v1)\n\n按字段类型规范化字符串、数组与数值，保留有效的 0 与 false。\n",
        "main": '''from plain_data_layer.runner.clean import _normalize_value


def normalize_value(val, field_type: str):
    return _normalize_value(val, field_type)
''',
        "test": '''import unittest
from main import normalize_value


class TestNormalizeValue(unittest.TestCase):
    def test_types(self):
        self.assertEqual(normalize_value("北京", "string[]"), (True, ["北京"], None))
        self.assertEqual(normalize_value(0, "int"), (True, 0, None))
        self.assertEqual(normalize_value(False, "bool"), (True, False, None))
''',
    },
    {
        "role": "clean",
        "kind": "basic",
        "name": "match_terms",
        "version": "v1",
        "readme": "# match_terms (v1)\n\n按版本化词表或正则提取关键词并记录命中字段与原文片段。\n",
        "main": '''from plain_data_layer.runner.clean import _match_keywords


def match_terms(record: dict, terms: list, fields: list[str], rule_version: str = "kw-v1"):
    return _match_keywords(record, {"terms": terms, "fields": fields, "rule_version": rule_version})
''',
        "test": '''import unittest
from main import match_terms


class TestMatchTerms(unittest.TestCase):
    def test_sql_hit(self):
        kws, hits = match_terms({"job_id": "J02", "require": "熟悉 SQL"}, ["SQL"], ["require"])
        self.assertEqual(kws, ["SQL"])
        self.assertEqual(hits[0]["fragment"], "熟悉 SQL")
''',
    },
    {
        "role": "clean",
        "kind": "composite",
        "name": "clean_record",
        "version": "v1",
        "depends_on": ["basic/map_field/v1", "basic/normalize_value/v1", "basic/match_terms/v1"],
        "readme": "# clean_record (v1)\n\n离线重放原始批次并输出标准业务记录、原始引用与四类缺失标记。\n",
        "main": '''from pathlib import Path
from plain_data_layer.runner.clean import run_clean
from plain_data_layer.runner.utils import read_json


def clean_batch(package_dir, batch_dir, clean_overrides=None):
    pkg = Path(package_dir)
    target = read_json(pkg / "target.json")
    return run_clean(pkg, target, Path(batch_dir), clean_overrides=clean_overrides)
''',
        "test": '''import unittest, tempfile
from plain_data_layer.runner import run
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package
from main import clean_batch


class TestCleanRecord(unittest.TestCase):
    def test_clean_batch(self):
        with FixtureMockServer() as srv, tempfile.TemporaryDirectory() as tmp:
            pkg = f"{tmp}/pkg"
            build_demo_jobs_package(pkg, base_url=srv.base_url)
            r = run(pkg, {"base_url_override": srv.base_url, "reset_mock_server": True}, f"{tmp}/out")
            c = clean_batch(pkg, r["batch_dir"])
            self.assertEqual(c["clean_count"], 3)
''',
    },
    # ==================== INSPECT ====================
    {
        "role": "inspect",
        "kind": "basic",
        "name": "compare_keys",
        "version": "v1",
        "readme": "# compare_keys (v1)\n\n按业务主键对齐原始记录与清洗记录，分别列出漏行与额外行（A18）。\n",
        "main": '''def compare_keys(raw_ids: list[str], clean_ids: list[str]) -> dict:
    r_set, c_set = set(raw_ids), set(clean_ids)
    return {
        "missing": [i for i in raw_ids if i not in c_set],
        "extra": [i for i in clean_ids if i not in r_set],
        "required_denominator": len(r_set),
    }
''',
        "test": '''import unittest
from main import compare_keys


class TestCompareKeys(unittest.TestCase):
    def test_missing_and_extra(self):
        r1 = compare_keys(["J01", "J02", "J03"], ["J01", "J02"])
        self.assertEqual(r1["missing"], ["J03"]); self.assertEqual(r1["required_denominator"], 3)
        r2 = compare_keys(["J01", "J02", "J03"], ["J01", "J02", "J04"])
        self.assertEqual(r2["missing"], ["J03"]); self.assertEqual(r2["extra"], ["J04"])
''',
    },
    {
        "role": "inspect",
        "kind": "basic",
        "name": "check_fields",
        "version": "v1",
        "readme": "# check_fields (v1)\n\n按原始适用分母计算字段缺失率并区分原始缺失与清洗新增缺失。\n",
        "main": '''def check_field_rate(missing_count: int, raw_denominator: int, max_missing: float) -> dict:
    if raw_denominator == 0:
        return {"rate": None, "passed": True, "status": "not_applicable"}
    rate = missing_count / raw_denominator
    return {"rate": round(rate, 6), "passed": rate <= max_missing, "status": "ok" if rate <= max_missing else "exceeded"}
''',
        "test": '''import unittest
from main import check_field_rate


class TestCheckFields(unittest.TestCase):
    def test_rates(self):
        self.assertFalse(check_field_rate(1, 3, 0.05)["passed"])
        self.assertTrue(check_field_rate(0, 3, 0.05)["passed"])
        self.assertEqual(check_field_rate(0, 0, 0.05)["status"], "not_applicable")
''',
    },
    {
        "role": "inspect",
        "kind": "basic",
        "name": "diff_batches",
        "version": "v1",
        "readme": "# diff_batches (v1)\n\n按快照/窗口口径比较可比批次差异，窗口滑出绝不判作删除（A08/A19）。\n",
        "main": '''def diff_window(prev_ids: list[str], cur_ids: list[str]) -> dict:
    p_set, c_set = set(prev_ids), set(cur_ids)
    return {
        "entered": [i for i in cur_ids if i not in p_set],
        "slid_out": [i for i in prev_ids if i not in c_set],
        "confirmed_deleted": [],
    }
''',
        "test": '''import unittest
from main import diff_window


class TestDiffBatches(unittest.TestCase):
    def test_window_slide(self):
        d = diff_window(["N4", "N3", "N2", "N1"], ["N5", "N4", "N3", "N2"])
        self.assertEqual(d, {"entered": ["N5"], "slid_out": ["N1"], "confirmed_deleted": []})
''',
    },
    {
        "role": "inspect",
        "kind": "composite",
        "name": "inspect_batch",
        "version": "v1",
        "depends_on": ["basic/compare_keys/v1", "basic/check_fields/v1", "basic/diff_batches/v1"],
        "readme": "# inspect_batch (v1)\n\n独立核验批次覆盖率、字段缺失、独立预期与历史基线差异并给出放行建议。\n",
        "main": '''from pathlib import Path
from plain_data_layer.runner.inspect import run_inspect
from plain_data_layer.runner.utils import read_json


def inspect_batch(package_dir, batch_dir, baseline_dir=None):
    pkg = Path(package_dir)
    bdir = Path(batch_dir)
    target = read_json(pkg / "target.json")
    old_q = read_json(bdir / "quality.json") if (bdir / "quality.json").exists() else {}
    return run_inspect(
        pkg,
        target,
        bdir,
        collect_summary={"completed": old_q.get("exit_code", 0) != 3, "declared_total": old_q.get("declared_total"), "completed_pages": old_q.get("completed_pages")},
        clean_summary={"keyword_hits": old_q.get("keyword_hits", [])},
        baseline_dir=Path(baseline_dir) if baseline_dir else None,
    )
''',
        "test": '''import unittest, tempfile
from plain_data_layer.runner import run
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package
from main import inspect_batch


class TestInspectBatch(unittest.TestCase):
    def test_inspect(self):
        with FixtureMockServer() as srv, tempfile.TemporaryDirectory() as tmp:
            pkg = f"{tmp}/pkg"
            build_demo_jobs_package(pkg, base_url=srv.base_url)
            r = run(pkg, {"base_url_override": srv.base_url, "reset_mock_server": True}, f"{tmp}/out")
            q = inspect_batch(pkg, r["batch_dir"])
            self.assertEqual(q["exit_code"], 0)
''',
    },
]


def main() -> None:
    pm = PromptManager(ROOT)
    pm.bootstrap_from_handoff(HANDOFF_AGENTS)
    print("Prompts bootstrapped for all 7 roles.")

    lib = TemplateLibrary(ROOT)
    for tpl in TEMPLATES:
        tdir = ROOT / "agents" / tpl["role"] / "templates" / tpl["kind"] / tpl["name"] / tpl["version"]
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "README.md").write_text(tpl["readme"], encoding="utf-8")
        (tdir / "main.py").write_text(tpl["main"], encoding="utf-8")
        (tdir / "tests").mkdir(exist_ok=True)
        (tdir / "tests" / "test_main.py").write_text(tpl["test"], encoding="utf-8")
        res = lib.run_template_tests(tdir)
        assert res["passed"], f"Template test failed for {tpl['role']}/{tpl['name']}:\n{res['output']}"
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

    for role in ("probe", "build", "schedule", "execute", "clean", "inspect"):
        idx = lib.rebuild_index(role)
        print(f"  Indexed {role}: {len(idx['basic'])} basic, {len(idx['composite'])} composite")


if __name__ == "__main__":
    main()
