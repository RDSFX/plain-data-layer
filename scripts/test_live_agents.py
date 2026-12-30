"""Cloud/live verification of all 7 LLM channels, B5 real-LLM collaboration, and real sites from 招聘渠道整理.xlsx."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.agents.config import AGENT_ROLES, get_resolved_role_config
from plain_data_layer.agents.llm_client import chat_completion
from plain_data_layer.agents.runtime import CollaborativeOrchestrator
from plain_data_layer.platform.service import PlatformService
from plain_data_layer.runner.utils import utc_now_iso, write_json
from plain_data_layer.testkit import FixtureMockServer

FIXTURES_ROOT = ROOT / "docs" / "design" / "Agent协作采集_B阶段开发交接包_v0.5" / "fixtures"


def _load_mod(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_all_7_llm_channels(service: PlatformService) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for role in AGENT_ROLES:
        rcfg = get_resolved_role_config(service.llm_config_path, role)
        prompt = service.prompts.get_active_prompt(role)["content"]
        try:
            resp = chat_completion(
                base_url=rcfg["base_url"],
                api_key=rcfg["api_key"],
                model=rcfg["model"],
                messages=[
                    {"role": "system", "content": prompt},
                    {
                        "role": "user",
                        "content": (
                            '这是一次连通性自检。请严格仅输出 JSON 对象：'
                            '{"decision": "已就绪", "basis": "已读取本角色系统提示词与职责边界"}。'
                        ),
                    },
                ],
                reasoning_effort=rcfg.get("reasoning_effort"),
                timeout_sec=60,
            )
            content = resp["choices"][0]["message"]["content"]
            results[role] = {
                "ok": True,
                "model": rcfg["model"],
                "base_url": rcfg["base_url"],
                "reply_preview": content.strip()[:200],
            }
            print(f"  [LLM OK] {role} ({rcfg['model']}): {content.strip()[:120]}")
        except Exception as exc:
            results[role] = {"ok": False, "model": rcfg["model"], "base_url": rcfg["base_url"], "error": str(exc)}
            print(f"  [LLM FAIL] {role} ({rcfg['model']}): {exc}")
    return results


def test_b5_live_llm_collaboration(service: PlatformService) -> dict[str, Any]:
    orch = CollaborativeOrchestrator(service)
    with FixtureMockServer(FIXTURES_ROOT) as srv:
        res = orch.run_intake_pipeline(
            url="https://jobs.example.org/open",
            goal_text="采集该公司全部在招职位，每个岗位一条，需要职位名、工作地点和任职要求。",
            base_url_override=srv.base_url,
            constraints={"max_missing_require": 0.05, "terms": ["SQL"]},
            expected_jsonl_path=FIXTURES_ROOT / "jobs" / "expected.jsonl",
            fixtures_dir=FIXTURES_ROOT / "jobs",
            flow_version="v1_live_llm",
            use_llm=True,
            activate=False,
        )
        detail = service.workbench.get_session_detail(res["session_id"])
        print(
            f"  [B5 LIVE LLM] passed={res['dual_verify']['passed']} "
            f"dispatches={len(detail['dispatches'])} decisions={len(detail['decisions'])} "
            f"model_calls_in_runner={res['dual_verify']['zero_model_calls']}"
        )
        return {
            "passed": res["dual_verify"]["passed"],
            "session_id": res["session_id"],
            "dual_verify": res["dual_verify"],
            "decisions": [
                {"role": d["role"], "body": d["body"]} for d in detail["decisions"]
            ],
        }


def test_real_recruitment_sites(service: PlatformService) -> dict[str, Any]:
    """Probe real public sites from docs/reference/招聘渠道整理.xlsx using extracted templates + real probe/controller LLMs."""
    page_api_mod = _load_mod(ROOT / "agents/probe/templates/composite/page_json_api/v1/main.py", "live_page_api")
    beisen_mod = _load_mod(ROOT / "agents/probe/templates/composite/beisen_zhiye/v1/main.py", "live_beisen")
    feishu_mod = _load_mod(ROOT / "agents/probe/templates/composite/feishu_hire/v1/main.py", "live_feishu")

    site_checks: list[tuple[str, str, Any]] = [
        (
            "tencent_jobs",
            "https://careers.tencent.com/search.html",
            lambda: page_api_mod.probe_page_json_api(
                {
                    "list_endpoint": "https://careers.tencent.com/tencentcareer/api/post/Query",
                    "headers": {"Accept": "application/json", "User-Agent": "Mozilla/5.0"},
                    "query_template": {"language": "zh-cn", "area": "cn", "pageSize": 10},
                    "page_param": "pageIndex",
                    "start_page": 1,
                    "items_path": "Data.Posts",
                    "total_path": "Data.Count",
                    "id_field": "PostId",
                }
            ),
        ),
        (
            "heytea_jobs",
            "https://heytea.zhiye.com/jobs",
            lambda: beisen_mod.probe_beisen(
                {
                    "list_endpoint": "https://heytea.zhiye.com/api/Jobad/GetJobAdPageList",
                    "headers": {"User-Agent": "Mozilla/5.0"},
                    "page_size": 10,
                    "start_index": 0,
                    "payload_template": {"ClassificationOne": ["3"], "KeyWords": "", "SpecialType": 0, "PortalId": ""},
                }
            ),
        ),
        (
            "bambulab_jobs",
            "https://bambulab.jobs.feishu.cn/experienced",
            lambda: feishu_mod.probe_feishu_hire(
                {
                    "csrf_endpoint": "https://bambulab.jobs.feishu.cn/api/v1/csrf/token",
                    "list_endpoint": "https://bambulab.jobs.feishu.cn/api/v1/search/job/posts",
                    "csrf_payload": {"portal_entrance": 1},
                    "headers": {
                        "Origin": "https://bambulab.jobs.feishu.cn",
                        "Referer": "https://bambulab.jobs.feishu.cn/experienced/",
                        "website-path": "experienced",
                        "Portal-Channel": "saas-career",
                        "Portal-Platform": "pc",
                        "User-Agent": "Mozilla/5.0",
                    },
                    "limit": 10,
                    "payload_template": {"keyword": "", "portal_type": 6, "portal_entrance": 1},
                }
            ),
        ),
    ]

    orch = CollaborativeOrchestrator(service)
    probe_prompt = service.prompts.get_active_prompt("probe")["content"]
    ctrl_prompt = service.prompts.get_active_prompt("controller")["content"]

    outcomes: dict[str, Any] = {}
    for sid, entry_url, fn in site_checks:
        try:
            probe_out = fn()
            # Keep sample concise for LLM judgment
            evidence = {
                "source_id": sid,
                "entry_url": entry_url,
                "ok": probe_out.get("ok"),
                "runtime_level": probe_out.get("runtime_level"),
                "declared_total": probe_out.get("declared_total"),
                "first_page_count": len(probe_out.get("first_ids") or []),
                "second_page_count": len(probe_out.get("second_ids") or []),
                "unique_count": len(probe_out.get("unique_ids") or []),
                "issue": probe_out.get("issue"),
            }
            p_dec, p_bas = orch._call_llm_for_decision(
                "probe",
                probe_prompt,
                evidence,
                "探测完成。",
                str(evidence),
                use_llm=True,
            )
            c_dec, c_bas = orch._call_llm_for_decision(
                "controller",
                ctrl_prompt,
                {"probe_evidence": evidence, "probe_decision": p_dec, "probe_basis": p_bas},
                "已收到探测结论。",
                p_bas,
                use_llm=True,
            )
            outcomes[sid] = {
                "ok": bool(probe_out.get("ok")),
                "evidence": evidence,
                "probe_llm": {"decision": p_dec, "basis": p_bas},
                "controller_llm": {"decision": c_dec, "basis": c_bas},
            }
            print(
                f"  [REAL SITE OK] {sid} ({evidence['runtime_level']}, total={evidence['declared_total']}, unique_2pages={evidence['unique_count']})\n"
                f"     probe: {p_dec}\n     controller: {c_dec}"
            )
        except Exception as exc:
            outcomes[sid] = {"ok": False, "error": str(exc)}
            print(f"  [REAL SITE ERR] {sid}: {exc}")
    return outcomes


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="live_agents_") as tmp:
        svc = PlatformService(ROOT, data_dir=Path(tmp) / "data")
        print("=== 1. Testing all 7 LLM channels ===")
        channels = test_all_7_llm_channels(svc)
        print("\n=== 2. Testing B5 Live-LLM Multi-Agent Collaboration ===")
        b5 = test_b5_live_llm_collaboration(svc)
        print("\n=== 3. Testing Real Recruitment Sites (招聘渠道整理.xlsx) with Live Probe + Controller LLMs ===")
        real_sites = test_real_recruitment_sites(svc)

        report = {
            "generated_at": utc_now_iso(),
            "channels": channels,
            "b5_live_llm": b5,
            "real_sites": real_sites,
        }
        out = ROOT / "data" / "live_agents_report.json"
        write_json(out, report)
        print(f"\nLive agents report written to: {out}")
        all_channels_ok = all(v.get("ok") for v in channels.values())
        any_real_ok = any(v.get("ok") for v in real_sites.values())
        return 0 if (all_channels_ok and b5.get("passed") and any_real_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
