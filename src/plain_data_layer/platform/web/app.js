let stateCache = null;
let promptsCache = {};
let selectedBatch = null;
let selectedSession = null;
let activeEventSource = null;
let renderedEventCount = 0;

const VIEW_META = {
  pipelines: ["流水线", "双端统一流程包 · 告警不自动唤起 Agent"],
  inspector: ["体检与溯源", "从异常字段穿透至原始响应与请求尝试 · 人工发起修正"],
  workbench: ["Agent 协作台", "实时 SSE 同步派单、decision / basis 与本地无痕 Chrome 接入"],
  config: ["配置与模板", "7 角色模型渠道、设计者提示词治理与 36 个专职模板"],
  nodes: ["节点管理", "云端真实有头 Google Chrome CDP、本地无痕接入与 sing-box 链式代理"],
};

const ROLE_NAMES = {
  controller: "主控 controller",
  probe: "站点探测 probe",
  build: "采集开发 build",
  schedule: "串并决策 schedule",
  execute: "采集实施 execute",
  clean: "清洗处理 clean",
  inspect: "数据体检 inspect",
};

const STAGE_ROLES = [
  ["controller", "主控"],
  ["probe", "探测"],
  ["build", "开发"],
  ["schedule", "调度"],
  ["execute", "实施"],
  ["clean", "清洗"],
  ["inspect", "体检"],
];

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.message || data.error || `HTTP ${res.status}`);
  return data;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function pillForExit(code) {
  if (code === 0) return '<span class="pill pill-ok"><span class="dot"></span>通过 (0)</span>';
  if (code === 2) return '<span class="pill pill-warn"><span class="dot"></span>质量阻断 (2)</span>';
  if (code === 3) return '<span class="pill pill-fail"><span class="dot"></span>执行失败 (3)</span>';
  return '<span class="pill">未运行</span>';
}

function pillForSessionStatus(status, activeRole = "") {
  if (status === "running" || status === "active") {
    return `<span class="pill pill-accent"><span class="dot pulse"></span>运行中${activeRole ? " · " + esc(activeRole) : ""}</span>`;
  }
  if (status === "waiting_local_browser") {
    return '<span class="pill pill-warn"><span class="dot pulse"></span>待接入本地无痕 Chrome</span>';
  }
  if (status === "completed") return '<span class="pill pill-ok"><span class="dot"></span>已完成</span>';
  if (status === "blocked") return '<span class="pill pill-warn"><span class="dot"></span>已阻断</span>';
  if (status === "error") return '<span class="pill pill-fail"><span class="dot"></span>异常</span>';
  return `<span class="pill">${esc(status || "空闲")}</span>`;
}

function updateThemeButton() {
  const dark = document.documentElement.dataset.theme === "dark";
  document.getElementById("themeLabel").textContent = dark ? "浅色模式" : "深色模式";
}
updateThemeButton();

document.getElementById("themeToggle").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("pdl-theme", next); } catch {}
  updateThemeButton();
});

function switchView(view) {
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
  const [t, d] = VIEW_META[view] || [view, ""];
  document.getElementById("viewTitle").textContent = t;
  document.getElementById("viewDesc").textContent = d;
}

document.querySelectorAll(".nav-item").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.view)));
document.querySelectorAll(".subtab").forEach((btn) => {
  btn.addEventListener("click", () => {
    const target = btn.dataset.subtab;
    document.querySelectorAll(".subtab").forEach((x) => x.classList.toggle("active", x.dataset.subtab === target));
    document.querySelectorAll(".subtab-panel").forEach((p) => p.classList.toggle("active", p.id === `subtab-${target}`));
  });
});
document.getElementById("refreshBtn").addEventListener("click", refreshAll);

async function refreshAll() {
  try {
    const [st, llm, sessions, prompts] = await Promise.all([
      api("/api/state"),
      api("/api/agent/config"),
      api("/api/agent/sessions"),
      api("/api/agent/prompts"),
    ]);
    stateCache = st;
    promptsCache = prompts.prompts || {};
    document.getElementById("serverTime").textContent = `同步 ${(st.server_time || "").slice(11, 19)} UTC`;

    const allSources = (st.domains || []).flatMap((d) => d.sources || []);
    const allBatches = allSources.flatMap((s) => s.recent_batches || []);
    const released = allSources.filter((s) => !!s.active_batch_id).length;
    document.getElementById("mSources").textContent = allSources.length;
    document.getElementById("mBatches").textContent = allBatches.length;
    document.getElementById("mReleased").textContent = released;
    document.getElementById("mSchedules").textContent = (st.schedules || []).length;

    const topSb = document.getElementById("topSingboxBadge");
    const sb = st.singbox || {};
    topSb.className = "pill " + (sb.running ? "pill-ok" : (sb.binary ? "pill-accent" : "pill-warn"));
    topSb.textContent = sb.running ? `sing-box 运行 (${(sb.active_ports || []).length}口)` : (sb.binary ? "sing-box 就绪" : "无 sing-box");

    renderPipelines(st);
    renderSchedules(st.schedules || []);
    renderBatchList(st);
    renderSessions(sessions.sessions || []);
    renderLlmConfig(llm);
    renderPromptEditor();
    renderTemplates();
    renderNodes(st.nodes || [], sb);
  } catch (e) {
    console.error(e);
  }
}

