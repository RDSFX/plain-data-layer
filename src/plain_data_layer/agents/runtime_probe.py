"""Probe, JS-reverse, and local-incognito browser resume methods for CollaborativeOrchestrator."""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..runner.diagnostics import classify_http_response
from ..runner.utils import append_jsonl, extract_embedded_json, read_json, utc_now_iso, write_json
from .cdp_helper import build_local_incognito_instructions
from .config import get_resolved_role_config

logger = logging.getLogger(__name__)


def _rt() -> Any:
    """Resolve patchable helpers dynamically via runtime module so unittest.mock.patch targets work."""
    from . import runtime

    return runtime


class ProbeRuntimeMixin:
    """Mixin for CollaborativeOrchestrator."""

    def run_real_site_probe(
        self,
        session_id: str,
        ticket: dict[str, Any],
        *,
        entry_url: str,
        use_llm: bool = False,
        proxy_url: str | None = None,
        proxy_node_id: str | None = None,
        probe_llm_fn: Any | None = None,
        domain: str = "recruitment",
        user_guidance: str | None = None,
        goal_text: str | None = None,
        exclude_endpoints: list[str] | None = None,
        defer_js_discovery: bool = False,
    ) -> dict[str, Any]:
        """Actually probe an external URL over L0 HTTP and detect ATS / SPA / browser capability requirements."""
        out_dir = Path(ticket["out_dir"])
        _pver, prompt_text = self.wb.get_ticket_prompt("probe", ticket["ticket_id"])
        parsed_u = urlparse(entry_url)
        host = (parsed_u.hostname or "").lower()

        status, ctype, body = _rt()._safe_http_get(entry_url, proxy_url=proxy_url)
        title_m = re.search(r"<title[^>]*>(.*?)</title>", body, flags=re.I | re.S)
        page_title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else ""
        diag = classify_http_response(status, body, ctype)

        # Detect platform / ATS pattern from actual response & URL
        body_low = body.lower()
        is_mokahr = ("mokahr" in host) or ("mokahr" in body_low) or ("apply.careers.dji.com" in host)
        is_feishu = "jobs.feishu.cn" in host
        is_beisen = "zhiye.com" in host
        is_tencent = "careers.tencent.com" in host
        is_xiaomi = "hr.xiaomi.com" in host
        script_json_blocks = re.findall(r'<script\b[^>]*type\s*=\s*["\']application/json["\'][^>]*>', body, flags=re.I)

        # Case 1: Known L0 GET JSON site (Tencent) — verify real 2 pages!
        if is_tencent:
            st1, _, b1 = _rt()._safe_http_get(
                "https://careers.tencent.com/tencentcareer/api/post/Query?language=zh-cn&area=cn&pageIndex=1&pageSize=10"
            )
            st2, _, b2 = _rt()._safe_http_get(
                "https://careers.tencent.com/tencentcareer/api/post/Query?language=zh-cn&area=cn&pageIndex=2&pageSize=10"
            )
            d1 = json.loads(b1) if st1 == 200 else {}
            d2 = json.loads(b2) if st2 == 200 else {}
            posts1 = (d1.get("Data") or {}).get("Posts") or []
            posts2 = (d2.get("Data") or {}).get("Posts") or []
            ids1 = [str(p.get("PostId")) for p in posts1 if p.get("PostId")]
            ids2 = [str(p.get("PostId")) for p in posts2 if p.get("PostId")]
            unique_ids = list(dict.fromkeys(ids1 + ids2))
            total = (d1.get("Data") or {}).get("Count")
            ok = bool(ids1) and bool([i for i in ids2 if i not in set(ids1)])
            plan = {
                "ok": ok,
                "ready_for_build": ok,
                "entry_url": entry_url,
                "ats_detected": "tencent_career_api",
                "runtime_levels": {"list": "L0", "detail": "L0"},
                "required_capabilities": ["http"],
                "templates_used": ["probe/composite/page_json_api/v1"],
                "declared_total": total,
                "first_ids": ids1[:5],
                "second_ids": ids2[:5],
                "unique_2pages_count": len(unique_ids),
                "sample_item": posts1[0] if posts1 else None,
                "unresolved_limitations": [] if ok else ["腾讯列表接口未能取得两页不重复职位"],
                "site_config": {
                    "base_url": "https://careers.tencent.com",
                    "first_page_format": "json",
                    "page_endpoint": "/tencentcareer/api/post/Query?language=zh-cn&area=cn&pageSize=20",
                    "page_param": "pageIndex",
                    "offset_step": 20,
                    "items_path": "Data.Posts",
                    "total_path": "Data.Count",
                    "item_id_field": "PostId",
                    "details_required": False,
                    "pagination": {"mode": "offset_auto", "max_pages": 300},
                    "retry_timeout": 1,
                },
                "mapping_hint": {
                    "job_id": {"source": "list", "path": "PostId"},
                    "title": {"source": "list", "path": "RecruitPostName"},
                    "cities": {"source": "list", "path": "LocationName"},
                    "require": {"source": "list", "path": "Responsibility"},
                },
            }
            write_json(out_dir / "plan.json", plan)
            dec, bas = self._call_llm_for_decision(
                "probe",
                prompt_text,
                plan,
                f"腾讯招聘列表接口可在 L0 独立复现（声明总数 {total}，两页去重 {len(unique_ids)} 条）。",
                "通过 page_json_api/v1 验证第 1、2 页返回不重复 PostId，无需浏览器。",
                use_llm,
            )
            rec = self.wb.record_decision(
                session_id, role="probe", ticket_id=ticket["ticket_id"], decision=dec, basis=bas, artifact_refs=[str(out_dir / "plan.json")]
            )
            return {"plan": plan, "decision": rec}

        # Case 1B: Feishu Hire (*.jobs.feishu.cn) -> Direct L1 CSRF handshake + POST /api/v1/search/job/posts!
        if is_feishu:
            import http.cookiejar
            path_segs = [p for p in parsed_u.path.strip("/").split("/") if p]
            portal = path_segs[0] if path_segs else "index"
            base_u = f"{parsed_u.scheme}://{parsed_u.netloc}"
            cj = http.cookiejar.CookieJar()
            op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
            csrf_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "website-path": portal,
                "Origin": base_u,
                "Referer": entry_url,
            }
            try:
                creq = urllib.request.Request(f"{base_u}/api/v1/csrf/token", data=b"{}", headers=csrf_headers, method="POST")
                with op.open(creq, timeout=15) as cr:
                    ctext = json.loads(cr.read().decode("utf-8", errors="replace"))
                tok = (ctext.get("data") or {}).get("token")
                if not tok:
                    for ck in cj:
                        if ck.name == "atsx-csrf-token":
                            tok = ck.value
                            break
                if tok:
                    csrf_headers["x-csrf-token"] = str(tok)

                def _feishu_page(off: int) -> dict[str, Any]:
                    b = json.dumps({"portal_type": 2, "limit": 20, "offset": off, "keyword": "", "job_category_id_list": [], "location_code_list": []}).encode("utf-8")
                    rq = urllib.request.Request(f"{base_u}/api/v1/search/job/posts", data=b, headers=csrf_headers, method="POST")
                    with op.open(rq, timeout=15) as rr:
                        return json.loads(rr.read().decode("utf-8", errors="replace"))

                f1 = _feishu_page(0)
                f2 = _feishu_page(20)
                posts1 = (f1.get("data") or {}).get("job_post_list") or []
                posts2 = (f2.get("data") or {}).get("job_post_list") or []
                total_f = (f1.get("data") or {}).get("count")
                ids1 = [str(p.get("id")) for p in posts1 if p.get("id")]
                ids2 = [str(p.get("id")) for p in posts2 if p.get("id")]
                p2_ok = bool(ids1) and (bool(set(ids2) - set(ids1)) or (total_f is not None and len(ids1) >= int(total_f)))
                if p2_ok:
                    site_cfg = {
                        "base_url": base_u,
                        "entry_url": entry_url,
                        "http_method": "POST",
                        "first_page_format": "json",
                        "page_endpoint": "/api/v1/search/job/posts",
                        "request_headers": {
                            "Content-Type": "application/json",
                            "Accept": "application/json",
                            "website-path": portal,
                            "Origin": base_u,
                            "Referer": entry_url,
                        },
                        "csrf_handshake": {
                            "endpoint": "/api/v1/csrf/token",
                            "method": "POST",
                            "body": {},
                            "headers": {"website-path": portal, "Origin": base_u, "Referer": entry_url},
                            "token_path": "data.token",
                            "cookie_name": "atsx-csrf-token",
                            "header_name": "x-csrf-token",
                        },
                        "request_body_template": {"portal_type": 2, "limit": 20, "offset": 0, "keyword": "", "job_category_id_list": [], "location_code_list": []},
                        "offset_body_key": "offset",
                        "offset_step": 20,
                        "items_path": "data.job_post_list",
                        "total_path": "data.count",
                        "item_id_field": "id",
                        "details_required": False,
                        "pagination": {"mode": "offset_auto", "max_pages": 200},
                        "retry_timeout": 1,
                    }
                    mapping_hint = {
                        "job_id": {"source": "list", "path": "id"},
                        "title": {"source": "list", "path": "title"},
                        "cities": {"source": "list", "path": "city_list"},
                        "require": {"source": "list", "path": "requirement", "fallback_source": "list", "fallback_path": "description"},
                    }
                    plan = {
                        "ok": True,
                        "ready_for_build": True,
                        "entry_url": entry_url,
                        "ats_detected": "feishu_hire",
                        "templates_used": ["probe/composite/feishu_hire/v1"],
                        "runtime_levels": {"list": "L1", "detail": "inline_in_list"},
                        "required_capabilities": ["http", "http_session"],
                        "declared_total": total_f,
                        "first_ids": ids1[:5],
                        "second_ids": ids2[:5],
                        "unique_2pages_count": len(dict.fromkeys(ids1 + ids2)),
                        "sample_item": posts1[0] if posts1 else None,
                        "site_config": site_cfg,
                        "mapping_hint": mapping_hint,
                        "unresolved_limitations": [],
                    }
                    write_json(out_dir / "plan.json", plan)
                    dec, bas = self._call_llm_for_decision(
                        "probe",
                        prompt_text,
                        plan,
                        f"飞书招聘接口在 L1 CSRF 会话下验证通过（声明总数 {total_f}，两页去重 {plan['unique_2pages_count']} 条），无需浏览器，交采集开发。",
                        f"通过 feishu_hire/v1 完成 /api/v1/csrf/token 握手并验证 offset=0/20 两页不重复，portal={portal}。",
                        use_llm,
                    )
                    rec = self.wb.record_decision(
                        session_id, role="probe", ticket_id=ticket["ticket_id"], decision=dec, basis=bas, artifact_refs=[str(out_dir / "plan.json")]
                    )
                    return {"plan": plan, "decision": rec}
            except Exception:
                logger.debug("Failed loading cached probe plan for ticket=%s", ticket.get("ticket_id"), exc_info=True)

        # Case 2: MokaHR SPA OR any L0-unreadable SPA -> High-cap Chrome CDP + full L0/L2 downgrade ladder!
        if is_mokahr or status != 200 or len(script_json_blocks) == 0:
            def _probe_progress(msg: str) -> None:
                self.wb.update_session_status(session_id, status="running", active_role="probe", progress_message=msg)

            active_proxy_url = proxy_url
            active_proxy_node_id = proxy_node_id
            node_failover_attempts: list[dict[str, Any]] = []

            _probe_progress(f"L0 静态响应无法直接提取（HTTP {status}），启动高配有头 Chrome CDP 并执行 L0/L1/L2 降级实测...")
            cdp_res = _rt().run_full_downgrade_probe(
                entry_url,
                is_mokahr=is_mokahr,
                wait_sec=12.0,
                proxy_url=active_proxy_url,
                progress_cb=_probe_progress,
                domain=domain,
                exclude_endpoints=exclude_endpoints,
            )

            # Automatic proxy-node failover: if direct/current exit hit block/error, rotate through enabled sing-box nodes.
            # When HTTP 200 & diagnostic==ok but 0 items, try probe ReAct source/request inspection FIRST before burning proxy failovers or pausing!
            diag_cat_first = (cdp_res.get("diagnostic") or {}).get("category") or "probe_blocked"
            if not cdp_res.get("ok") and cdp_res.get("page_status") == 200 and diag_cat_first == "ok":
                react_zero = self._run_probe_react_fallback(
                    session_id,
                    ticket,
                    entry_url=entry_url,
                    partial_plan={
                        "page_title": cdp_res.get("page_title"),
                        "captured_item_count": 0,
                        "declared_total": None,
                        "captured_apis": cdp_res.get("captured_apis") or [],
                        "observed_requests": cdp_res.get("observed_requests") or [],
                        "ssr_candidates": cdp_res.get("ssr_candidates") or [],
                        "html_table_candidate": cdp_res.get("html_table_candidate"),
                        "page_html_snippet": cdp_res.get("page_html_snippet") or "",
                        "downgrade_attempts": cdp_res.get("downgrade_attempts") or [],
                        "sample_item": None,
                        "unresolved_limitations": ["云端 Chrome 访问 HTTP 200 但未自动捕获到列表 API，请基于全量请求清单与 HTML 源码排查接口、SSR 状态或表格。"],
                    },
                    use_llm=use_llm,
                    proxy_url=active_proxy_url,
                    llm_fn=probe_llm_fn,
                    user_guidance=user_guidance,
                )
                if react_zero is not None:
                    write_json(out_dir / "plan.json", react_zero)
                    rec = self.wb.record_decision(
                        session_id,
                        role="probe",
                        ticket_id=ticket["ticket_id"],
                        decision=f"0 记录后经 probe ReAct 探索成功复现数据（第 1 页 {react_zero.get('page1_count')} 条、第 2 页 {react_zero.get('page2_count')} 条），交采集开发。",
                        basis=f"通过请求日志与源码分析定位数据入口并经 verify_two_pages 验证通过（level={react_zero.get('used_level', 'L0')}）。",
                        artifact_refs=[str(out_dir / "plan.json")],
                    )
                    return {"plan": react_zero, "decision": rec}

            if not cdp_res.get("ok"):
                diag_cat = diag_cat_first
                node_failover_attempts.append(
                    {
                        "node_id": active_proxy_node_id or "cloud-direct",
                        "proxy_url": active_proxy_url,
                        "ok": False,
                        "diagnostic": diag_cat,
                        "captured_item_count": int(cdp_res.get("captured_item_count") or 0),
                    }
                )
                failover_nodes = self._list_failover_proxy_nodes(exclude_proxy_url=active_proxy_url)[:4]
                for fn in failover_nodes:
                    fn_id = fn["node_id"]
                    fn_name = fn.get("name") or fn_id
                    fn_proxy = fn["proxy_url"]
                    _probe_progress(f"当前出口受阻（{diag_cat}），自动切换云端代理节点【{fn_name}】重试探测...")
                    alt_res = _rt().run_full_downgrade_probe(
                        entry_url,
                        is_mokahr=is_mokahr,
                        wait_sec=12.0,
                        proxy_url=fn_proxy,
                        source_label=f"cloud_headed_chrome_via_{fn_id}",
                        progress_cb=_probe_progress,
                        domain=domain,
                        exclude_endpoints=exclude_endpoints,
                    )
                    alt_diag = (alt_res.get("diagnostic") or {}).get("category") or ("ok" if alt_res.get("ok") else "probe_blocked")
                    node_failover_attempts.append(
                        {
                            "node_id": fn_id,
                            "node_name": fn_name,
                            "proxy_url": fn_proxy,
                            "ok": bool(alt_res.get("ok")),
                            "diagnostic": alt_diag,
                            "captured_item_count": int(alt_res.get("captured_item_count") or 0),
                        }
                    )
                    if alt_res.get("ok"):
                        cdp_res = alt_res
                        active_proxy_url = fn_proxy
                        active_proxy_node_id = fn_id
                        break

            if cdp_res.get("ok"):
                attempts = cdp_res.get("downgrade_attempts") or []
                attempts_summary = "；".join(
                    f"[{a.get('level')}] {a.get('reason', '')}" for a in attempts if a.get("reason")
                )
                l0_win = cdp_res.get("l0_downgrade")
                l2_ok = bool(cdp_res.get("l2_headless_ok"))
                chosen = cdp_res.get("chosen_level") or "L3_headed_chrome_cdp"

                # Subcase 2A: Successfully downgraded captured GET/POST XHR API all the way to pure L0/L1 HTTP!
                if l0_win and l0_win.get("ok") and l0_win.get("site_config"):
                    lvl = str(l0_win.get("used_level") or "L0")
                    det_verified = bool(l0_win.get("detail_verified"))
                    req_caps = ["http", "http_session"] if lvl == "L1" else ["http"]
                    tpls = ["probe/basic/cdp_observe/v1", "probe/basic/interactive_page_detail_diff/v1"]
                    tpls.append("probe/composite/csrf_auto_downgrade/v1" if lvl == "L1" else "probe/composite/page_json_api/v1")
                    sc_out = dict(l0_win["site_config"])
                    if active_proxy_node_id:
                        sc_out["preferred_proxy_node_id"] = active_proxy_node_id
                    plan = {
                        "ok": True,
                        "ready_for_build": True,
                        "goal_text": (goal_text or "").strip(),
                        "user_guidance": (user_guidance or "").strip(),
                        "exclude_endpoints": list(exclude_endpoints or []),
                        "probe_verified_via_cdp": True,
                        "downgraded_to_l0": True,
                        "used_level": lvl,
                        "detail_verified": det_verified,
                        "proxy_node_id": active_proxy_node_id,
                        "proxy_url": active_proxy_url,
                        "node_failover_attempts": node_failover_attempts,
                        "entry_url": entry_url,
                        "ats_detected": "xhr_downgraded_l1_csrf" if lvl == "L1" else "xhr_downgraded_l0",
                        "templates_used": tpls,
                        "runtime_levels": {"list": lvl, "detail": lvl if det_verified else "inline_in_list"},
                        "required_capabilities": req_caps,
                        "browser": cdp_res.get("browser"),
                        "page_title": cdp_res.get("page_title"),
                        "captured_item_count": l0_win.get("page1_count"),
                        "page2_item_count": l0_win.get("page2_count"),
                        "first_ids": l0_win.get("first_ids") or cdp_res.get("first_ids", []),
                        "second_ids": l0_win.get("second_ids") or cdp_res.get("second_ids", []),
                        "unique_2pages_count": l0_win.get("unique_2pages_count") or cdp_res.get("unique_2pages_count", 0),
                        "explored_nav_steps": cdp_res.get("explored_nav_steps", []),
                        "page2_verified": True,
                        "declared_total": l0_win.get("declared_total"),
                        "captured_apis": cdp_res.get("captured_apis", []),
                        "encrypted_apis": cdp_res.get("encrypted_apis", []),
                        "observed_requests": cdp_res.get("observed_requests", []),
                        "page_html_snippet": cdp_res.get("page_html_snippet", ""),
                        "downgrade_attempts": attempts,
                        "sample_item": l0_win.get("sample_item"),
                        "item_id_field": l0_win.get("item_id_field"),
                        "inferred_fields": l0_win.get("inferred_fields"),
                        "site_config": sc_out,
                        "mapping_hint": l0_win.get("mapping_hint") or {},
                        "unresolved_limitations": [],
                    }
                    write_json(out_dir / "plan.json", plan)
                    node_note = f"（通过自动切换出口节点 {active_proxy_node_id}）" if active_proxy_node_id else ""
                    fb_dec = f"高配抓包{node_note}后成功降级至 {lvl} 纯 HTTP（{l0_win.get('method')}{' + 会话/CSRF' if lvl == 'L1' else ''}{' + 详情接口' if det_verified else ''}）：第 1 页 {l0_win.get('page1_count')} 条、第 2 页 {l0_win.get('page2_count')} 条（不重复），运行期无需浏览器，交采集开发。"
                    fb_bas = attempts_summary
                    dec, bas = self._call_llm_for_decision("probe", prompt_text, plan, fb_dec, fb_bas, use_llm)
                    dec_low = (dec or "").strip().lower()
                    probe_rejected = (
                        dec_low.startswith("blocked")
                        or dec_low.startswith("reject")
                        or "不符合目标" in dec
                        or "不匹配" in dec
                        or "并非目标" in dec
                        or "目标不符" in dec
                    )
                    if probe_rejected:
                        rejected_ep = f"{sc_out.get('base_url', '')}{sc_out.get('page_endpoint', '')}"
                        plan["ready_for_build"] = False
                        plan["downgraded_to_l0"] = False
                        plan["rejected_endpoint"] = rejected_ep
                        plan["unresolved_limitations"] = list(plan.get("unresolved_limitations") or []) + [bas or f"探测判定候选接口 {rejected_ep} 不符合目标。"]
                        write_json(out_dir / "plan.json", plan)
                        rec = self.wb.record_decision(
                            session_id, role="probe", ticket_id=ticket["ticket_id"], decision=dec, basis=bas, artifact_refs=[str(out_dir / "plan.json")]
                        )
                        if defer_js_discovery:
                            return {"plan": plan, "decision": rec}
                        react_guidance = (
                            f"{(user_guidance or goal_text or '').strip()}；"
                            f"上一候选接口 {rejected_ep} 已被判定不符合用户目标（{(bas or '')[:160]}），"
                            "请避开该接口及 exclude_endpoints，从全量请求日志（observed_requests）、JS 数据脚本（如 var xxx=[...]）或页面源码中定位真正符合目标的免登录公开接口。"
                        ).lstrip("；")
                        react_plan = self._run_probe_react_fallback(
                            session_id,
                            ticket,
                            entry_url=entry_url,
                            partial_plan=plan,
                            use_llm=use_llm,
                            proxy_url=active_proxy_url,
                            llm_fn=probe_llm_fn,
                            user_guidance=react_guidance,
                        )
                        if react_plan is not None and react_plan.get("ready_for_build") is True:
                            write_json(out_dir / "plan.json", react_plan)
                            rec2 = self.wb.record_decision(
                                session_id,
                                role="probe",
                                ticket_id=ticket["ticket_id"],
                                decision=f"排除不符接口后经 probe ReAct 探索成功定位目标数据（第 1 页 {react_plan.get('page1_count')} 条、第 2 页 {react_plan.get('page2_count')} 条），交采集开发。",
                                basis=f"通过 http_probe + verify_two_pages 验证通过（level={react_plan.get('used_level', 'L0')}）。",
                                artifact_refs=[str(out_dir / "plan.json")],
                            )
                            return {"plan": react_plan, "decision": rec2}
                        return {"plan": plan, "decision": rec}
                    rec = self.wb.record_decision(
                        session_id, role="probe", ticket_id=ticket["ticket_id"], decision=dec, basis=bas, artifact_refs=[str(out_dir / "plan.json")]
                    )
                    return {"plan": plan, "decision": rec}

                # Subcase 2B: MokaHR SPA (either downgraded to L2 headless Chrome + JS inject, OR proven L3 headed Chrome + JS inject)
                if is_mokahr:
                    declared_total = cdp_res.get("declared_total")
                    p1_cnt = int(cdp_res.get("captured_item_count") or 0)
                    p2_cnt = int(cdp_res.get("page2_item_count") or 0)
                    p2_ok = bool(cdp_res.get("page2_verified")) or (declared_total is not None and p1_cnt >= declared_total)
                    use_headless = l2_ok
                    req_caps = ["http", "headless_browser"] if use_headless else ["http", "headed_cdp"]
                    list_lvl = "L2_headless_chrome_js_inject" if use_headless else "L3_headed_chrome_js_inject"
                    site_cfg = {
                        "collection_mode": "mokahr_cdp",
                        "headless": use_headless,
                        "base_url": entry_url.split("#", 1)[0].rstrip("/"),
                        "entry_url": entry_url,
                        "page_url_template": cdp_res.get("page_url_template"),
                        "detail_url_template": cdp_res.get("detail_url_template", ""),
                        "page_size": 30,
                        "item_id_field": "id",
                        "details_required": False,
                        "pagination": {"mode": "hash_route_page", "max_pages": 40},
                        "wait_batch_sec": 15.0,
                        "delay_sec": 0.35,
                    }
                    plan = {
                        "ok": True,
                        "ready_for_build": p2_ok,
                        "probe_verified_via_cdp": True,
                        "js_inject_decrypt_verified": bool(cdp_res.get("js_inject_decrypt_verified")),
                        "entry_url": entry_url,
                        "ats_detected": "mokahr_spa",
                        "templates_used": ["probe/composite/mokahr_spa/v1"],
                        "runtime_levels": {"list": list_lvl, "detail": "inline_in_list" if cdp_res.get("has_inline_description") else list_lvl},
                        "required_capabilities": req_caps,
                        "browser": cdp_res.get("browser"),
                        "page_title": cdp_res.get("page_title"),
                        "captured_item_count": p1_cnt,
                        "page2_item_count": p2_cnt,
                        "page2_verified": p2_ok,
                        "first_ids": cdp_res.get("first_ids", []),
                        "second_ids": cdp_res.get("second_ids", []),
                        "unique_2pages_count": cdp_res.get("unique_2pages_count", p1_cnt),
                        "declared_total": declared_total,
                        "has_inline_description": cdp_res.get("has_inline_description", False),
                        "captured_apis": cdp_res.get("captured_apis", []),
                        "encrypted_apis": cdp_res.get("encrypted_apis", []),
                        "downgrade_attempts": attempts,
                        "sample_item": cdp_res.get("sample_item"),
                        "site_config": site_cfg,
                        "mapping_hint": cdp_res.get("mapping_hint") or {},
                        "unresolved_limitations": [] if p2_ok else ["MokaHR 首屏已捕获但第 2 页哈希翻页未返回新职位，需复核分页规则。"],
                    }
                    write_json(out_dir / "plan.json", plan)
                    mode_desc = "L2 无头 Google Chrome + JS 注入解密" if use_headless else "L3 有头 Google Chrome + JS 注入解密"
                    fb_dec = (
                        f"已完成 L0/L2/L3 阶梯降级实测，选定最小依赖【{mode_desc}】：首屏 {p1_cnt} 条、第 2 页 {p2_cnt} 条（不重复，声明总数 {declared_total}），交采集开发建包。"
                        if p2_ok
                        else f"Chrome CDP 首屏捕获 {p1_cnt} 条，但第 2 页翻页未验证通过。"
                    )
                    fb_bas = attempts_summary or f"浏览器 {cdp_res.get('browser')} 访问 {entry_url} 成功。"
                    dec, bas = self._call_llm_for_decision("probe", prompt_text, plan, fb_dec, fb_bas, use_llm)
                    rec = self.wb.record_decision(
                        session_id, role="probe", ticket_id=ticket["ticket_id"], decision=dec, basis=bas, artifact_refs=[str(out_dir / "plan.json")]
                    )
                    return {"plan": plan, "decision": rec}

                # Subcase 2C: Non-MokaHR SPA where L0 failed — try probe ReAct tool loop before blocking
                plan = {
                    "ok": True,
                    "ready_for_build": False,
                    "probe_verified_via_cdp": True,
                    "js_inject_decrypt_verified": bool(cdp_res.get("js_inject_decrypt_verified")),
                    "entry_url": entry_url,
                    "ats_detected": "spa_xhr_captured",
                    "templates_used": ["probe/basic/cdp_observe/v1"],
                    "runtime_levels": {"list": chosen, "detail": "unverified"},
                    "required_capabilities": ["http", "headless_browser" if l2_ok else "headed_cdp"],
                    "browser": cdp_res.get("browser"),
                    "page_title": cdp_res.get("page_title"),
                    "captured_item_count": cdp_res.get("captured_item_count"),
                    "declared_total": cdp_res.get("declared_total"),
                    "captured_apis": cdp_res.get("captured_apis", []),
                    "encrypted_apis": cdp_res.get("encrypted_apis", []),
                    "downgrade_attempts": attempts,
                    "sample_item": cdp_res.get("sample_item"),
                    "mapping_hint": cdp_res.get("mapping_hint") or {},
                    "unresolved_limitations": [
                        f"已完成 L0/L2/L3 降级实测（首屏 {cdp_res.get('captured_item_count')} 条），但该 SPA 翻页参数尚未自动确认，需补充翻页规则后进入采集开发。"
                    ],
                }
                react_plan = self._run_probe_react_fallback(
                    session_id,
                    ticket,
                    entry_url=entry_url,
                    partial_plan=plan,
                    use_llm=use_llm,
                    proxy_url=active_proxy_url,
                    llm_fn=probe_llm_fn,
                    user_guidance=user_guidance,
                )
                if react_plan is not None:
                    plan = react_plan
                    write_json(out_dir / "plan.json", plan)
                    rec = self.wb.record_decision(
                        session_id,
                        role="probe",
                        ticket_id=ticket["ticket_id"],
                        decision=f"probe ReAct 探索成功复现两页不重复数据（第 1 页 {plan.get('page1_count')} 条、第 2 页 {plan.get('page2_count')} 条，声明总数 {plan.get('declared_total')}），交采集开发。",
                        basis=f"通过 http_probe + verify_two_pages 验证 site_config（level={plan.get('used_level', 'L0')}）。",
                        artifact_refs=[str(out_dir / "plan.json")],
                    )
                    return {"plan": plan, "decision": rec}
                write_json(out_dir / "plan.json", plan)
                fb_dec = f"已完成 L0/L2/L3 接口与无头降级实测（捕获首屏 {cdp_res.get('captured_item_count')} 条），暂需补充翻页规则。"
                fb_bas = attempts_summary or f"浏览器 {cdp_res.get('browser')} 访问 {entry_url} 成功。"
                rec = self.wb.record_decision(
                    session_id, role="probe", ticket_id=ticket["ticket_id"], decision=fb_dec, basis=fb_bas, artifact_refs=[str(out_dir / "plan.json")]
                )
                return {"plan": plan, "decision": rec}

            # Cloud headed Chrome CDP could NOT access URL or captured 0 items -> REQUEST USER LOCAL INCOGNITO CHROME!
            local_req = build_local_incognito_instructions(entry_url)
            fail_reason = cdp_res.get("error") or cdp_res.get("nav_error") or (
                f"云端有头 Google Chrome 访问返回 HTTP {cdp_res.get('page_status')}（诊断={cdp_res.get('diagnostic', {}).get('category')}，捕获记录数={cdp_res.get('captured_item_count', 0)}）"
            )
            plan = {
                "ok": False,
                "ready_for_build": False,
                "needs_local_browser": True,
                "entry_url": entry_url,
                "ats_detected": "mokahr_spa" if is_mokahr else "unknown_spa",
                "cloud_cdp_result": cdp_res,
                "node_failover_attempts": node_failover_attempts,
                "local_browser_request": local_req,
                "runtime_levels": {"list": "L3_local_incognito_cdp_requested", "detail": "unverified"},
                "required_capabilities": ["http", "headed_cdp", "local_incognito_cdp"],
                "unresolved_limitations": [
                    f"云端直连及 {max(0, len(node_failover_attempts) - 1)} 个自动切换的代理节点均未能通过有头 Google Chrome CDP 获取有效数据：{fail_reason}。",
                    "已请求接入用户本地 Google Chrome（无痕模式 --incognito）继续探测。",
                ],
            }
            write_json(out_dir / "plan.json", plan)
            fb_dec = "云端有头 Chrome CDP 无法访问或未抓到目标数据，请求接入用户本地无痕模式 Google Chrome 继续探测。"
            fb_bas = f"{fail_reason}。请在本机以 --incognito 无痕模式启动 Chrome 并接入 CDP 后点击继续探测。"
            dec, bas = self._call_llm_for_decision("probe", prompt_text, plan, fb_dec, fb_bas, use_llm)
            rec = self.wb.record_decision(
                session_id, role="probe", ticket_id=ticket["ticket_id"], decision=dec, basis=bas, artifact_refs=[str(out_dir / "plan.json")]
            )
            # Emit structured local_browser_request event for the Workbench UI!
            append_jsonl(
                self.wb._sdir(session_id) / "events.jsonl",
                {
                    "type": "local_browser_request",
                    "timestamp": utc_now_iso(),
                    "data": {
                        "ticket_id": ticket["ticket_id"],
                        "reason": fail_reason,
                        **local_req,
                    },
                },
            )
            return {"plan": plan, "decision": rec}

        # Case 3: Other real external URL — honest L0 probe report (never fabricate mock data!)
        limitation = (
            f"对真实入口 {entry_url} 执行 L0 HTTP 实测返回 HTTP {status}（诊断={diag['category']}，标题='{page_title}'，长度={len(body)}B，内嵌 JSON 块={len(script_json_blocks)} 个）。"
        )
        if is_feishu:
            hint = "识别为飞书招聘（*.jobs.feishu.cn），需通过 probe/composite/feishu_hire/v1 执行 L1 CSRF 会话握手并配置具体 portal 路径。"
        elif is_beisen:
            hint = "识别为北森招聘（*.zhiye.com），需通过 probe/composite/beisen_zhiye/v1 探测 GetJobAdPageList POST 接口参数。"
        elif is_xiaomi:
            hint = "识别为小米招聘，需通过 probe/composite/page_json_api/v1 探测 searchJobPage 接口。"
        else:
            hint = "未在 L0 静态响应中自动定位到可直接复现的职位列表接口，需要 CDP 抓包定位列表/详情 API 与翻页参数。"

        plan = {
            "ok": False,
            "ready_for_build": False,
            "entry_url": entry_url,
            "http_status_l0": status,
            "diagnostic": diag,
            "page_title": page_title,
            "body_length": len(body),
            "embedded_json_blocks": len(script_json_blocks),
            "runtime_levels": {"list": "unverified", "detail": "unverified"},
            "required_capabilities": ["http", "headless_browser"],
            "unresolved_limitations": [limitation, hint],
        }
        react_plan = self._run_probe_react_fallback(
            session_id,
            ticket,
            entry_url=entry_url,
            partial_plan=plan,
            use_llm=use_llm,
            proxy_url=proxy_url,
            llm_fn=probe_llm_fn,
            user_guidance=user_guidance,
        )
        if react_plan is not None:
            plan = react_plan
            write_json(out_dir / "plan.json", plan)
            rec = self.wb.record_decision(
                session_id,
                role="probe",
                ticket_id=ticket["ticket_id"],
                decision=f"probe ReAct 探索成功复现两页不重复数据（第 1 页 {plan.get('page1_count')} 条、第 2 页 {plan.get('page2_count')} 条），交采集开发。",
                basis=f"通过 http_probe + verify_two_pages 验证 site_config（level={plan.get('used_level', 'L0')}）。",
                artifact_refs=[str(out_dir / "plan.json")],
            )
            return {"plan": plan, "decision": rec}

        write_json(out_dir / "plan.json", plan)
        rec = self.wb.record_decision(
            session_id,
            role="probe",
            ticket_id=ticket["ticket_id"],
            decision="探测暂未通过：尚未取得可独立复现的真实列表/详情接口样本，不进入采集开发。",
            basis=f"{limitation} {hint}",
            artifact_refs=[str(out_dir / "plan.json")],
        )
        return {"plan": plan, "decision": rec}

    def _run_probe_react_fallback(
        self,
        session_id: str,
        ticket: dict[str, Any],
        *,
        entry_url: str,
        partial_plan: dict[str, Any],
        use_llm: bool,
        proxy_url: str | None = None,
        llm_fn: Any | None = None,
        user_guidance: str | None = None,
    ) -> dict[str, Any] | None:
        """Invoke probe ReAct tool loop when deterministic probing cannot confirm pagination."""
        probe_llm_cfg = None
        if llm_fn is not None:
            can_loop = True
        elif use_llm:
            try:
                probe_llm_cfg = get_resolved_role_config(self.service.llm_config_path, "probe")
                can_loop = True
            except ValueError:
                can_loop = False
        else:
            can_loop = False
        if not can_loop:
            return None

        out_dir = Path(ticket["out_dir"])
        ctx_file = out_dir / "captured_context.json"
        avail_tpls = []
        try:
            t_idx = self.service.templates.list_templates("probe")
            for k in ("composite", "basic"):
                for item in t_idx.get(k) or []:
                    vers = item.get("versions") or []
                    summary = vers[-1].get("summary", "") if vers else ""
                    avail_tpls.append({"kind": k, "name": item.get("name"), "version": item.get("latest_version"), "summary": summary[:120]})
        except Exception:
            logger.debug("Failed listing probe templates for react fallback", exc_info=True)
        compact_apis = []
        for a in (partial_plan.get("captured_apis") or [])[:10]:
            if not isinstance(a, dict):
                continue
            si = a.get("sample_item") if isinstance(a.get("sample_item"), dict) else {}
            compact_apis.append({
                "method": a.get("method"),
                "url": a.get("url"),
                "item_count": a.get("item_count"),
                "declared_total": a.get("declared_total"),
                "sample_keys": list(si.keys())[:12],
            })
        obs_list = (partial_plan.get("observed_requests") or [])[:30]
        obs_lines = "\n".join(
            f"  - {r.get('method')} {r.get('status')} {r.get('resource_type')} {r.get('url')}"
            for r in obs_list
            if isinstance(r, dict)
        )
        api_lines = "\n".join(
            f"  - {a['method']} {a['url']} (items={a['item_count']}, total={a['declared_total']}, keys={a['sample_keys']})"
            for a in compact_apis
        )
        tpl_lines = "\n".join(
            f"  - {t['kind']}/{t['name']}@{t['version']}: {t['summary']}"
            for t in avail_tpls[:14]
        )
        compact_ctx = {
            "entry_url": entry_url,
            "goal_text": partial_plan.get("goal_text") or "",
            "page_title": partial_plan.get("page_title"),
            "captured_item_count": partial_plan.get("captured_item_count"),
            "declared_total": partial_plan.get("declared_total"),
            "captured_apis": compact_apis,
            "observed_requests": obs_list,
            "ssr_candidates": (partial_plan.get("ssr_candidates") or [])[:5],
            "html_table_candidate": partial_plan.get("html_table_candidate"),
            "page_html_snippet": (partial_plan.get("page_html_snippet") or "")[:1800],
            "downgrade_attempts": partial_plan.get("downgrade_attempts") or [],
            "unresolved_limitations": partial_plan.get("unresolved_limitations") or [],
            "user_guidance": (user_guidance or "").strip(),
            "exclude_endpoints": list(partial_plan.get("exclude_endpoints") or []),
            "available_templates": avail_tpls,
        }
        write_json(ctx_file, compact_ctx)
        self.wb.update_session_status(
            session_id,
            status="running",
            active_role="probe",
            progress_message="常规降级未确认数据入口或翻页规则，正在启动 probe ReAct 工具环探索...",
        )
        _, probe_prompt = self.wb.get_ticket_prompt("probe", ticket["ticket_id"])
        guidance_line = (
            f"\n用户补充要求（高优先级约束，请据此筛选或定位接口）：{user_guidance.strip()}\n"
            if (user_guidance or "").strip()
            else ""
        )
        excl_line = (
            f"已排除端点：{json.dumps(list(partial_plan.get('exclude_endpoints') or []), ensure_ascii=False)}\n"
            if partial_plan.get("exclude_endpoints")
            else ""
        )
        inline_digest = (
            f"【已捕获 API 摘要（无需再逐行 read_file）】\n{api_lines or '  （无）'}\n"
            f"【已观测请求摘要（最多 30 条）】\n{obs_lines or '  （无）'}\n"
            f"{excl_line}"
            f"【可用通用模板】\n{tpl_lines or '  （无）'}\n"
        )
        loop_res = _rt().run_agent_tool_loop(
            project_root=self.root,
            session_dir=self.wb._sdir(session_id),
            role="probe",
            ticket=ticket,
            prompt_text=probe_prompt,
            user_task_message=(
                f"请为 `{entry_url}` 找到真正符合目标且可独立复现的最轻数据方案。{guidance_line}\n"
                f"目标：`{partial_plan.get('goal_text') or '未指定'}` | 标题：`{partial_plan.get('page_title') or ''}`\n"
                f"{inline_digest}\n"
                f"（完整精简上下文已存 `{ctx_file}`，通常无需翻页读取。）\n"
                "你有充分自主权选择工具：\n"
                "- 当首屏 XHR 只有无关栏目或数据通过 WebSocket 推送时，可调用 `search_page_scripts` / `fetch_script_snippet` 从前端 JS 中发现公开 REST API、静态快照脚本（如 `var newest=[...]`）及所需静态请求头（如 `x-app-id` / `x-version`）；\n"
                "- 需要参数骨架或常见踩坑提示时，可调用 `inspect_template` 查看 `static_header_json_api`、`item_cursor_stream`、`offset_skip_take_api`、`ssr_html_list`、`js_data_script_feed` 等模板；\n"
                "- 用 `http_probe`（支持 GET/POST/Form/JSONP/bootstrap_url Cookie 预热）验证候选接口与业务相关性；\n"
                "- 确认方案后调用 `verify_two_pages`（支持 `page`/`offset_auto`/`offset_query`/`item_cursor`/`cursor`/`embedded_json`/`html_table` 及顶层数组）实测并落盘 `out/plan.json`；\n"
                "- 成功后调用 `finish_task(status='ok', ...)`；确无可达公开源时诚实调用 `finish_task(status='blocked', ...)`。"
            ),
            llm_cfg=probe_llm_cfg,
            llm_fn=llm_fn,
            max_steps=max(1, int((probe_llm_cfg or {}).get("max_steps") or 24)),
            proxy_url=proxy_url,
        )
        plan_file = out_dir / "plan.json"
        if plan_file.exists():
            try:
                loaded = read_json(plan_file)
                if isinstance(loaded, dict) and loaded.get("ready_for_build") is True and loaded.get("site_config"):
                    loaded["probe_react_recovered"] = True
                    loaded["react_steps"] = loop_res.get("steps")
                    return loaded
            except Exception:
                logger.debug("Failed reading react-recovered plan file %s", plan_file, exc_info=True)
        return None

    def run_js_reverse_ticket(
        self,
        session_id: str,
        ticket: dict[str, Any],
        *,
        entry_url: str,
        probe_plan: dict[str, Any],
        use_llm: bool = False,
        proxy_url: str | None = None,
    ) -> dict[str, Any]:
        """Run optional js_reverse specialist to locate decryptor stack/bundle and evaluate offline decryption."""
        out_dir = Path(ticket["out_dir"])
        _pver, prompt_text = self.wb.get_ticket_prompt("js_reverse", ticket["ticket_id"])
        enc_apis = probe_plan.get("encrypted_apis") or []
        target_api = max(enc_apis, key=lambda x: x.get("body_length", 0)) if enc_apis else None
        is_mokahr = probe_plan.get("ats_detected") == "mokahr_spa" or "mokahr" in entry_url.lower() or "dji.com" in entry_url.lower()

        self.wb.update_session_status(
            session_id,
            status="running",
            active_role="js_reverse",
            progress_message="JS 逆向 Agent 正在挂载只读调试钩子追踪解密调用栈与脚本片段...",
        )
        report = _rt().trace_js_decrypt_via_cdp(
            entry_url,
            encrypted_api=target_api,
            is_mokahr=is_mokahr,
            wait_sec=12.0,
            proxy_url=proxy_url,
        )
        report["templates_used"] = [
            "js_reverse/basic/cipher_fingerprint/v1",
            "js_reverse/composite/cdp_decrypt_trace/v1",
        ]
        write_json(out_dir / "decrypt_report.json", report)

        ca = report.get("cipher_analysis") or {}
        caller = report.get("caller") or {}
        offline_ok = bool(report.get("reproducible_offline"))
        proof = report.get("offline_proof") or {}
        if offline_ok:
            fb_dec = (
                f"JS 逆向离线解密验证通过（{proof.get('algorithm', 'AES-CBC')}）："
                f"纯 L1 HTTP 解密两页不重复（第 1 页 {proof.get('page1_count')} 条、第 2 页 {proof.get('page2_count')} 条，声明总数 {proof.get('declared_total')}），"
                "可降级为 L1 纯 HTTP 运行，无需浏览器！"
            )
            fb_bas = report.get("recommendation") or f"offline_proof={proof}"
        else:
            fb_dec = (
                f"JS 逆向追踪完成：已定位解密调用栈 {caller.get('script_url', '')}:{caller.get('line', '')}:{caller.get('column', '')}，但未提取出可独立离线复现的静态密钥，建议保留当前已验证浏览器方案。"
                if caller
                else "JS 逆向追踪完成：已完成密文指纹分析但未定位到可独立离线解密的静态算法，建议保留当前已验证浏览器方案。"
            )
            fb_bas = report.get("recommendation") or f"密文分析={ca}"

        # Use dedicated js_reverse LLM only if configured; otherwise fall back cleanly to real trace evidence
        js_llm_ready = False
        js_llm_cfg = None
        if use_llm:
            try:
                js_llm_cfg = get_resolved_role_config(self.service.llm_config_path, "js_reverse")
                js_llm_ready = True
            except ValueError:
                fb_bas = f"{fb_bas}（注：config/agents/llm.yaml 尚未配置 js_reverse 独立模型渠道，已按实测追踪证据生成结论）"

        # If deterministic MokaHR/AES trace didn't produce offline proof yet, run js_reverse ReAct loop to inspect bundle JS & test keys!
        if (not offline_ok) and js_llm_ready and (caller or report.get("script_urls")):
            try:
                trace_ctx = out_dir / "trace_context.json"
                write_json(
                    trace_ctx,
                    {
                        "entry_url": entry_url,
                        "encrypted_api": target_api,
                        "cipher_analysis": ca,
                        "caller": caller,
                        "caller_snippet": (report.get("caller_snippet") or "")[:1200],
                        "script_urls": (report.get("script_urls") or [])[:10],
                    },
                )
                _rt().run_agent_tool_loop(
                    project_root=self.root,
                    session_dir=self.wb._sdir(session_id),
                    role="js_reverse",
                    ticket=ticket,
                    prompt_text=prompt_text,
                    user_task_message=(
                        f"确定性追踪未能自动完成 `{entry_url}` 的离线解密。已将调用栈与密文指纹写入 `{trace_ctx}`。\n"
                        "请使用 `fetch_script_snippet` 查看相关 JS 解密函数，并用 `test_offline_decrypt` 验证候选密钥/IV；"
                        "完成后调用 `finish_task` 汇报结论。"
                    ),
                    llm_cfg=js_llm_cfg,
                    max_steps=max(1, int((js_llm_cfg or {}).get("max_steps") or 24)),
                    proxy_url=proxy_url,
                )
            except Exception:
                logger.debug("JS reverse tool loop fallback skipped for ticket=%s", ticket.get("ticket_id"), exc_info=True)

        dec, bas = self._call_llm_for_decision(
            "js_reverse",
            prompt_text,
            {
                "encrypted_api_url": report.get("encrypted_api_url"),
                "response_top_keys": report.get("response_top_keys", []),
                "cipher_analysis": ca,
                "offline_proof": report.get("offline_proof"),
                "offline_site_config": report.get("offline_site_config"),
                "caller": caller,
                "caller_snippet": (report.get("caller_snippet") or "")[:600],
                "webcrypto_calls": report.get("webcrypto_calls", []),
                "reproducible_offline": report.get("reproducible_offline", False),
            },
            fb_dec,
            fb_bas,
            use_llm=js_llm_ready,
        )
        rec = self.wb.record_decision(
            session_id,
            role="js_reverse",
            ticket_id=ticket["ticket_id"],
            decision=dec,
            basis=bas,
            artifact_refs=[str(out_dir / "decrypt_report.json")],
        )
        return {"report": report, "decision": rec}

    def run_js_reverse_endpoint_discovery(
        self,
        session_id: str,
        ticket: dict[str, Any],
        *,
        entry_url: str,
        probe_plan: dict[str, Any],
        goal_text: str = "",
        use_llm: bool = False,
        proxy_url: str | None = None,
        user_guidance: str | None = None,
        llm_fn: Any | None = None,
    ) -> dict[str, Any]:
        """Search frontend JS bundles directly to discover a goal-matching public API when probe finds no matching XHR."""
        out_dir = Path(ticket["out_dir"])
        _pver, prompt_text = self.wb.get_ticket_prompt("js_reverse", ticket["ticket_id"])
        llm_cfg = None
        fallback_note = ""
        if llm_fn is None:
            if not use_llm:
                rec = self.wb.record_decision(
                    session_id,
                    role="js_reverse",
                    ticket_id=ticket["ticket_id"],
                    decision="blocked：未启用 LLM，跳过基于 JS 代码的自主接口检索。",
                    basis="js_reverse 代码级接口检索需启用模型工具环。",
                )
                return {"plan": None, "decision": rec}
            try:
                llm_cfg = get_resolved_role_config(self.service.llm_config_path, "js_reverse")
            except ValueError:
                try:
                    llm_cfg = get_resolved_role_config(self.service.llm_config_path, "probe")
                    fallback_note = "（注：llm.yaml 未单独配置 js_reverse 渠道，已临时借用 probe 渠道执行 JS 接口检索）"
                except ValueError as exc:
                    rec = self.wb.record_decision(
                        session_id,
                        role="js_reverse",
                        ticket_id=ticket["ticket_id"],
                        decision="blocked：js_reverse 与 probe 均未配置可用模型渠道。",
                        basis=str(exc),
                    )
                    return {"plan": None, "decision": rec}

        avail_tpls = []
        try:
            t_idx = self.service.templates.list_templates("probe")
            for k in ("composite", "basic"):
                for item in t_idx.get(k) or []:
                    vers = item.get("versions") or []
                    summary = vers[-1].get("summary", "") if vers else ""
                    avail_tpls.append({"kind": k, "name": item.get("name"), "version": item.get("latest_version"), "summary": summary[:120]})
        except Exception:
            logger.debug("Failed listing probe templates for js_reverse discovery", exc_info=True)

        obs_list = (probe_plan.get("observed_requests") or [])[:30]
        obs_lines = "\n".join(
            f"  - {r.get('method')} {r.get('status')} {r.get('resource_type')} {r.get('url')}"
            for r in obs_list
            if isinstance(r, dict)
        )
        tpl_lines = "\n".join(
            f"  - {t['kind']}/{t['name']}@{t['version']}: {t['summary']}"
            for t in avail_tpls[:14]
        )
        ctx_file = out_dir / "js_discovery_context.json"
        write_json(
            ctx_file,
            {
                "entry_url": entry_url,
                "goal_text": goal_text or probe_plan.get("goal_text") or "",
                "page_title": probe_plan.get("page_title"),
                "rejected_endpoint": probe_plan.get("rejected_endpoint"),
                "exclude_endpoints": list(probe_plan.get("exclude_endpoints") or []),
                "observed_requests": obs_list,
                "unresolved_limitations": probe_plan.get("unresolved_limitations") or [],
                "user_guidance": (user_guidance or "").strip(),
                "available_probe_templates": avail_tpls,
            },
        )
        self.wb.update_session_status(
            session_id,
            status="running",
            active_role="js_reverse",
            progress_message="JS 逆向 Agent 正在直接检索前端 JS 代码寻找与数据目标匹配的接口...",
        )
        rejected_ep = str(probe_plan.get("rejected_endpoint") or "").strip()
        excl_eps = list(probe_plan.get("exclude_endpoints") or [])
        if rejected_ep and rejected_ep not in excl_eps:
            excl_eps.append(rejected_ep)
        guidance_block = f"\n用户补充要求：{user_guidance.strip()}\n" if (user_guidance or "").strip() else ""
        excl_block = f"已排除的不符接口：{json.dumps(excl_eps, ensure_ascii=False)}\n" if excl_eps else ""
        user_msg = (
            f"站点探测未能从首屏 XHR/文档中找到与目标匹配的接口，现转交你直接从前端 JS 代码层面检索 `{entry_url}`。\n"
            f"数据目标：`{goal_text or probe_plan.get('goal_text') or '未指定'}` | 标题：`{probe_plan.get('page_title') or ''}`\n"
            f"{guidance_block}{excl_block}"
            f"【探测阶段已观测请求摘要（最多 30 条）】\n{obs_lines or '  （无）'}\n"
            f"【可参考通用模板（调用 inspect_template 传 role='probe'）】\n{tpl_lines or '  （无）'}\n"
            f"（精简上下文已存 `{ctx_file}`，通常无需翻页 read_file。）\n"
            "请按如下自由探索策略行动：\n"
            "1. 调用 `search_page_scripts(url=...)` 扫描页面 HTML 与应用 JS 包，提取候选 API URL、静态应用请求头（如 `x-app-id`/`x-version`）与关键字上下文；必要时再用 `fetch_script_snippet` 查看具体实现。\n"
            "2. 需要参数骨架时调用 `inspect_template(role='probe', name=...)`（如 `static_header_json_api`、`item_cursor_stream`、`offset_skip_take_api`、`js_data_script_feed`、`ssr_html_list`）。\n"
            "3. 调用 `http_probe` 实测候选接口及请求头，确认返回数据确实匹配用户目标且免登录可达。\n"
            "4. 调用 `verify_two_pages` 验证两页不重复记录，成功后工具会自动写入 `out/plan.json`（含 `recovered_by='js_reverse'`）。\n"
            "5. 成功后调用 `finish_task(status='ok', ...)`；若确无公开接口则诚实调用 `finish_task(status='blocked', ...)`。"
        )
        try:
            loop_res = _rt().run_agent_tool_loop(
                project_root=self.root,
                session_dir=self.wb._sdir(session_id),
                role="js_reverse",
                ticket=ticket,
                prompt_text=prompt_text,
                user_task_message=user_msg,
                llm_cfg=llm_cfg,
                llm_fn=llm_fn,
                max_steps=max(1, int((llm_cfg or {}).get("max_steps") or 24)),
                proxy_url=proxy_url,
            )
        except Exception as exc:
            rec = self.wb.record_decision(
                session_id,
                role="js_reverse",
                ticket_id=ticket["ticket_id"],
                decision=f"error：JS 代码接口检索执行异常：{type(exc).__name__}",
                basis=f"{exc}{fallback_note}",
            )
            return {"plan": None, "decision": rec}

        plan_file = out_dir / "plan.json"
        if plan_file.exists():
            try:
                disc_plan = read_json(plan_file)
                if isinstance(disc_plan, dict) and disc_plan.get("ready_for_build") is True and (disc_plan.get("first_ids") or []):
                    disc_plan.setdefault("recovered_by", "js_reverse")
                    disc_plan.setdefault("js_reverse_endpoint_discovered", True)
                    disc_plan.setdefault("goal_text", goal_text or probe_plan.get("goal_text") or "")
                    disc_plan.setdefault("entry_url", entry_url)
                    if proxy_url:
                        disc_plan.setdefault("proxy_url", proxy_url)
                    write_json(plan_file, disc_plan)
                    fin = (loop_res or {}).get("finish") or {}
                    rec = self.wb.record_decision(
                        session_id,
                        role="js_reverse",
                        ticket_id=ticket["ticket_id"],
                        decision=str(fin.get("decision") or f"JS 代码接口检索成功：第 1 页 {disc_plan.get('page1_count')} 条、第 2 页 {disc_plan.get('page2_count')} 条，交采集开发。"),
                        basis=f"{fin.get('basis') or '通过 search_page_scripts + http_probe + verify_two_pages 验证。'}{fallback_note}",
                        artifact_refs=[str(plan_file)],
                    )
                    return {"plan": disc_plan, "decision": rec}
            except Exception:
                logger.debug("Failed loading discovered plan file %s", plan_file, exc_info=True)

        fin = (loop_res or {}).get("finish") or {}
        rec = self.wb.record_decision(
            session_id,
            role="js_reverse",
            ticket_id=ticket["ticket_id"],
            decision=str(fin.get("decision") or "JS 代码接口检索未能确认可独立复现的目标接口。"),
            basis=f"{fin.get('basis') or loop_res.get('error') or '未产出通过双页验证的 out/plan.json。'}{fallback_note}",
        )
        return {"plan": None, "decision": rec}

    def run_probe_ticket(
        self,
        session_id: str,
        ticket: dict[str, Any],
        *,
        base_url: str,
        selector: str = "script#jobs",
        check_detail_id: str = "J01",
        has_headed_cdp: bool = False,
        use_llm: bool = False,
    ) -> dict[str, Any]:
        """Execute probe workflow against fixture/test server: L0 first page, false ?page=2, cursor, detail level."""
        out_dir = Path(ticket["out_dir"])
        _pver, prompt_text = self.wb.get_ticket_prompt("probe", ticket["ticket_id"])

        # 1. Static first page (L0)
        st1, _, html1 = _rt()._safe_http_get(f"{base_url.rstrip('/')}/open")
        data1 = extract_embedded_json(html1, selector)
        first_ids = [it["id"] for it in data1.get("items", [])]
        cursor = data1.get("next")

        # 2. Check false page=2 (probe_only)
        st_p2, _, html_p2 = _rt()._safe_http_get(f"{base_url.rstrip('/')}/api/list?page=2")
        false_page2_dup = False
        if st_p2 == 200:
            try:
                p2_data = extract_embedded_json(html_p2, selector)
                p2_ids = [it["id"] for it in p2_data.get("items", [])]
                false_page2_dup = bool(p2_ids) and set(p2_ids).issubset(set(first_ids))
            except Exception:
                logger.debug("Page 2 duplicate embedded JSON check failed", exc_info=True)

        # 3. Verify cursor follow-up in fresh L0 HTTP context
        st2, _, body2 = _rt()._safe_http_get(f"{base_url.rstrip('/')}/api/list?cursor={cursor}")
        data2 = json.loads(body2) if st2 == 200 else {}
        second_ids = [it["id"] for it in data2.get("items", [])]
        unique_ids = list(dict.fromkeys(first_ids + second_ids))

        # 4. Probe detail endpoint dependency level (L0 vs L3 headed_cdp)
        st_det_l0, _, body_det_l0 = _rt()._safe_http_get(f"{base_url.rstrip('/')}/api/detail/{check_detail_id}")
        list_level = "L0"
        detail_level = "L0"
        required_caps = ["http"]
        unresolved_limitations: list[str] = []
        detail_sample: Any = None
        if st_det_l0 == 200:
            try:
                detail_sample = json.loads(body_det_l0)
            except Exception:
                detail_sample = body_det_l0[:200]
        else:
            if has_headed_cdp:
                st_det_l3, _, body_det_l3 = _rt()._safe_http_get(
                    f"{base_url.rstrip('/')}/api/detail/{check_detail_id}",
                    headers={"X-Browser-Mode": "headed_cdp"},
                )
                if st_det_l3 == 200:
                    detail_level = "L3"
                    required_caps = ["http", "headed_cdp"]
                    try:
                        detail_sample = json.loads(body_det_l3)
                    except Exception:
                        detail_sample = body_det_l3[:200]
                else:
                    unresolved_limitations.append(f"Detail endpoint failed even under L3 headed_cdp (HTTP {st_det_l3}).")
            else:
                detail_level = "L3_required_unavailable"
                required_caps = ["http", "headed_cdp"]
                unresolved_limitations.append(
                    f"Detail endpoint returned HTTP {st_det_l0} under L0 HTTP; headed_cdp capability is required but unavailable in current environment."
                )

        plan = {
            "ok": len(unresolved_limitations) == 0,
            "ready_for_build": len(unresolved_limitations) == 0,
            "probe_environment": "headed_cdp_inspection",
            "runtime_levels": {"list": list_level, "detail": detail_level},
            "required_capabilities": required_caps,
            "templates_used": ["probe/composite/jobs_cursor/v1"],
            "false_page2_detected": false_page2_dup,
            "first_ids": first_ids,
            "second_ids": second_ids,
            "unique_ids": unique_ids,
            "cursor": cursor,
            "stop_condition": "has_next == false",
            "detail_probe": {
                "checked_id": check_detail_id,
                "http_status_l0": st_det_l0,
                "sample": detail_sample,
            },
            "list_samples": {
                "first_page_items": data1.get("items", [])[:2],
                "second_page_items": data2.get("items", [])[:2],
            },
            "unresolved_limitations": unresolved_limitations,
            "site_config": {
                "base_url": base_url,
                "first_page_format": "embedded_json",
                "selector": selector,
                "start_endpoint": "/open",
                "cursor_endpoint": "/api/list",
                "cursor_param": "cursor",
                "detail_endpoint": "/api/detail/{id}",
                "items_path": "items",
                "total_path": "total",
                "has_next_path": "has_next",
                "next_path": "next",
                "item_id_field": "id",
                "details_required": True,
                "detail_task_prefix": "D",
                "pagination": {"mode": "cursor", "max_pages": 20},
                "retry_timeout": 1,
            },
        }
        write_json(out_dir / "plan.json", plan)
        (out_dir / "sample").mkdir(exist_ok=True)
        write_json(out_dir / "sample" / "repro_evidence.json", {"first_ids": first_ids, "second_ids": second_ids, "unique_ids": unique_ids})

        if detail_level == "L0":
            fb_dec = "列表用静态首屏加游标接口，详情用普通 HTTP，运行时不启动浏览器。"
            fb_bas = f"空环境复跑两页得到 {len(unique_ids)} 个唯一 ID，改 page=2 会重复首屏（已排除）。"
        elif detail_level == "L3":
            fb_dec = "列表保持 L0 静态首屏加游标接口，仅详情环节升级为 L3 有头 CDP。"
            fb_bas = f"列表在 L0 得到 {len(unique_ids)} 个唯一 ID；详情在 L0 返回 HTTP {st_det_l0}，仅在有头 CDP 下可读。"
        else:
            fb_dec = "列表可在 L0 复现，但详情环节受限于缺少有头 CDP 能力，暂未解决。"
            fb_bas = f"列表在 L0 得到 {len(unique_ids)} 个唯一 ID；详情在 L0 返回 HTTP {st_det_l0}，当前环境无 headed_cdp 节点。"

        dec, bas = self._call_llm_for_decision("probe", prompt_text, plan, fb_dec, fb_bas, use_llm)
        rec = self.wb.record_decision(
            session_id,
            role="probe",
            ticket_id=ticket["ticket_id"],
            decision=dec,
            basis=bas,
            artifact_refs=[str(out_dir / "plan.json")],
        )
        return {"plan": plan, "decision": rec}

    def resume_with_local_incognito_browser(
        self,
        session_id: str,
        *,
        cdp_url: str,
        incognito_confirmed: bool = True,
        use_llm: bool = False,
    ) -> dict[str, Any]:
        """Resume a paused probe session by attaching to the user's local Incognito Google Chrome CDP."""
        if not incognito_confirmed:
            raise ValueError("必须确认本地 Google Chrome 已以无痕模式（--incognito）启动后再接入探测。")

        detail = self.wb.get_session_detail(session_id)
        target = detail["target"]
        entry_url = target.get("url", "")
        is_mokahr = "mokahr" in entry_url.lower() or "dji.com" in entry_url.lower()
        probe_only = detail["session"].get("kind") == "probe"

        self.wb.update_session_status(
            session_id,
            status="running",
            active_role="probe",
            progress_message=f"正在通过用户本地无痕 Google Chrome CDP ({cdp_url}) 重新探测 {entry_url}...",
        )
        t_local = self.wb.dispatch_ticket(
            session_id,
            actor_role="controller",
            target_role="probe",
            purpose=f"接入用户本地无痕 Chrome ({cdp_url}) 复核 {entry_url} 的真实数据来源、分页与字段结构",
        )
        out_dir = Path(t_local["out_dir"])
        _pver, prompt_text = self.wb.get_ticket_prompt("probe", t_local["ticket_id"])

        def _local_progress(msg: str) -> None:
            self.wb.update_session_status(session_id, status="running", active_role="probe", progress_message=msg)

        try:
            # Run FULL downgrade probe on local incognito Chrome so non-MokaHR sites also get L0/L1 HTTP verification!
            cdp_res = _rt().run_full_downgrade_probe(
                entry_url,
                is_mokahr=is_mokahr,
                wait_sec=12.0,
                existing_cdp_url=cdp_url,
                source_label="user_local_incognito_chrome",
                progress_cb=_local_progress,
                domain=str(target.get("domain") or "recruitment"),
            )
        except Exception as exc:
            cdp_res = {"ok": False, "error": f"连接本地无痕 Chrome CDP ({cdp_url}) 失败：{exc}", "needs_local_browser": True}

        if cdp_res.get("ok"):
            attempts = cdp_res.get("downgrade_attempts") or []
            attempts_summary = "；".join(
                f"[{a.get('level')}] {a.get('reason', '')}" for a in attempts if a.get("reason")
            )
            l0_win = cdp_res.get("l0_downgrade")

            # Case A: Local incognito Chrome captured XHR and isolated L0/L1 pure HTTP downgrade SUCCEEDED (zero browser at runtime!)
            if l0_win and l0_win.get("ok") and l0_win.get("site_config"):
                lvl = str(l0_win.get("used_level") or "L0")
                det_verified = bool(l0_win.get("detail_verified"))
                req_caps = ["http", "http_session"] if lvl == "L1" else ["http"]
                tpls = [
                    "probe/composite/local_incognito_cdp/v1",
                    "probe/basic/interactive_page_detail_diff/v1",
                    "probe/composite/csrf_auto_downgrade/v1" if lvl == "L1" else "probe/composite/page_json_api/v1",
                ]
                plan = {
                    "ok": True,
                    "ready_for_build": True,
                    "source_label": "user_local_incognito_chrome",
                    "incognito_confirmed": True,
                    "downgraded_to_l0": True,
                    "used_level": lvl,
                    "detail_verified": det_verified,
                    "entry_url": entry_url,
                    "ats_detected": "xhr_downgraded_l1_csrf" if lvl == "L1" else "xhr_downgraded_l0",
                    "templates_used": tpls,
                    "runtime_levels": {"list": lvl, "detail": lvl if det_verified else "inline_in_list"},
                    "required_capabilities": req_caps,
                    "browser": cdp_res.get("browser"),
                    "page_title": cdp_res.get("page_title"),
                    "explored_nav_steps": cdp_res.get("explored_nav_steps", []),
                    "captured_item_count": l0_win.get("page1_count"),
                    "page2_item_count": l0_win.get("page2_count"),
                    "first_ids": l0_win.get("first_ids") or cdp_res.get("first_ids", []),
                    "second_ids": l0_win.get("second_ids") or cdp_res.get("second_ids", []),
                    "unique_2pages_count": l0_win.get("unique_2pages_count") or cdp_res.get("unique_2pages_count", 0),
                    "page2_verified": True,
                    "declared_total": l0_win.get("declared_total"),
                    "captured_apis": cdp_res.get("captured_apis", []),
                    "downgrade_attempts": attempts,
                    "sample_item": l0_win.get("sample_item"),
                    "item_id_field": l0_win.get("item_id_field"),
                    "inferred_fields": l0_win.get("inferred_fields"),
                    "site_config": l0_win["site_config"],
                    "mapping_hint": l0_win.get("mapping_hint") or {},
                    "unresolved_limitations": [],
                }
                write_json(out_dir / "plan.json", plan)
                fb_dec = (
                    f"本地无痕 Chrome 抓包后已在独立环境中降级至 {lvl} 纯 HTTP（{l0_win.get('method')}）："
                    f"第 1 页 {l0_win.get('page1_count')} 条、第 2 页 {l0_win.get('page2_count')} 条（不重复，声明总数 {l0_win.get('declared_total')}），运行期无需浏览器，交采集开发。"
                )
                fb_bas = attempts_summary or f"本地无痕 Chrome ({cdp_res.get('browser')}) 探测并完成独立 {lvl} 复放验证。"
                dec, bas = self._call_llm_for_decision("probe", prompt_text, plan, fb_dec, fb_bas, use_llm)
                self.wb.record_decision(
                    session_id, role="probe", ticket_id=t_local["ticket_id"], decision=dec, basis=bas, artifact_refs=[str(out_dir / "plan.json")]
                )
                if not probe_only:
                    return self._continue_from_verified_plan(
                        sid=session_id,
                        target=target,
                        plan=plan,
                        probe_out_dir=out_dir,
                        use_mock=False,
                        cdp_url_override=None,
                        use_llm=use_llm,
                        activate=True,
                    )
                self.wb.close_session(session_id, status="completed", summary={"local_cdp": plan})
                return {"session_id": session_id, "status": "completed", "plan": plan}

            p1_cnt = int(cdp_res.get("captured_item_count") or 0)
            p2_cnt = int(cdp_res.get("page2_item_count") or 0)
            p2_ok = bool(cdp_res.get("page2_verified")) or (
                cdp_res.get("declared_total") is not None and p1_cnt >= int(cdp_res["declared_total"])
            )
            plan = {
                "ok": True,
                "ready_for_build": is_mokahr and p2_ok,
                "source_label": "user_local_incognito_chrome",
                "incognito_confirmed": True,
                "cdp_url": cdp_url,
                "entry_url": entry_url,
                "ats_detected": "mokahr_spa" if is_mokahr else "spa_xhr_captured",
                "templates_used": ["probe/composite/local_incognito_cdp/v1"],
                "required_capabilities": ["http", "headed_cdp"],
                "declared_total": cdp_res.get("declared_total"),
                "captured_item_count": p1_cnt,
                "page2_item_count": p2_cnt,
                "first_ids": cdp_res.get("first_ids", []),
                "second_ids": cdp_res.get("second_ids", []),
                "unique_2pages_count": cdp_res.get("unique_2pages_count", 0),
                "page2_verified": p2_ok,
                "explored_nav_steps": cdp_res.get("explored_nav_steps", []),
                "downgrade_attempts": attempts,
                "sample_item": cdp_res.get("sample_item"),
                "mapping_hint": cdp_res.get("mapping_hint") or {},
                "result": cdp_res,
            }
            if is_mokahr:
                plan["site_config"] = {
                    "collection_mode": "mokahr_cdp",
                    "base_url": entry_url.split("#", 1)[0].rstrip("/"),
                    "entry_url": entry_url,
                    "page_url_template": cdp_res.get("page_url_template"),
                    "detail_url_template": cdp_res.get("detail_url_template", ""),
                    "page_size": 30,
                    "item_id_field": "id",
                    "details_required": False,
                    "pagination": {"mode": "hash_route_page", "max_pages": 40},
                    "wait_batch_sec": 15.0,
                    "delay_sec": 0.35,
                }
            write_json(out_dir / "plan.json", plan)
            fb_dec = f"本地无痕 Chrome CDP 探测成功：首屏 {p1_cnt} 条（第 2 页 {p2_cnt} 条，声明总数 {cdp_res.get('declared_total')}）。"
            fb_bas = f"通过本地真实 Google Chrome ({cdp_res.get('browser')}) 无痕模式抓取到真实列表数据并验证分页。"
            dec, bas = self._call_llm_for_decision("probe", prompt_text, plan, fb_dec, fb_bas, use_llm)
            self.wb.record_decision(
                session_id, role="probe", ticket_id=t_local["ticket_id"], decision=dec, basis=bas, artifact_refs=[str(out_dir / "plan.json")]
            )

            if plan.get("ready_for_build") and not probe_only:
                return self._continue_from_verified_plan(
                    sid=session_id,
                    target=target,
                    plan=plan,
                    probe_out_dir=out_dir,
                    use_mock=False,
                    cdp_url_override=cdp_url,
                    use_llm=use_llm,
                    activate=True,
                )

            self.wb.record_decision(
                session_id,
                role="controller",
                decision="本地无痕浏览器探测已取回真实样本与接口证据。",
                basis=f"捕获记录 {p1_cnt} 条，声明总数 {cdp_res.get('declared_total')}。",
                artifact_refs=[str(out_dir / "plan.json")],
            )
            self.wb.close_session(session_id, status="completed", summary={"local_cdp": cdp_res})
            return {"session_id": session_id, "status": "completed", "plan": plan}

        write_json(out_dir / "plan_local_cdp.json", {"ok": False, "cdp_url": cdp_url, "result": cdp_res})
        err_msg = cdp_res.get("error") or cdp_res.get("nav_error") or "本地无痕 Chrome 未捕获到有效列表数据（XHR / Fetch / JSONP）"
        self.wb.record_decision(
            session_id,
            role="probe",
            ticket_id=t_local["ticket_id"],
            decision="本地无痕 Chrome CDP 接入失败或未捕获到数据，保持等待重试。",
            basis=err_msg,
            artifact_refs=[str(out_dir / "plan_local_cdp.json")],
        )
        self.wb.update_session_status(
            session_id,
            status="waiting_local_browser",
            active_role="probe",
            progress_message=f"本地无痕 Chrome 接入未成功：{err_msg}",
        )
        return {"session_id": session_id, "status": "waiting_local_browser", "error": err_msg, "plan": cdp_res}
