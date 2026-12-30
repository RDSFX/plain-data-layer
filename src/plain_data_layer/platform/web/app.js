let stateCache = null;
let promptsCache = {};
let selectedBatch = null;
let selectedSession = null;

const VIEW_META = {
  pipelines: ["流水线与版本", "平台与独立命令行共享同一份流程包；日常运行告警不自动唤起 Agent。"],
  inspector: ["体检与原始溯源", "从异常字段穿透至记录、原始响应与请求尝试；人工确认后发起修正。"],
  workbench: ["Agent 协作台", "自然语言或结构化目标接入，按发生顺序查看主控派单与专职 decision / basis。"],
  config: ["Agent 配置与模板库", "7 角色模型渠道配置、设计者提示词版本管理，以及 basic / composite 模板库。"],
  nodes: ["节点管理", "声明各执行节点能力（HTTP / 无头浏览器 / 有头 CDP）、并发与启停状态。"],
};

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

function badgeForExit(code) {
  if (code === 0) return '<span class="badge badge-ok">通过 (exit 0)</span>';
  if (code === 2) return '<span class="badge badge-warn">质量阻断 (exit 2)</span>';
  if (code === 3) return '<span class="badge badge-fail">执行失败 (exit 3)</span>';
  return '<span class="badge">未运行</span>';
}

function switchView(view) {
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
  const [t, d] = VIEW_META[view] || [view, ""];
  document.getElementById("viewTitle").textContent = t;
  document.getElementById("viewDesc").textContent = d;
}

document.querySelectorAll(".nav-item").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.view)));
document.getElementById("themeToggle").addEventListener("click", () => {
  const root = document.documentElement;
  root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark";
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
    document.getElementById("serverTime").textContent = `更新时间 ${st.server_time}`;
    renderPipelines(st);
    renderSchedules(st.schedules || []);
    renderBatchList(st);
    renderSessions(sessions.sessions || []);
    renderLlmConfig(llm);
    renderPromptEditor();
    renderTemplates();
    renderNodes(st.nodes || [], st.singbox || {});
  } catch (e) {
    alert("刷新失败：" + e.message);
  }
}

function renderPipelines(st) {
  const box = document.getElementById("pipelinesContainer");
  box.innerHTML = "";
  for (const dom of st.domains || []) {
    const card = document.createElement("div");
    card.className = "card";
    const rows = (dom.sources || []).map((s) => {
      const vers = Object.keys(s.versions || {});
      const verOpts = vers.map((v) => `<option value="${esc(v)}" ${v === s.active_version ? "selected" : ""}>${esc(v)}</option>`).join("");
      const latest = s.latest_batch;
      const active = s.active_batch;
      return `
        <div class="source-row">
          <div>
            <strong>${esc(s.source_id)}</strong>
            <span class="badge badge-accent">${esc(s.active_version || "无版本")}</span>
            ${latest ? badgeForExit(latest.exit_code) : badgeForExit(null)}
            <div class="muted-xs">${esc(s.url)} · 已放行批次：${esc(active ? active.run_id : "无")}</div>
          </div>
          <div class="row-gap">
            <select id="ver-${esc(s.source_id)}">${verOpts}</select>
            <button class="btn btn-sm" onclick="switchSourceVersion('${esc(s.source_id)}')">切换版本</button>
          </div>
          <div class="row-gap">
            <button class="btn btn-primary btn-sm" onclick="runSourceNow('${esc(s.source_id)}')">单跑</button>
            <a class="btn btn-sm" href="/api/sources/${encodeURIComponent(s.source_id)}/export?version=${encodeURIComponent(s.active_version || "v1")}" target="_blank">导出包</a>
          </div>
        </div>`;
    }).join("");
    card.innerHTML = `
      <div class="card-head">
        <h2>${esc(dom.name)} (${esc(dom.domain)})</h2>
        <span class="muted-xs">${(dom.sources || []).length} 个数据源</span>
      </div>
      <div class="stack-sm">${rows || '<div class="muted-sm">暂无已发布数据源，可在 Agent 协作台接入。</div>'}</div>`;
    box.appendChild(card);
  }
}