/* ---------------- Pipelines ---------------- */
function renderPipelines(st) {
  const box = document.getElementById("pipelinesContainer");
  box.innerHTML = "";
  for (const dom of st.domains || []) {
    const sec = document.createElement("div");
    sec.className = "domain-section";
    const rows = (dom.sources || []).map((s) => {
      const vers = Object.keys(s.versions || {});
      const verOpts = vers.map((v) => `<option value="${esc(v)}" ${v === s.active_version ? "selected" : ""}>${esc(v)}</option>`).join("");
      const latest = s.latest_batch;
      const active = s.active_batch;
      const mono = (s.source_id || "?").slice(0, 2).toUpperCase();
      const sCol = latest ? (latest.exit_code === 3 ? "fail" : "ok") : "";
      const sCln = latest ? (latest.exit_code === 0 ? "ok" : (latest.exit_code === 2 ? "warn" : "")) : "";
      const sIns = latest ? (latest.exit_code === 0 ? "ok" : (latest.exit_code === 2 ? "warn" : "fail")) : "";
      return `
        <div class="source-row">
          <div class="row-gap" style="flex-wrap:nowrap;min-width:0;">
            <span class="avatar ${dom.domain === "news" ? "news" : ""}">${esc(mono)}</span>
            <div style="min-width:0;">
              <div class="row-gap">
                <strong>${esc(s.source_id)}</strong>
                <span class="pill pill-accent">${esc(s.active_version || "无版本")}</span>
                ${latest ? pillForExit(latest.exit_code) : pillForExit(null)}
              </div>
              <div class="muted-xs" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-top:2px;" title="${esc(s.url)}">${esc(s.url)}</div>
              <div class="stepper" style="margin-top:4px;">
                <span class="step-chip ${sCol}">采集</span>
                <span class="step-chip ${sCln}">清洗</span>
                <span class="step-chip ${sIns}">体检</span>
                <span class="muted-xs" style="margin-left:4px;">已放行：${esc(active ? active.run_id : "无")}</span>
              </div>
            </div>
          </div>
          <div class="row-gap">
            <select id="ver-${esc(s.source_id)}" style="min-height:26px;padding:2px 6px;font-size:11.5px;">${verOpts}</select>
            <button class="btn xs" onclick="switchSourceVersion('${esc(s.source_id)}')">切换</button>
          </div>
          <div class="row-gap">
            <button class="btn primary xs" id="runbtn-${esc(s.source_id)}" onclick="runSourceNow('${esc(s.source_id)}')">单跑</button>
            <a class="btn xs" href="/api/sources/${encodeURIComponent(s.source_id)}/export?version=${encodeURIComponent(s.active_version || "v1")}" target="_blank">导出包</a>
          </div>
        </div>`;
    }).join("");
    sec.innerHTML = `
      <div class="domain-head">
        <strong>${esc(dom.name)} <span class="muted-xs">(${esc(dom.domain)})</span></strong>
        <span class="pill">${(dom.sources || []).length} 源</span>
      </div>
      <div>${rows || '<div class="muted-xs" style="padding:12px;">暂无数据源，可在 Agent 协作台接入。</div>'}</div>`;
    box.appendChild(sec);
  }
}

async function runSourceNow(sourceId) {
  const btn = document.getElementById(`runbtn-${sourceId}`);
  if (btn) { btn.disabled = true; btn.textContent = "运行中..."; }
  try {
    const res = await api(`/api/sources/${encodeURIComponent(sourceId)}/run`, { method: "POST", body: JSON.stringify({}) });
    await refreshAll();
    selectedBatch = res;
    await loadBatchDetail(res.run_id);
    switchView("inspector");
  } catch (e) {
    alert("单跑失败：" + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "单跑"; }
  }
}

