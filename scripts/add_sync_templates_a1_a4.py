"""Add approved A1-A4 pure templates synced selectively from docs/example/data-flow."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.templates import TemplateLibrary
from plain_data_layer.runner.utils import utc_now_iso, write_json

SYNC_TEMPLATES: list[dict] = [
    # ==================== A1: CLEAN ====================
    {
        "role": "clean",
        "kind": "basic",
        "name": "normalize_city",
        "version": "v1",
        "readme": (
            "# normalize_city (v1)\n\n"
            "中国省市区规范化模板：去除省前缀（`广东省·深圳市 → 深圳市`）、常见区映射到地级市（`南山区 → 深圳市`）、"
            "标准城市简称补全`市`（`上海 → 上海市`），海外城市原样保留。\n\n"
            "- 精选自 `docs/example/data-flow/1-process/_common/geo.py`\n"
        ),
        "main": '''from __future__ import annotations

_DISTRICTS = {
    "深圳市": "南山区 福田区 罗湖区 宝安区 龙华区 龙岗区 光明区 坪山区 盐田区 大鹏新区",
    "上海市": "浦东新区 徐汇区 静安区 黄浦区 长宁区 普陀区 虹口区 杨浦区 闵行区 宝山区 嘉定区 松江区 青浦区 奉贤区 金山区 崇明区",
    "北京市": "朝阳区 海淀区 东城区 西城区 丰台区 石景山区 通州区 顺义区 昌平区 大兴区 房山区 亦庄",
    "广州市": "天河区 越秀区 海珠区 白云区 番禺区 黄埔区 荔湾区 南沙区 花都区 增城区 从化区",
    "佛山市": "三水区 南海区 顺德区 禅城区",
    "杭州市": "西湖区 余杭区 滨江区 拱墅区 上城区 萧山区 钱塘区",
    "武汉市": "武昌区 洪山区 江汉区 江岸区 汉阳区 东湖新技术开发区 光谷",
    "珠海市": "香洲区 横琴 金湾区 斗门区",
    "厦门市": "思明区 湖里区 集美区",
    "南京市": "鼓楼区 玄武区 建邺区 江宁区 雨花台区",
    "成都市": "高新区 武侯区 锦江区",
    "苏州市": "工业园区 姑苏区 吴中区",
    "西安市": "雁塔区 长安区",
}
DISTRICT_TO_CITY = {d: city for city, names in _DISTRICTS.items() for d in names.split()}
CN_CITY_SHORT_NAMES = {
    "北京", "上海", "天津", "重庆", "深圳", "广州", "珠海", "东莞", "佛山", "惠州", "中山",
    "杭州", "宁波", "温州", "嘉兴", "绍兴", "南京", "苏州", "无锡", "常州", "南通",
    "武汉", "成都", "西安", "厦门", "福州", "长沙", "合肥", "郑州", "青岛", "济南",
    "大连", "沈阳", "长春", "哈尔滨", "石家庄", "昆明", "贵阳", "南宁", "海口", "三亚", "南昌", "太原", "兰州",
}


def normalize_city(raw_city: str) -> str:
    if not raw_city or not str(raw_city).strip():
        return "未知"
    s = str(raw_city).strip()
    if "·" in s:
        parts = [p.strip() for p in s.split("·") if p.strip()]
        s = parts[-1] if parts else s
    return DISTRICT_TO_CITY.get(s, s + "市" if s in CN_CITY_SHORT_NAMES else s)


def normalize_cities(parts: list[str]) -> tuple[list[str], str]:
    cities = list(dict.fromkeys(c for c in map(normalize_city, parts) if c and c != "未知"))
    return cities, (cities[0] if cities else "未知")
''',
        "test": '''import unittest
from main import normalize_city, normalize_cities


class TestNormalizeCity(unittest.TestCase):
    def test_mappings(self):
        self.assertEqual(normalize_city("广东省·深圳市"), "深圳市")
        self.assertEqual(normalize_city("南山区"), "深圳市")
        self.assertEqual(normalize_city("上海"), "上海市")
        self.assertEqual(normalize_city("法兰克福"), "法兰克福")
        self.assertEqual(normalize_city(""), "未知")
        self.assertEqual(normalize_cities(["上海", "浦东新区", "北京"]), (["上海市", "北京市"], "上海市"))
''',
    },
    {
        "role": "clean",
        "kind": "basic",
        "name": "extract_job_attrs",
        "version": "v1",
        "readme": (
            "# extract_job_attrs (v1)\n\n"
            "招聘岗位学历分桶（`edu_bucket`）、工作年限分桶（`exp_bucket`）与薪资分桶（`sal_bucket`）纯正则提取器，"
            "含“优先/加分”子句过滤以防误判。\n\n"
            "- 精选自 `docs/example/data-flow/1-process/_common/{attributes,experience}.py`\n"
        ),
        "main": '''from __future__ import annotations
import re
from typing import Any

RE_EDU_UNLIMITED = re.compile(r"(?:学历不限|不限学历|无学历要求)")
RE_PREFER_CLAUSE = re.compile(r"[^，。；;,\\n]*?(?:优先|加分|更佳|者佳)")
EDU_MIN_PATTERNS = [
    ("高中 / 中专及以下", re.compile(r"(?:高中|中专|职高|技校)(?:[（(][^）)]{1,8}[）)])?(?:及|或)?以上")),
    ("大专", re.compile(r"(?:全日制|统招)?(?:大专|专科)(?:[（(][^）)]{1,8}[）)])?(?:及|或)?以上")),
    ("本科", re.compile(r"(?:全日制|统招|大学)?本科(?:[（(][^）)]{1,8}[）)])?(?:及|或)?以上|本硕|bachelor", re.I)),
    ("硕士", re.compile(r"(?:全日制|统招)?(?:硕士|研究生)(?:[（(][^）)]{1,8}[）)])?(?:及|或)?以上|硕博|master", re.I)),
]
EDU_BARE_PATTERNS = [
    ("本科", re.compile(r"本科(?:学历|毕业|学位)?|学士学位")),
    ("硕士", re.compile(r"硕士(?:学历|毕业|学位)?|研究生学历")),
    ("博士", re.compile(r"博士(?:学历|学位|研究生)?|ph\\.?\\s*d", re.I)),
]

CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
NUM_TOK = r"(?:\\d{1,2}|[一二两三四五六七八九十])"
RE_EXP_RANGE = re.compile(rf"({NUM_TOK})\\s*[-~～至到]\\s*({NUM_TOK})\\s*年[^\\n。；;]{{0,32}}?(?:经验|经历|背景)")
RE_EXP_PLUS = re.compile(rf"({NUM_TOK})\\s*(?:年\\s*(?:及以上|以上|或以上|\\+)|\\+\\s*年)[^\\n。；;]{{0,32}}?(?:经验|经历|背景)")
RE_EXP_NO = re.compile(r"(?:经验不限|无经验要求|不限工作经验)")
RE_SAL_K = re.compile(r"(\\d{1,3})\\s*[-~～至]\\s*(\\d{1,3})\\s*[kK千]")


def _to_int(tok: str) -> int | None:
    return int(tok) if tok.isdigit() else CN_NUM.get(tok)


def extract_edu_bucket(text: str) -> str:
    if not text:
        return "未注明"
    if RE_EDU_UNLIMITED.search(text):
        return "学历不限"
    for bucket, pat in EDU_MIN_PATTERNS:
        if pat.search(text):
            return bucket
    stripped = RE_PREFER_CLAUSE.sub("", text)
    for bucket, pat in EDU_BARE_PATTERNS:
        if pat.search(stripped):
            return bucket
    return "未注明"


def extract_exp_bucket(text: str, category: str = "") -> str:
    if category in ("校招", "实习"):
        return "在校 / 应届 / 实习"
    if not text:
        return "未注明"
    if RE_EXP_NO.search(text):
        return "经验不限"
    m = RE_EXP_RANGE.search(text)
    if m:
        lo = _to_int(m.group(1))
        if lo is not None:
            return _bucket_years(lo)
    m2 = RE_EXP_PLUS.search(text)
    if m2:
        lo = _to_int(m2.group(1))
        if lo is not None:
            return _bucket_years(lo)
    return "未注明"


def _bucket_years(y: int) -> str:
    if y <= 0:
        return "经验不限"
    if y < 3:
        return "1-3年"
    if y < 5:
        return "3-5年"
    if y < 10:
        return "5-10年"
    return "10年以上"


def extract_sal_bucket(text: str) -> str:
    if not text:
        return "未注明"
    if "面议" in text:
        return "面议"
    m = RE_SAL_K.search(text)
    if not m:
        return "未注明"
    mid = (int(m.group(1)) + int(m.group(2))) / 2.0
    if mid < 10:
        return "10K以下"
    if mid < 20:
        return "10-20K"
    if mid < 35:
        return "20-35K"
    if mid < 50:
        return "35-50K"
    return "50K以上"


def extract_job_attrs(require_text: str, category: str = "", salary_raw: str = "") -> dict[str, Any]:
    return {
        "edu_bucket": extract_edu_bucket(require_text),
        "exp_bucket": extract_exp_bucket(require_text, category=category),
        "sal_bucket": extract_sal_bucket(salary_raw or require_text),
    }
''',
        "test": '''import unittest
from main import extract_job_attrs


class TestExtractJobAttrs(unittest.TestCase):
    def test_rules_and_prefer_guard(self):
        a = extract_job_attrs("本科及以上学历，硕士优先；3-5年后端开发经验", salary_raw="25-35K")
        self.assertEqual(a["edu_bucket"], "本科")
        self.assertEqual(a["exp_bucket"], "3-5年")
        self.assertEqual(a["sal_bucket"], "20-35K")
        b = extract_job_attrs("硕士优先，不限工作经验", category="实习")
        self.assertEqual(b["edu_bucket"], "未注明")
        self.assertEqual(b["exp_bucket"], "在校 / 应届 / 实习")
''',
    },
    # ==================== A2: EXECUTE ====================
    {
        "role": "execute",
        "kind": "basic",
        "name": "classify_response",
        "version": "v1",
        "readme": (
            "# classify_response (v1)\n\n"
            "基于白名单信号的 HTTP 响应异常分类器，精准识别验证码、风控、限流、登录墙、签名失败与服务不可用，"
            "并给出 `stop_retry` 止损标记。\n\n"
            "- 精选自 `docs/example/data-flow/0-dispatch/response_diagnostics.py`\n"
        ),
        "main": '''from plain_data_layer.runner.diagnostics import classify_http_response


def classify_response(http_status: int | None, body: str = "", content_type: str = "") -> dict:
    return classify_http_response(http_status, body=body, content_type=content_type)
''',
        "test": '''import unittest
from main import classify_response


class TestClassifyResponse(unittest.TestCase):
    def test_signals(self):
        r1 = classify_response(403, '{"message":"请完成人机验证 CAPTCHA"}')
        self.assertEqual(r1["category"], "human_verification")
        self.assertTrue(r1["stop_retry"])
        r2 = classify_response(429, "Too many requests, rate limit exceeded")
        self.assertEqual(r2["category"], "rate_limited")
        self.assertFalse(r2["stop_retry"])
        r3 = classify_response(200, '{"items": []}')
        self.assertEqual(r3["category"], "ok")
''',
    },
    # ==================== A3: INSPECT ====================
    {
        "role": "inspect",
        "kind": "basic",
        "name": "page_audit",
        "version": "v1",
        "readme": (
            "# page_audit (v1)\n\n"
            "列表分页完整性与排序漂移审计器：统计每页返回数、新增唯一 ID、跨页重复与漏页边界，"
            "并定位需要复核的候选页码（适配小米招聘等同总数排序漂移站点）。\n\n"
            "- 精选自 `docs/example/data-flow/0-dispatch/page_integrity.py`\n"
        ),
        "main": '''from __future__ import annotations
from collections import Counter
from typing import Any, Callable


class PageAudit:
    def __init__(self, channel: str = "default") -> None:
        self.channel = channel
        self.seen: dict[str, int] = {}
        self.duplicates: Counter[int] = Counter()
        self.events: list[dict[str, Any]] = []
        self.total: int | None = None
        self.first_page: int | None = None
        self.last_page: int | None = None
        self.total_changed: bool = False
        self.reviewing: bool = False

    def observe(self, index: int, rows: list[dict[str, Any]], key: Callable[[dict[str, Any]], Any], *, total: int | None = None, last_page: int | None = None) -> list[dict[str, Any]]:
        if total is not None and total < 0:
            raise ValueError("Negative pagination total")
        if not self.events:
            self.first_page = index
            self.last_page = last_page
            self.total = total
        elif total is not None and self.total is not None and total != self.total:
            self.total_changed = True
        ids, fresh = [], []
        missing = 0
        for row in rows:
            val = key(row)
            uid = str(val).strip() if val is not None else ""
            ids.append(uid)
            if not uid:
                missing += 1
            elif uid in self.seen:
                if not self.reviewing:
                    self.duplicates.update((index, self.seen[uid]))
            else:
                self.seen[uid] = index
                fresh.append(row)
        self.events.append({
            "channel": self.channel,
            "page_index": index,
            "review": self.reviewing,
            "returned": len(rows),
            "new_ids": len(fresh),
            "duplicates": len(ids) - len(fresh) - missing,
            "missing_ids": missing,
        })
        return fresh if self.reviewing else rows

    def review_candidates(self) -> list[int]:
        if self.first_page is None or self.last_page is None:
            return []
        seeds = [p for p, _ in self.duplicates.most_common()]
        seeds.extend(e["page_index"] for e in self.events if e["missing_ids"])
        return list(dict.fromkeys(
            i + d for d in (0, -1, 1) for i in seeds if self.first_page <= i + d <= self.last_page
        ))

    def summary(self) -> dict[str, Any]:
        gap = max(0, self.total - len(self.seen)) if self.total is not None else None
        return {
            "channel": self.channel,
            "declared_total": self.total,
            "unique_ids": len(self.seen),
            "remaining_gap": gap,
            "total_changed": self.total_changed,
            "duplicate_pages": dict(self.duplicates),
            "review_candidates": self.review_candidates(),
        }
''',
        "test": '''import unittest
from main import PageAudit


class TestPageAudit(unittest.TestCase):
    def test_drift_and_review_recovery(self):
        audit = PageAudit("social")
        audit.observe(1, [{"id": "J1"}, {"id": "J2"}], lambda r: r["id"], total=4, last_page=2)
        # Drift: J2 repeated on page 2, J4 missed initially
        audit.observe(2, [{"id": "J2"}, {"id": "J3"}], lambda r: r["id"], total=4, last_page=2)
        s1 = audit.summary()
        self.assertEqual(s1["unique_ids"], 3)
        self.assertEqual(s1["remaining_gap"], 1)
        self.assertIn(2, s1["review_candidates"])
        # Review pass recovers J4
        audit.reviewing = True
        fresh = audit.observe(2, [{"id": "J3"}, {"id": "J4"}], lambda r: r["id"], total=4, last_page=2)
        self.assertEqual([x["id"] for x in fresh], ["J4"])
        self.assertEqual(audit.summary()["remaining_gap"], 0)
''',
    },
    # ==================== A4: PROBE CDP + MOKAHR ====================
    {
        "role": "probe",
        "kind": "basic",
        "name": "cdp_observe",
        "version": "v1",
        "readme": (
            "# cdp_observe (v1)\n\n"
            "轻量 Chrome CDP 探测辅助模板（L2/L3）：定位本机 Chrome/Chromium、分配空闲调试端口、构建启动参数"
            "及注入只读 `JSON.parse` 响应观察脚本（不耦合旧版 dispatch_runtime）。\n\n"
            "- 精选自 `docs/example/data-flow/0-collect/_probe/cdp_probe.py`\n"
        ),
        "main": '''from __future__ import annotations
import os
import shutil
import socket
from pathlib import Path


def find_local_chrome(explicit_path: str | None = None) -> str | None:
    if explicit_path and Path(explicit_path).exists():
        return explicit_path
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_key)
        if base:
            c = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
            if c.exists():
                return str(c)
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        w = shutil.which(name)
        if w:
            return w
    return None


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def build_chrome_args(
    executable_path: str,
    port: int,
    *,
    headed: bool = False,
    proxy_url: str | None = None,
    user_data_dir: str | None = None,
) -> list[str]:
    args = [
        executable_path,
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
    ]
    if not headed:
        args.append("--headless=new")
    if proxy_url:
        args.append(f"--proxy-server={proxy_url}")
    if user_data_dir:
        args.append(f"--user-data-dir={user_data_dir}")
    args.append("about:blank")
    return args
''',
        "test": '''import unittest
from main import build_chrome_args, find_free_port


class TestCdpObserve(unittest.TestCase):
    def test_args_and_port(self):
        p = find_free_port()
        self.assertGreater(p, 1024)
        a_headless = build_chrome_args("/usr/bin/chromium", p, headed=False, proxy_url="http://127.0.0.1:20801")
        self.assertIn("--headless=new", a_headless)
        self.assertIn("--proxy-server=http://127.0.0.1:20801", a_headless)
        a_headed = build_chrome_args("/usr/bin/chromium", p, headed=True)
        self.assertNotIn("--headless=new", a_headed)
''',
    },
    {
        "role": "probe",
        "kind": "composite",
        "name": "mokahr_spa",
        "version": "v1",
        "depends_on": ["basic/cdp_observe/v1"],
        "readme": (
            "# mokahr_spa (v1)\n\n"
            "MokaHR 招聘站点（大疆、SHEIN、Shopee 等 L2/L3 SPA 站点）只读 `JSON.parse` 观察器与列表/详情批次提取模板。\n\n"
            "- 精选自 `docs/example/data-flow/0-collect/_common/mokahr_collector.py`\n"
        ),
        "main": '''from __future__ import annotations
from typing import Any

MOKA_OBSERVER_INIT_SCRIPT = """
(() => {
  window.__MOKA_LIST_BATCHES__ = [];
  window.__MOKA_DETAILS__ = {};
  const _origParse = JSON.parse;
  JSON.parse = function(text, reviver) {
    const res = _origParse.call(this, text, reviver);
    try {
      if (res && res.code === 0 && res.data && typeof res.data === 'object') {
        if (res.data.jobStats && Array.isArray(res.data.jobs)) {
          window.__MOKA_LIST_BATCHES__.push({ total: res.data.jobStats.total, jobs: res.data.jobs });
        } else if (res.data.id && typeof res.data.jobDescription === 'string') {
          window.__MOKA_DETAILS__[res.data.id] = res.data;
        }
      }
    } catch (e) {}
    return res;
  };
})();
""".strip()


def extract_mokahr_batches(captured_batches: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate & deduplicate two observed MokaHR SPA list batches."""
    if not captured_batches:
        return {"ok": False, "issue": "no_batches_captured", "ready_for_build": False}
    b1 = captured_batches[0]
    ids1 = [str(j.get("id") or "") for j in b1.get("jobs", []) if j.get("id")]
    total = b1.get("total")
    ids2: list[str] = []
    dup_page = False
    if len(captured_batches) >= 2:
        b2 = captured_batches[1]
        ids2 = [str(j.get("id") or "") for j in b2.get("jobs", []) if j.get("id")]
        if ids2 and not [i for i in ids2 if i not in set(ids1)]:
            dup_page = True
    return {
        "ok": not dup_page and bool(ids1),
        "issue": "duplicate_first_page" if dup_page else None,
        "ready_for_build": not dup_page and bool(ids1),
        "runtime_level": "L3",
        "required_capabilities": ["http", "headed_cdp"],
        "declared_total": total,
        "first_ids": ids1,
        "second_ids": ids2,
        "unique_ids": list(dict.fromkeys(ids1 + ids2)),
    }
