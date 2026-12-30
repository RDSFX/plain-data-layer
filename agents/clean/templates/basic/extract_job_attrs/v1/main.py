from __future__ import annotations
import re
from typing import Any

RE_EDU_UNLIMITED = re.compile(r"(?:学历不限|不限学历|无学历要求)")
RE_PREFER_CLAUSE = re.compile(r"[^，。；;,\n]*?(?:优先|加分|更佳|者佳)")
EDU_MIN_PATTERNS = [
    ("高中 / 中专及以下", re.compile(r"(?:高中|中专|职高|技校)(?:[（(][^）)]{1,8}[）)])?(?:及|或)?以上")),
    ("大专", re.compile(r"(?:全日制|统招)?(?:大专|专科)(?:[（(][^）)]{1,8}[）)])?(?:及|或)?以上")),
    ("本科", re.compile(r"(?:全日制|统招|大学)?本科(?:[（(][^）)]{1,8}[）)])?(?:及|或)?以上|本硕|bachelor", re.I)),
    ("硕士", re.compile(r"(?:全日制|统招)?(?:硕士|研究生)(?:[（(][^）)]{1,8}[）)])?(?:及|或)?以上|硕博|master", re.I)),
]
EDU_BARE_PATTERNS = [
    ("本科", re.compile(r"本科(?:学历|毕业|学位)?|学士学位")),
    ("硕士", re.compile(r"硕士(?:学历|毕业|学位)?|研究生学历")),
    ("博士", re.compile(r"博士(?:学历|学位|研究生)?|ph\.?\s*d", re.I)),
]

CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
NUM_TOK = r"(?:\d{1,2}|[一二两三四五六七八九十])"
RE_EXP_RANGE = re.compile(rf"({NUM_TOK})\s*[-~～至到]\s*({NUM_TOK})\s*年[^\n。；;]{{0,32}}?(?:经验|经历|背景)")
RE_EXP_PLUS = re.compile(rf"({NUM_TOK})\s*(?:年\s*(?:及以上|以上|或以上|\+)|\+\s*年)[^\n。；;]{{0,32}}?(?:经验|经历|背景)")
RE_EXP_NO = re.compile(r"(?:经验不限|无经验要求|不限工作经验)")
RE_SAL_K = re.compile(r"(\d{1,3})\s*[-~～至]\s*(\d{1,3})\s*[kK千]")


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