async function switchSourceVersion(sourceId) {
  const ver = document.getElementById(`ver-${sourceId}`).value;
  try {
    await api(`/api/sources/${encodeURIComponent(sourceId)}/switch`, {
      method: "POST",
      body: JSON.stringify({ version: ver, note: "控制台切换版本" }),
    });
    await refreshAll();
  } catch (e) {
    alert("切换失败：" + e.message);
  }
}

async function loadAggregate(domain) {
  const data = await api(`/api/aggregate/${encodeURIComponent(domain)}`);
  const dims = data.dimensions || {};
  const makeBars = (title, pairs) => {
    const maxv = Math.max(1, ...(pairs || []).map((p) => p[1]));
    const rows = (pairs || []).slice(0, 5).map(([k, v]) => `
      <div class="bar-row">
        <span style="min-width:52px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(k)}</span>
        <div class="bar-fill" style="width:${Math.round((v / maxv) * 58)}px;"></div>
        <span class="muted-xs">${v}</span>
      </div>`).join("");
    return `<div class="agg-stat"><div class="agg-stat-title">${title}</div>${rows || '<div class="muted-xs">暂无</div>'}</div>`;
  };
  document.getElementById("aggregateCards").innerHTML = `
    <div class="agg-stat"><div class="agg-stat-title">已放行记录</div><div class="agg-stat-val">${data.total_records}</div></div>
    <div class="agg-stat"><div class="agg-stat-title">聚合源数</div><div class="agg-stat-val">${(data.used_batches || []).length}</div></div>
    ${makeBars("按数据源", dims.by_source)}
    ${makeBars("按城市", dims.by_city)}
    ${makeBars("按关键词", dims.by_keyword)}
  `;
  document.getElementById("aggregateBox").textContent = JSON.stringify(
    { domain: data.domain, used_batches: data.used_batches, total_records: data.total_records, dimensions: dims },
    null,
    2
  );
}

function renderSchedules(schedules) {
  const el = document.getElementById("schedulesList");
  el.innerHTML = schedules.length
    ? schedules.map((s) => `
      <div class="list-item" style="cursor:default;">
        <div style="min-width:0;">
          <strong>${esc(s.name)}</strong> <span class="pill pill-accent">${esc(s.cron)}</span>
          <div class="muted-xs">${esc(s.source_id)} · 下次 ${(esc(s.next_run_at || "")).slice(0, 16)}</div>
        </div>
        ${s.last_exit_code !== null && s.last_exit_code !== undefined ? pillForExit(s.last_exit_code) : '<span class="pill">待触发</span>'}
      </div>`).join("")
    : '<div class="muted-xs">暂无定时任务。</div>';
}

document.getElementById("scheduleForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/schedules", {
      method: "POST",
      body: JSON.stringify({
        source_id: document.getElementById("schSource").value.trim(),
        cron: document.getElementById("schCron").value.trim(),
        name: document.getElementById("schName").value.trim(),
      }),
    });
    await refreshAll();
  } catch (err) {
    alert("创建定时失败：" + err.message);
  }
});

/* ---------------- Inspector & Provenance ---------------- */
function renderBatchList(st) {
  const batches = [];
  for (const d of st.domains || []) {
    for (const s of d.sources || []) {
      for (const b of s.recent_batches || []) batches.push(b);
    }
  }
  batches.sort((a, b) => (b.started_at || "").localeCompare(a.started_at || ""));
  document.getElementById("batchCountBadge").textContent = batches.length;
  const el = document.getElementById("batchList");
  el.innerHTML = batches.length
    ? batches.map((b) => `
      <div class="list-item ${selectedBatch && selectedBatch.run_id === b.run_id ? "selected" : ""}" onclick="loadBatchDetail('${esc(b.run_id)}')">
        <div style="min-width:0;">
          <strong>${esc(b.source_id)}</strong> <span class="muted-xs">${esc(b.flow_version)}</span>
          <div class="muted-xs" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(b.run_id)}</div>
        </div>
        ${pillForExit(b.exit_code)}
      </div>`).join("")
    : '<div class="muted-xs">暂无运行批次。</div>';
}