async function runSourceNow(sourceId) {
  try {
    const res = await api(`/api/sources/${encodeURIComponent(sourceId)}/run`, { method: "POST", body: JSON.stringify({}) });
    await refreshAll();
    selectedBatch = res;
    loadBatchDetail(res.run_id);
    switchView("inspector");
  } catch (e) {
    alert("运行失败：" + e.message);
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
    const rows = (pairs || []).slice(0, 6).map(([k, v]) => `
      <div class="bar-row">
        <span style="min-width:56px;">${esc(k)}</span>
        <div class="bar-fill" style="width:${Math.round((v / maxv) * 80)}px;"></div>
        <span class="muted-xs">${v}</span>
      </div>`).join("");
    return `<div class="agg-stat"><div class="agg-stat-title">${title}</div>${rows || '<div class="muted-xs">暂无</div>'}</div>`;
  };
  document.getElementById("aggregateCards").innerHTML = `
    <div class="agg-stat"><div class="agg-stat-title">已放行记录总数</div><div class="agg-stat-val">${data.total_records}</div></div>
    <div class="agg-stat"><div class="agg-stat-title">参与聚合源数</div><div class="agg-stat-val">${(data.used_batches || []).length}</div></div>
    ${makeBars("按数据源", dims.by_source)}
    ${makeBars("按城市", dims.by_city)}
    ${makeBars("按关键词命中", dims.by_keyword)}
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
      <div class="list-item">
        <div>
          <strong>${esc(s.name)}</strong> <span class="badge badge-accent">${esc(s.cron)}</span>
          <div class="muted-xs">源：${esc(s.source_id)} · 下次执行：${esc(s.next_run_at || "未计算")}</div>
        </div>
        ${s.last_exit_code !== null && s.last_exit_code !== undefined ? badgeForExit(s.last_exit_code) : '<span class="badge">待触发</span>'}
      </div>`).join("")
    : '<div class="muted-sm">暂无定时任务。</div>';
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
    alert("创建定时任务失败：" + err.message);
  }
});

function renderBatchList(st) {
  const batches = [];
  for (const d of st.domains || []) {
    for (const s of d.sources || []) {
      for (const b of s.recent_batches || []) batches.push(b);
    }
  }
  batches.sort((a, b) => (b.started_at || "").localeCompare(a.started_at || ""));
  const el = document.getElementById("batchList");
  el.innerHTML = batches.length
    ? batches.map((b) => `
      <div class="list-item ${selectedBatch && selectedBatch.run_id === b.run_id ? "selected" : ""}" onclick="loadBatchDetail('${esc(b.run_id)}')">
        <div>
          <strong>${esc(b.source_id)}</strong> · <span class="muted-xs">${esc(b.flow_version)} (${esc(b.mode)})</span>
          <div class="muted-xs">${esc(b.run_id)}</div>
        </div>
        ${badgeForExit(b.exit_code)}
      </div>`).join("")
    : '<div class="muted-sm">暂无运行批次。</div>';
}