''',
        "test": '''import unittest
from main import MOKA_OBSERVER_INIT_SCRIPT, extract_mokahr_batches


class TestMokaHrSpa(unittest.TestCase):
    def test_extract_and_dup(self):
        self.assertIn("__MOKA_LIST_BATCHES__", MOKA_OBSERVER_INIT_SCRIPT)
        ok = extract_mokahr_batches([
            {"total": 3, "jobs": [{"id": "M1"}, {"id": "M2"}]},
            {"total": 3, "jobs": [{"id": "M3"}]},
        ])
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["unique_ids"], ["M1", "M2", "M3"])
        self.assertEqual(ok["runtime_level"], "L3")

        dup = extract_mokahr_batches([
            {"total": 3, "jobs": [{"id": "M1"}, {"id": "M2"}]},
            {"total": 3, "jobs": [{"id": "M1"}, {"id": "M2"}]},
        ])
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["issue"], "duplicate_first_page")
''',
    },
]


def main() -> None:
    lib = TemplateLibrary(ROOT)
    touched_roles = set()
    for tpl in SYNC_TEMPLATES:
        tdir = ROOT / "agents" / tpl["role"] / "templates" / tpl["kind"] / tpl["name"] / tpl["version"]
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "README.md").write_text(tpl["readme"], encoding="utf-8", newline="\n")
        (tdir / "main.py").write_text(tpl["main"], encoding="utf-8", newline="\n")
        (tdir / "tests").mkdir(exist_ok=True)
        (tdir / "tests" / "test_main.py").write_text(tpl["test"], encoding="utf-8", newline="\n")
        res = lib.run_template_tests(tdir)
        assert res["passed"], f"Template failed {tpl['role']}/{tpl['name']}:\n{res['output']}"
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
        touched_roles.add(tpl["role"])
        print(f"  [PASS] {tpl['role']}/{tpl['kind']}/{tpl['name']}/{tpl['version']}")

    for role in sorted(touched_roles):
        idx = lib.rebuild_index(role)
        print(f"  Rebuilt index for {role}: {len(idx['basic'])} basic, {len(idx['composite'])} composite")


if __name__ == "__main__":
    main()