async function loadBatchDetail(runId) {
  const detail = await api(`/api/batches/${encodeURIComponent(runId)}`);
  selectedBatch = detail.run;
  renderBatchList(stateCache);
  const q = detail.quality;
  const btn = document.getElementById("initiateRevisionBtn");
  btn.disabled = false;
  btn.onclick = () => initiateRevision(detail.run.source_id, detail.run.run_id);

  const recsHtml = (detail.clean || []).map((r) => {
    const rid = r.record_id;
    const hasAnom = (r.anomalies || []).length > 0;
    return `<button class="btn xs ${hasAnom ? "warn" : ""}" onclick="loadProvenance('${esc(runId)}','${esc(rid)}')">${esc(rid)}${hasAnom ? " ⚠" : ""}</button>`;
  }).join("");

  document.getElementById("batchDetailBox").innerHTML = `
    <div class="row-gap">
      ${pillForExit(q.exit_code)}
      <span class="pill">任务 ${q.logical_tasks}</span>
      <span class="pill">尝试 ${q.attempts}</span>
      <span class="pill">恢复 ${q.recovered_timeouts}</span>
      <span class="pill">唯一 ${q.unique_records}</span>
      <span class="pill">模型 ${detail.run.model_calls}</span>
    </div>
    <div class="muted-xs">基线：${esc(q.baseline || "无（首次）")} · 站点请求：${detail.run.site_requests} · 耗时：${detail.run.duration_ms}ms</div>
    ${q.reasons && q.reasons.length ? `<div class="df-alert error">${esc(q.reasons.join("；"))}</div>` : ""}
    <div class="muted-xs">原始缺失：${esc(JSON.stringify(q.source_missing))} · 清洗新增缺失：${esc(JSON.stringify(q.clean_missing))}</div>
    <div class="row-gap">${recsHtml || '<span class="muted-xs">无清洗记录</span>'}</div>
    <pre class="code-box">${esc(JSON.stringify({ changes: q.changes, field_stats: q.field_stats }, null, 2))}</pre>
  `;
}

async function loadProvenance(runId, recordId) {
  const data = await api(`/api/batches/${encodeURIComponent(runId)}/provenance?record_id=${encodeURIComponent(recordId)}`);
  document.getElementById("provenanceBox").textContent = JSON.stringify(data, null, 2);
}

async function initiateRevision(sourceId, batchId) {
  const issue = prompt(`请输入需要修正的问题（关联批次 ${batchId}）：`, "核查异常缺失字段并离线重放修正");
  if (!issue) return;
  const sess = await api("/api/agent/revisions", {
    method: "POST",
    body: JSON.stringify({ source_id: sourceId, batch_id: batchId, issue }),
  });
  await refreshAll();
  await openSession(sess.session_id);
  switchView("workbench");
}

/* ---------------- Agent Workbench + Live SSE + Local Incognito Chrome Attach ---------------- */
function renderStageStrip(events, status, activeRole) {
  const seen = new Set();
  for (const ev of events || []) {
    if (ev.type === "dispatch" && ev.data && ev.data.target_role) seen.add(ev.data.target_role);
    if (ev.type === "decision" && ev.data && ev.data.role) seen.add(ev.data.role);
  }
  document.getElementById("agentStageStrip").innerHTML = STAGE_ROLES.map(([role, label]) => {
    let cls = "";
    if (status === "running" && activeRole === role) cls = "running";
    else if (status === "waiting_local_browser" && role === "probe") cls = "warn";
    else if (seen.has(role)) cls = "ok";
    return `<span class="step-chip ${cls}">${label}</span>`;
  }).join("");
}

async function previewTarget() {
  try {
    let sample = null;
    const rawSample = document.getElementById("inSample").value.trim();
    if (rawSample) sample = JSON.parse(rawSample);
    const res = await api("/api/agent/target/normalize", {
      method: "POST",
      body: JSON.stringify({
        url: document.getElementById("inUrl").value,
        goal_text: document.getElementById("inGoal").value,
        structured_sample: sample,
      }),
    });
    const pre = document.getElementById("targetPreview");
    pre.classList.remove("hidden");
    pre.textContent = JSON.stringify(res.target, null, 2);
  } catch (err) {
    alert("目标解析失败：" + err.message);
  }
}

document.getElementById("intakeForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const submitBtn = document.getElementById("intakeSubmitBtn");
  submitBtn.disabled = true;
  submitBtn.textContent = "已派发...";
  try {
    let sample = null;
    const rawSample = document.getElementById("inSample").value.trim();
    if (rawSample) sample = JSON.parse(rawSample);
    const res = await api("/api/agent/intake", {
      method: "POST",
      body: JSON.stringify({
        url: document.getElementById("inUrl").value,
        goal_text: document.getElementById("inGoal").value,
        structured_sample: sample,
        use_llm: document.getElementById("inUseLlm").checked,
        async: true,
      }),
    });
    await refreshSessionsOnly();
    await openSession(res.session_id);
  } catch (err) {
    alert("提交接入失败：" + err.message);
  } finally {
    submitBtn.disabled = false;
    submitBtn.textContent = "提交主控接入";
  }
});

async function refreshSessionsOnly() {
  const data = await api("/api/agent/sessions");
  renderSessions(data.sessions || []);
}