async function loadBatchDetail(runId) {
  const detail = await api(`/api/batches/${encodeURIComponent(runId)}`);
  selectedBatch = detail.run;
  const q = detail.quality;
  const btn = document.getElementById("initiateRevisionBtn");
  btn.disabled = false;
  btn.onclick = () => initiateRevision(detail.run.source_id, detail.run.run_id);

  const recsHtml = (detail.clean || []).map((r) => {
    const rid = r.record_id;
    const hasAnom = (r.anomalies || []).length > 0;
    return `<button class="btn btn-sm ${hasAnom ? "btn-warn" : ""}" onclick="loadProvenance('${esc(runId)}','${esc(rid)}')">${esc(rid)}${hasAnom ? " ⚠" : ""}</button>`;
  }).join(" ");

  document.getElementById("batchDetailBox").innerHTML = `
    <div class="row-gap">
      ${badgeForExit(q.exit_code)}
      <span class="badge">任务 ${q.logical_tasks}</span>
      <span class="badge">尝试 ${q.attempts}</span>
      <span class="badge">超时恢复 ${q.recovered_timeouts}</span>
      <span class="badge">唯一记录 ${q.unique_records}</span>
      <span class="badge">模型调用 ${detail.run.model_calls}</span>
    </div>
    <div class="muted-xs">基线：${esc(q.baseline || "无（首次运行）")} · 站点请求数：${detail.run.site_requests}</div>
    ${q.reasons && q.reasons.length ? `<div class="alert">${esc(q.reasons.join("；"))}</div>` : ""}
    <div class="muted-xs">原始缺失：${esc(JSON.stringify(q.source_missing))} · 清洗新增缺失：${esc(JSON.stringify(q.clean_missing))}</div>
    <div class="row-gap" style="margin-top:6px;">${recsHtml || '<span class="muted-xs">无清洗记录</span>'}</div>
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
  await loadSessionDetail(sess.session_id);
  switchView("workbench");
}

async function previewTarget() {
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
  pre.textContent = JSON.stringify(res, null, 2);
}

document.getElementById("intakeForm").addEventListener("submit", async (e) => {
  e.preventDefault();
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
      }),
    });
    await refreshAll();
    await loadSessionDetail(res.session_id);
  } catch (err) {
    alert("接入失败：" + err.message);
  }
});

function renderSessions(sessions) {
  const el = document.getElementById("sessionList");
  el.innerHTML = sessions.length
    ? sessions.map((s) => `
      <div class="list-item ${selectedSession === s.session_id ? "selected" : ""}" onclick="loadSessionDetail('${esc(s.session_id)}')">
        <div>
          <strong>${esc(s.title)}</strong>
          <div class="muted-xs">${esc(s.session_id)} · 派单 ${s.ticket_count} · 判断 ${s.decision_count}</div>
        </div>
        <span class="badge ${s.kind === "revision" ? "badge-warn" : "badge-accent"}">${esc(s.kind)}</span>
      </div>`).join("")
    : '<div class="muted-sm">暂无协作会话。</div>';
}

async function loadSessionDetail(sid) {
  selectedSession = sid;
  const d = await api(`/api/agent/sessions/${encodeURIComponent(sid)}`);
  const events = d.events || [];
  const box = document.getElementById("sessionTimeline");
  box.innerHTML = events.length
    ? events.map((ev) => {
      if (ev.type === "dispatch") {
        const t = ev.data;
        return `<div class="timeline-card dispatch">
          <div><strong>派单 → ${esc(t.target_role)}</strong> <span class="badge">prompt ${esc(t.prompt_version)}</span> <span class="muted-xs">${esc(t.ticket_id)}</span></div>
          <div>目的：${esc(t.purpose)}</div>
        </div>`;
      }
      const dec = ev.data;
      return `<div class="timeline-card decision">
        <div><strong>${esc(dec.role)} 判断</strong> <span class="badge">prompt ${esc(dec.prompt_version)}</span> <span class="muted-xs">${esc(dec.timestamp)}</span></div>
        <div><strong>decision：</strong>${esc(dec.body.decision)}</div>
        <div class="muted-sm"><strong>basis：</strong>${esc(dec.body.basis)}</div>
      </div>`;
    }).join("")
    : '<div class="muted-sm">该会话尚无派单或判断记录。</div>';
}

function renderLlmConfig(llm) {
  const badge = document.getElementById("llmBadge");
  badge.className = "badge " + (llm.valid ? "badge-ok" : "badge-warn");
  badge.textContent = llm.valid ? "7 角色模型已就绪" : `模型配置缺 ${llm.errors.length} 项`;
  document.getElementById("llmFilePath").textContent = `配置文件：${llm.config_file || "config/agents/llm.yaml"}`;

  const errEl = document.getElementById("llmErrors");
  if (llm.errors && llm.errors.length) {
    errEl.classList.remove("hidden");
    errEl.textContent = "配置校验未通过：" + llm.errors.map((e) => `${e.role}.${e.field}`).join("、");
  } else {
    errEl.classList.add("hidden");
  }

  const grid = document.getElementById("llmGrid");
  grid.innerHTML = Object.entries(llm.roles || {}).map(([role, r]) => `
    <div class="llm-card" data-role="${esc(role)}">
      <div class="row-gap" style="justify-content:space-between;">
        <strong>${esc(r.name)} (${esc(role)})</strong>
        <span class="badge ${r.configured ? "badge-ok" : "badge-fail"}">${r.configured ? "已配置" : "缺必填项"}</span>
      </div>
      <input type="text" data-field="base_url" value="${esc(r.base_url)}" placeholder="base_url（如 https://api.openai.com/v1）" />
      <input type="password" data-field="api_key" value="" placeholder="api_key（当前：${esc(r.api_key_masked || "未填写")}）" />
      <input type="text" data-field="model" value="${esc(r.model)}" placeholder="model（必填）" />
      <input type="text" data-field="reasoning_effort" value="${esc(r.reasoning_effort || "")}" placeholder="reasoning_effort（可选：low/medium/high）" />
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
      opt.value = r; opt.textContent = r;
      sel.appendChild(opt);
    });
    sel.onchange = renderPromptEditor;
  }
  sel.value = cur;
  const p = promptsCache[cur];
  if (!p) return;
  document.getElementById("promptMeta").textContent = `当前生效版本：${p.version} · 共 ${(p.versions || []).length} 个历史版本`;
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
  alert(`已为 ${role} 保存并启用新提示词版本（在途工单不受影响）。`);
}