function renderSessions(sessions) {
  document.getElementById("sessionCountBadge").textContent = sessions.length;
  const el = document.getElementById("sessionList");
  el.innerHTML = sessions.length
    ? sessions.map((s) => `
      <div class="list-item ${selectedSession === s.session_id ? "selected" : ""}" onclick="openSession('${esc(s.session_id)}')">
        <div style="min-width:0;">
          <div style="font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(s.title)}</div>
          <div class="muted-xs">派单 ${s.ticket_count} · 判断 ${s.decision_count} · ${esc((s.updated_at || "").slice(11, 19))}</div>
        </div>
        ${pillForSessionStatus(s.status, s.active_role)}
      </div>`).join("")
    : '<div class="muted-xs">暂无协作会话。</div>';
}

function closeEventStream() {
  if (activeEventSource) {
    activeEventSource.close();
    activeEventSource = null;
  }
  const sseEl = document.getElementById("sseStatusBadge");
  if (sseEl) sseEl.classList.add("hidden");
}

function copyText(text, btn) {
  navigator.clipboard.writeText(text).then(() => {
    const old = btn.textContent;
    btn.textContent = "已复制";
    setTimeout(() => { btn.textContent = old; }, 1200);
  });
}

async function attachLocalBrowser(sid) {
  const cdpInput = document.getElementById(`localCdpUrl-${sid}`);
  const chk = document.getElementById(`localIncogChk-${sid}`);
  const btn = document.getElementById(`localAttachBtn-${sid}`);
  if (!chk || !chk.checked) {
    alert("请先勾选确认：已以【无痕模式 --incognito】启动本地真实 Google Chrome。");
    return;
  }
  const cdpUrl = (cdpInput && cdpInput.value.trim()) || "http://127.0.0.1:19222";
  if (btn) { btn.disabled = true; btn.textContent = "正在接入本地无痕 Chrome..."; }
  try {
    await api(`/api/agent/sessions/${encodeURIComponent(sid)}/attach-local-browser`, {
      method: "POST",
      body: JSON.stringify({
        cdp_url: cdpUrl,
        incognito_confirmed: true,
        use_llm: document.getElementById("inUseLlm").checked,
      }),
    });
    await openSession(sid);
  } catch (err) {
    alert("接入失败：" + err.message);
    if (btn) { btn.disabled = false; btn.textContent = "已启动本地无痕 Chrome，继续探测"; }
  }
}

function buildEventHtml(ev, sid) {
  const ts = esc((ev.timestamp || "").slice(11, 19));
  if (ev.type === "dispatch") {
    const t = ev.data || {};
    return `<div class="result-card dispatch">
      <div class="row-gap" style="justify-content:space-between;">
        <div><strong>派单 → ${esc(ROLE_NAMES[t.target_role] || t.target_role)}</strong> <span class="pill">prompt ${esc(t.prompt_version)}</span></div>
        <span class="muted-xs">${ts} · ${esc(t.ticket_id)}</span>
      </div>
      <div class="muted-sm">目的：${esc(t.purpose)}</div>
    </div>`;
  }
  if (ev.type === "decision") {
    const dec = ev.data || {};
    const body = dec.body || {};
    const isBlocked = /阻断|暂不|blocked|未通过|等待用户接入/i.test(body.decision || "");
    const refs = (dec.artifact_refs || []).length
      ? `<div class="muted-xs">产物：${dec.artifact_refs.map((r) => `<code>${esc(r.split(/[\\/]/).slice(-2).join("/"))}</code>`).join(" ")}</div>`
      : "";
    return `<div class="result-card decision ${isBlocked ? "blocked" : ""}">
      <div class="row-gap" style="justify-content:space-between;">
        <div><strong>${esc(ROLE_NAMES[dec.role] || dec.role)}</strong> <span class="pill">prompt ${esc(dec.prompt_version)}</span></div>
        <span class="muted-xs">${ts}</span>
      </div>
      <div><strong>decision：</strong>${esc(body.decision)}</div>
      <div class="muted-sm"><strong>basis：</strong>${esc(body.basis)}</div>
      ${refs}
    </div>`;
  }
  if (ev.type === "local_browser_request") {
    const d = ev.data || {};
    const cmds = d.commands || {};
    const winCmd = cmds.windows_powershell || "";
    const tunCmd = cmds.ssh_reverse_tunnel || "";
    return `<div class="local-browser-card">
      <h3>请求接入用户本地 Google Chrome（无痕模式 --incognito）</h3>
      <div class="muted-sm"><strong>云端受阻原因：</strong>${esc(d.reason || "云端有头 CDP 无法访问目标页面")}</div>
      <div class="muted-xs">Step 1 · 本机以无痕模式启动真实 Google Chrome（Windows PowerShell）：</div>
      <div class="cmd-copy-row">
        <pre class="code-box">${esc(winCmd)}</pre>
        <button class="btn xs" onclick='copyText(${JSON.stringify(winCmd)}, this)'>复制</button>
      </div>
      <div class="muted-xs">Step 2 · 建立 SSH 反向隧道映射至云端：</div>
      <div class="cmd-copy-row">
        <pre class="code-box">${esc(tunCmd)}</pre>
        <button class="btn xs" onclick='copyText(${JSON.stringify(tunCmd)}, this)'>复制</button>
      </div>
      <div class="row-gap">
        <input id="localCdpUrl-${esc(sid)}" type="text" value="${esc(d.default_cdp_url || "http://127.0.0.1:19222")}" style="flex:1;min-width:190px;" />
        <label class="inline-check" style="font-size:12px;">
          <input id="localIncogChk-${esc(sid)}" type="checkbox" /> 已确认以无痕模式（--incognito）启动
        </label>
        <button id="localAttachBtn-${esc(sid)}" class="btn primary sm" onclick="attachLocalBrowser('${esc(sid)}')">已启动本地无痕 Chrome，继续探测</button>
      </div>
    </div>`;
  }
  if (ev.type === "status") {
    const d = ev.data || {};
    const msg = d.progress_message || (d.status === "blocked" ? "会话已阻断" : d.status === "completed" ? "会话已完成" : `状态：${d.status}`);
    return `<div class="result-card status">
      <div class="row-gap" style="justify-content:space-between;">
        <span>${pillForSessionStatus(d.status, d.active_role)} ${esc(msg)}</span>
        <span class="muted-xs">${ts}</span>
      </div>
    </div>`;
  }
  return "";
}

async function openSession(sid) {
  closeEventStream();
  selectedSession = sid;
  renderedEventCount = 0;

  const d = await api(`/api/agent/sessions/${encodeURIComponent(sid)}`);
  const s = d.session || {};
  const events = d.events || [];
  document.getElementById("timelineTitle").textContent = s.title || sid;
  document.getElementById("timelineStatusBadge").outerHTML = `<span id="timelineStatusBadge">${pillForSessionStatus(s.status, s.active_role)}</span>`;
  document.getElementById("timelineProgress").textContent = s.progress_message || (d.target && d.target.url) || "";
  renderStageStrip(events, s.status, s.active_role);

  const box = document.getElementById("sessionTimeline");
  box.innerHTML = events.length ? events.map((e) => buildEventHtml(e, sid)).join("") : '<div class="empty-state">等待主控派发首个任务...</div>';
  renderedEventCount = events.length;
  box.scrollTop = box.scrollHeight;
  await refreshSessionsOnly();

  if (s.status === "running" || s.status === "active") {
    const sseBadge = document.getElementById("sseStatusBadge");
    sseBadge.className = "pill pill-ok";
    sseBadge.innerHTML = '<span class="dot pulse"></span>实时流';
    const es = new EventSource(`/api/agent/sessions/${encodeURIComponent(sid)}/stream`);
    activeEventSource = es;
    let streamIdx = 0;
    const liveEvents = [...events];
    es.onmessage = (msg) => {
      const ev = JSON.parse(msg.data);
      if (ev.type === "done") {
        closeEventStream();
        const doneS = ev.data || {};
        document.getElementById("timelineStatusBadge").outerHTML = `<span id="timelineStatusBadge">${pillForSessionStatus(doneS.status, "")}</span>`;
        renderStageStrip(liveEvents, doneS.status, "");
        refreshAll();
        return;
      }
      streamIdx += 1;
      if (streamIdx <= renderedEventCount) return;
      if (renderedEventCount === 0) box.innerHTML = "";
      liveEvents.push(ev);
      box.insertAdjacentHTML("beforeend", buildEventHtml(ev, sid));
      renderedEventCount = streamIdx;
      if (ev.type === "status" && ev.data) {
        document.getElementById("timelineStatusBadge").outerHTML = `<span id="timelineStatusBadge">${pillForSessionStatus(ev.data.status, ev.data.active_role)}</span>`;
        if (ev.data.progress_message) document.getElementById("timelineProgress").textContent = ev.data.progress_message;
        renderStageStrip(liveEvents, ev.data.status, ev.data.active_role);
      }
      box.scrollTop = box.scrollHeight;
    };
    es.onerror = () => closeEventStream();
  }
}