async function renderTemplates() {
  const sel = document.getElementById("templateRoleSelect");
  const roles = ["probe", "build", "schedule", "execute", "clean", "inspect"];
  if (!sel.options.length) {
    roles.forEach((r) => {
      const opt = document.createElement("option");
      opt.value = r; opt.textContent = r;
      sel.appendChild(opt);
    });
    sel.onchange = renderTemplates;
  }
  const role = sel.value || "probe";
  const data = await api(`/api/agent/templates?role=${encodeURIComponent(role)}`);
  const renderKind = (title, items) => `
    <div class="muted-xs" style="font-weight:700;margin-top:4px;">${title}</div>
    ${(items || []).map((t) => `
      <div class="list-item">
        <div>
          <strong>${esc(t.name)}</strong> <span class="badge badge-accent">${esc(t.latest_version)}</span>
          <div class="muted-xs">${esc((t.versions[t.versions.length - 1] || {}).summary || "")}</div>
        </div>
        <span class="badge badge-ok">单测通过</span>
      </div>`).join("")}`;
  document.getElementById("templateList").innerHTML =
    renderKind("基础模板 (templates/basic/)", data.basic) +
    renderKind("组合模板 (templates/composite/)", data.composite);
}

function renderNodes(nodes, singbox = {}) {
  const sbBadge = document.getElementById("singboxStatusBadge");
  if (sbBadge) {
    sbBadge.className = "badge " + (singbox.running ? "badge-ok" : (singbox.binary ? "badge-warn" : "badge-fail"));
    sbBadge.textContent = singbox.running
      ? `sing-box 运行中 (端口 ${(singbox.active_ports || []).join(",")})`
      : (singbox.binary ? "sing-box 已就绪（未启动代理）" : "未检测到 sing-box");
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
  if (rSel) rSel.innerHTML = opts || '<option value="">请先通过 URL 导入节点</option>';
  if (eSel) eSel.innerHTML = opts || '<option value="">请先通过 URL 导入节点</option>';

  document.getElementById("nodesList").innerHTML = nodes.map((n) => `
    <div class="source-row">
      <div>
        <strong>${esc(n.name)}</strong> <span class="badge">${esc(n.mode)}${n.role ? " · " + esc(n.role) : ""}</span>
        <div class="muted-xs">${esc(n.node_id)}${n.endpoint ? " · 代理入口 " + esc(n.endpoint) : ""}${n.server_hint ? " · 远端 " + esc(n.server_hint) : ""}${n.mode === "chain" ? " · 链路 " + esc(n.relay_node_id) + " → " + esc(n.exit_node_id) : ""}</div>
        <div class="row-gap" style="margin-top:4px;">${(n.capabilities || []).map((c) => `<span class="badge">${esc(c)}</span>`).join("")}</div>
      </div>
      <div class="muted-xs">最大并发 ${n.max_concurrency || 4} · 限速 ${n.rate_limit_rps || 10} rps</div>
      <div class="row-gap">
        <button class="btn btn-sm ${n.enabled ? "btn-primary" : ""}" onclick="toggleNode('${esc(n.node_id)}', ${!n.enabled})">
          ${n.enabled ? "已启用" : "已停用"}
        </button>
        ${(n.mode === "singbox" || n.mode === "chain") ? `<button class="btn btn-sm" onclick="deleteNode('${esc(n.node_id)}')">删除</button>` : ""}
      </div>
    </div>`).join("");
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
    alert("删除节点失败：" + err.message);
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
    alert("导入节点失败：" + err.message);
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