/* ---------------- Config, Prompts & Templates ---------------- */
function renderLlmConfig(llm) {
  const badge = document.getElementById("llmBadge");
  badge.className = "pill " + (llm.valid ? "pill-ok" : "pill-warn");
  badge.innerHTML = `<span class="dot"></span>${llm.valid ? "7 角色模型就绪" : `模型缺 ${llm.errors.length} 项`}`;
  document.getElementById("llmFilePath").textContent = `配置文件：${llm.config_file || "config/agents/llm.yaml"}`;

  const errEl = document.getElementById("llmErrors");
  if (llm.errors && llm.errors.length) {
    errEl.classList.remove("hidden");
    errEl.textContent = "配置校验未通过：" + llm.errors.map((e) => `${e.role}.${e.field}`).join("、");
  } else {
    errEl.classList.add("hidden");
  }

  document.getElementById("llmGrid").innerHTML = Object.entries(llm.roles || {}).map(([role, r]) => `
    <div class="llm-card" data-role="${esc(role)}">
      <div class="row-gap" style="justify-content:space-between;">
        <strong>${esc(r.name)} (${esc(role)})</strong>
        <span class="pill ${r.configured ? "pill-ok" : "pill-fail"}">${r.configured ? "就绪" : "缺项"}</span>
      </div>
      <input type="text" data-field="base_url" value="${esc(r.base_url)}" placeholder="base_url" />
      <input type="password" data-field="api_key" value="" placeholder="api_key（当前：${esc(r.api_key_masked || "未填写")}）" />
      <input type="text" data-field="model" value="${esc(r.model)}" placeholder="model" />
      <input type="text" data-field="reasoning_effort" value="${esc(r.reasoning_effort || "")}" placeholder="reasoning_effort（可选）" />
    </div>`).join("");
}

document.getElementById("saveLlmBtn").addEventListener("click", async () => {
  const updates = {};
  document.querySelectorAll(".llm-card").forEach((card) => {
    const role = card.dataset.role;
    updates[role] = {};
    card.querySelectorAll("input[data-field]").forEach((inp) => {
      const f = inp.dataset.field;
      if (f === "api_key" && !inp.value.trim()) return;
      updates[role][f] = inp.value.trim();
    });
  });
  const res = await api("/api/agent/config", { method: "POST", body: JSON.stringify({ agents: updates }) });
  renderLlmConfig(res);
});

function renderPromptEditor() {
  const sel = document.getElementById("promptRoleSelect");
  const cur = sel.value || "controller";
  if (!sel.options.length) {
    Object.keys(promptsCache).forEach((r) => {
      const opt = document.createElement("option");
      opt.value = r; opt.textContent = ROLE_NAMES[r] || r;
      sel.appendChild(opt);
    });
    sel.onchange = renderPromptEditor;
  }
  sel.value = cur;
  const p = promptsCache[cur];
  if (!p) return;
  document.getElementById("promptMeta").textContent = `生效 ${p.version} · 共 ${(p.versions || []).length} 版`;
  document.getElementById("promptEditor").value = p.content || "";
}

async function savePrompt() {
  const role = document.getElementById("promptRoleSelect").value;
  const content = document.getElementById("promptEditor").value;
  const note = document.getElementById("promptNote").value;
  await api("/api/agent/prompts", {
    method: "POST",
    body: JSON.stringify({ role, content, note, actor_role: "designer", enable: true }),
  });
  await refreshAll();
  alert(`已为 ${role} 启用新提示词版本（在途工单不受影响）。`);
}

async function renderTemplates() {
  const sel = document.getElementById("templateRoleSelect");
  const roles = ["probe", "build", "schedule", "execute", "clean", "inspect"];
  if (!sel.options.length) {
    roles.forEach((r) => {
      const opt = document.createElement("option");
      opt.value = r; opt.textContent = ROLE_NAMES[r] || r;
      sel.appendChild(opt);
    });
    sel.onchange = renderTemplates;
  }
  const role = sel.value || "probe";
  const data = await api(`/api/agent/templates?role=${encodeURIComponent(role)}`);
  const renderKind = (title, items) => `
    <div class="muted-xs" style="font-weight:600;margin-top:6px;">${title} (${(items || []).length})</div>
    ${(items || []).map((t) => `
      <div class="list-item" style="cursor:default;">
        <div style="min-width:0;">
          <strong>${esc(t.name)}</strong> <span class="pill pill-accent">${esc(t.latest_version)}</span>
          <div class="muted-xs">${esc((t.versions[t.versions.length - 1] || {}).summary || "")}</div>
        </div>
        <span class="pill pill-ok">单测通过</span>
      </div>`).join("")}`;
  document.getElementById("templateList").innerHTML =
    renderKind("基础模板 templates/basic/", data.basic) +
    renderKind("组合模板 templates/composite/", data.composite);
}

/* ---------------- Nodes & sing-box ---------------- */
function renderNodes(nodes, singbox = {}) {
  const sbBadge = document.getElementById("singboxStatusBadge");
  if (sbBadge) {
    sbBadge.className = "pill " + (singbox.running ? "pill-ok" : (singbox.binary ? "pill-accent" : "pill-fail"));
    sbBadge.textContent = singbox.running ? `运行中 (${(singbox.active_ports || []).join(",")})` : (singbox.binary ? "已就绪" : "未安装");
  }
  const sbErr = document.getElementById("singboxError");
  if (sbErr) {
    if (singbox.last_error) {
      sbErr.classList.remove("hidden");
      sbErr.textContent = singbox.last_error;
    } else {
      sbErr.classList.add("hidden");
    }
  }

  const sbNodes = nodes.filter((n) => n.mode === "singbox");
  const opts = sbNodes.map((n) => `<option value="${esc(n.node_id)}">${esc(n.name)} (${esc(n.role || "relay")})</option>`).join("");
  const rSel = document.getElementById("chainRelaySelect");
  const eSel = document.getElementById("chainExitSelect");
  if (rSel) rSel.innerHTML = opts || '<option value="">请先导入 URL 节点</option>';
  if (eSel) eSel.innerHTML = opts || '<option value="">请先导入 URL 节点</option>';

  document.getElementById("nodesList").innerHTML = nodes.map((n) => {
    const avCls = n.mode === "chain" ? "chain" : (n.mode === "singbox" ? "relay" : "");
    const tag = n.mode === "chain" ? "CH" : (n.mode === "singbox" ? "SB" : (n.mode === "cdp" || n.mode === "local_cdp" ? "CR" : "ND"));
    return `
      <div class="source-row">
        <div class="row-gap" style="flex-wrap:nowrap;min-width:0;">
          <span class="avatar ${avCls}">${tag}</span>
          <div style="min-width:0;">
            <div class="row-gap">
              <strong>${esc(n.name)}</strong>
              <span class="pill">${esc(n.mode)}${n.role ? " · " + esc(n.role) : ""}</span>
            </div>
            <div class="muted-xs">${esc(n.node_id)}${n.endpoint ? " · " + esc(n.endpoint) : ""}${n.server_hint ? " · " + esc(n.server_hint) : ""}${n.mode === "chain" ? " · " + esc(n.relay_node_id) + " → " + esc(n.exit_node_id) : ""}</div>
            <div class="row-gap" style="margin-top:4px;">${(n.capabilities || []).map((c) => `<span class="step-chip">${esc(c)}</span>`).join("")}</div>
          </div>
        </div>
        <div class="muted-xs">并发 ${n.max_concurrency || 4}</div>
        <div class="row-gap">
          <button class="btn xs ${n.enabled ? "primary" : ""}" onclick="toggleNode('${esc(n.node_id)}', ${!n.enabled})">
            ${n.enabled ? "已启用" : "已停用"}
          </button>
          ${(n.mode === "singbox" || n.mode === "chain") ? `<button class="btn xs" onclick="deleteNode('${esc(n.node_id)}')">删除</button>` : ""}
        </div>
      </div>`;
  }).join("");
}

async function toggleNode(nodeId, enabled) {
  await api("/api/nodes", { method: "POST", body: JSON.stringify({ node_id: nodeId, enabled }) });
  await refreshAll();
}

async function deleteNode(nodeId) {
  try {
    await api("/api/nodes/delete", { method: "POST", body: JSON.stringify({ node_id: nodeId }) });
    await refreshAll();
  } catch (err) {
    alert("删除失败：" + err.message);
  }
}

async function reloadSingbox() {
  await api("/api/nodes/reload", { method: "POST", body: "{}" });
  await refreshAll();
}

document.getElementById("importNodeForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/nodes/import", {
      method: "POST",
      body: JSON.stringify({
        uris: document.getElementById("importNodeUris").value,
        role: document.getElementById("importNodeRole").value,
      }),
    });
    document.getElementById("importNodeUris").value = "";
    await refreshAll();
  } catch (err) {
    alert("导入失败：" + err.message);
  }
});

document.getElementById("chainNodeForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/nodes/chain", {
      method: "POST",
      body: JSON.stringify({
        relay_node_id: document.getElementById("chainRelaySelect").value,
        exit_node_id: document.getElementById("chainExitSelect").value,
        name: document.getElementById("chainNodeName").value,
      }),
    });
    document.getElementById("chainNodeName").value = "";
    await refreshAll();
  } catch (err) {
    alert("创建链式代理失败：" + err.message);
  }
});

refreshAll();
