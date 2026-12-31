/* plain-data-layer · Console App (data-flow Design v1.0, Paginated, PGSQL-ready) */
let stateCache = null;
let promptsCache = {};
let llmCache = null;
let dbCache = null;
let customAgentsCache = [];
let customPresetsCache = [];
let customToolProfiles = {};
let customHookStages = {};
let customAgentPage = 1;

// Orchestrations designer state
let orchsCache = [];
let orchAvailableRoles = [];
let orchCategories = {};
let orchConditions = {};
let orchFailurePolicies = {};
let orchPromptFieldTypes = {};
let sessionsCache = [];
let orchPage = 1;
let selectedOrchId = "";
let orchDraft = null;
let selectedOrchStepIdx = 0;
let orchDirty = false;
let selectedWbOrchId = "orch_intake_full";
let wbSessionPage = 1;

function openWorkbenchComposerModal() {
  renderWorkbenchOrchSelector();
  renderTaskFields();
  const modal = df.el("wbComposerModal");
  if (modal && !modal.open) modal.showModal();
}

function closeWorkbenchComposerModal() {
  const modal = df.el("wbComposerModal");
  if (modal && modal.open) modal.close();
}

df.el("wbComposerModal")?.addEventListener("click", (e) => {
  if (e.target === e.currentTarget) closeWorkbenchComposerModal();
});
df.el("delSessWrap")?.addEventListener("mouseleave", () => {
  df.el("delSessWrap")?.classList.remove("force-closed");
});

function renderWorkbenchOrchStepChips() {
  const box = df.el("wbOrchStepChips");
  if (!box) return;
  const orchObj = getSelectedWbOrch();
  if (!orchObj) { box.innerHTML = ""; return; }
  let roles = [];
  if (selectedWbOrchId === "orch_custom_agent") {
    const customSel = df.el("wb_role_id")?.value || "";
    roles = customSel ? [customSel] : ["custom_agent"];
  } else {
    roles = (orchObj.steps || []).filter((s) => s.enabled !== false).map((s) => s.role);
  }
  box.innerHTML = roles
    .map((r) => `<span class="wb-step-chip">${df.esc(ROLE_SHORT[r] || r)}</span>`)
    .join('<span class="wb-step-sep">›</span>');
}

const TASK_KIND_TO_ORCH = {
  onboard: "orch_intake_full",
  probe: "orch_probe_only",
  pagination_decide: "orch_pagination_decide",
  fields: "orch_fields_offline",
  warn: "orch_repair_abcd",
};
const ORCH_TO_TASK_KIND = {
  orch_intake_full: "onboard",
  orch_probe_only: "probe",
  orch_pagination_decide: "pagination_decide",
  orch_fields_offline: "fields",
  orch_repair_abcd: "warn",
};

function isCurrentSessionLocked() {
  const s = currentSessionDetail?.session;
  if (!s) return false;
  return Boolean(s.orchestration_locked || (currentSessionDetail?.events || []).length > 0);
}

function getSelectedWbOrch() {
  return orchsCache.find((o) => o.orch_id === selectedWbOrchId) || null;
}

function renderWorkbenchOrchSelector() {
  const sel = df.el("wbOrchSelect");
  const badge = df.el("wbOrchLockBadge");
  const pill = df.el("agentOrchPill");
  const orchTab = df.el("orchTaskTabBtn");
  if (!sel || !badge) return;

  const s = currentSessionDetail?.session || {};
  const locked = isCurrentSessionLocked();
  if (locked && s.orchestration_id) {
    selectedWbOrchId = s.orchestration_id;
  }
  const composerTitle = df.el("wbComposerTitle");
  const openBtnLabel = df.el("openComposerBtnLabel");
  if (composerTitle) composerTitle.textContent = locked ? "追问主控" : "任务派发";
  if (openBtnLabel) openBtnLabel.textContent = locked ? "追问主控" : "任务派发";
  const enabledOrchs = orchsCache.filter((o) => o.enabled !== false);
  const options = enabledOrchs.slice();
  if (selectedWbOrchId && !options.some((o) => o.orch_id === selectedWbOrchId)) {
    options.unshift({
      orch_id: selectedWbOrchId,
      name: s.orchestration_name || selectedWbOrchId,
      builtin: false,
    });
  }
  sel.innerHTML = options.length
    ? options.map((o) => `<option value="${df.esc(o.orch_id)}">${df.esc(o.builtin ? "[内置] " : "[自定义] ")}${df.esc(o.name)}</option>`).join("")
    : `<option value="orch_intake_full">新源接入标准编排</option>`;
  if (selectedWbOrchId) sel.value = selectedWbOrchId;
  sel.disabled = locked;

  if (locked) {
    badge.className = "pill pill-warn";
    badge.textContent = "已锁定（不可变更）";
    if (pill) {
      const o = getSelectedWbOrch();
      pill.classList.remove("hidden");
      pill.textContent = `编排：${o?.name || s.orchestration_name || selectedWbOrchId || "已固定"}`;
    }
  } else {
    badge.className = "pill pill-accent";
    badge.textContent = "开始前可选";
    pill?.classList.add("hidden");
  }
  if (orchTab) {
    orchTab.classList.toggle("hidden", activeTaskKind !== "orchestration");
  }
  renderWorkbenchOrchStepChips();
}

function onWorkbenchOrchChange(orchId) {
  if (isCurrentSessionLocked()) {
    df.toast("会话已开始，编排已锁定不可变更，请新建会话再切换。", true);
    renderWorkbenchOrchSelector();
    return;
  }
  selectedWbOrchId = orchId;
  activeTaskKind = ORCH_TO_TASK_KIND[orchId] || "orchestration";
  renderWorkbenchOrchSelector();
  renderTaskFields();
  renderMainSessionPane();
  renderExpectedFlow();
}

// Active selections
let currentView = "pipelines";
let selectedBatchId = null;
let currentBatchDetail = null;
let selectedSession = null;
let currentSessionDetail = null;
let selectedTicketId = "";
let activeTaskKind = "onboard";
let activeEventSource = null;
let sseRefreshTimer = null;

// Adaptive pagination states (dynamically computed from visible container height)
const adaptivePageSizes = {
  nodes: 12,
  pipe: 8,
  agg: 12,
  insBatch: 10,
  insRec: 14,
  wbSess: 10,
  orch: 10,
  sch: 12,
  hist: 14,
  custom: 12,
  tpl: 12,
  llm: 9,
};
let llmLastPageSize = adaptivePageSizes.llm;

function calcTablePageSize(tbodyId, defaultRowH, minRows, key) {
  const tbody = df.el(tbodyId);
  const wrap = tbody?.closest(".df-table-wrap");
  if (!wrap || wrap.clientHeight < 100) return adaptivePageSizes[key] || minRows;
  const thead = wrap.querySelector("thead");
  const headH = thead && thead.offsetHeight > 0 ? thead.offsetHeight : 34;
  const availH = Math.max(0, wrap.clientHeight - headH - 2);
  const realRows = Array.from(tbody.rows || []).filter((r) => !r.querySelector(".df-empty") && r.offsetHeight >= 22 && r.offsetHeight <= 120);
  const rowH = realRows.length
    ? Math.max(24, Math.min(defaultRowH + 8, Math.round(realRows.reduce((s, r) => s + r.offsetHeight, 0) / realRows.length)))
    : defaultRowH;
  const count = Math.max(minRows, Math.min(100, Math.floor(availH / rowH)));
  adaptivePageSizes[key] = count;
  return count;
}

function calcListPageSize(listId, itemSelector, defaultItemH, minItems, key) {
  const listEl = df.el(listId);
  if (!listEl || listEl.clientHeight < 100) return adaptivePageSizes[key] || minItems;
  const cs = getComputedStyle(listEl);
  const padY = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
  const gap = parseFloat(cs.rowGap) || 0;
  const availH = Math.max(0, listEl.clientHeight - padY - 2);
  const samples = Array.from(listEl.querySelectorAll(itemSelector)).filter((el) => el.offsetHeight >= 24 && el.offsetHeight <= 140);
  const itemH = samples.length
    ? Math.max(24, Math.round(samples.reduce((s, el) => s + el.offsetHeight, 0) / samples.length))
    : defaultItemH;
  const count = Math.max(minItems, Math.min(100, Math.floor((availH + gap) / (itemH + gap))));
  adaptivePageSizes[key] = count;
  return count;
}

function getPipePageSize(expandedCount = 1) {
  const listEl = df.el("domainList");
  if (!listEl || listEl.clientHeight < 120) return adaptivePageSizes.pipe || 8;
  const realRows = Array.from(listEl.querySelectorAll(".pipe-group tbody tr")).filter((r) => !r.querySelector(".df-empty") && r.offsetHeight >= 24 && r.offsetHeight <= 110);
  const rowH = realRows.length
    ? Math.max(28, Math.round(realRows.reduce((s, r) => s + r.offsetHeight, 0) / realRows.length))
    : 48;
  const avail = listEl.clientHeight;
  const chrome = 134; // pipe-head (~52) + thead (~34) + pager (~42) + borders/padding
  let count;
  if (expandedCount <= 1) {
    count = Math.max(5, Math.min(100, Math.floor((avail - chrome) / rowH)));
  } else {
    const share = Math.floor((avail - 12) / Math.min(expandedCount, 2));
    count = Math.max(4, Math.min(100, Math.floor((share - chrome) / rowH)));
  }
  adaptivePageSizes.pipe = count;
  return count;
}

function getAggPageSize() {
  const body = df.el("drawerBody");
  const wrap = body?.querySelector(".df-table-wrap");
  if (wrap && wrap.clientHeight >= 100) {
    const thead = wrap.querySelector("thead");
    const headH = thead && thead.offsetHeight > 0 ? thead.offsetHeight : 34;
    const realRows = Array.from(wrap.querySelectorAll("tbody tr")).filter((r) => !r.querySelector(".df-empty") && r.offsetHeight >= 22 && r.offsetHeight <= 100);
    const rowH = realRows.length ? Math.round(realRows.reduce((s, r) => s + r.offsetHeight, 0) / realRows.length) : 38;
    const count = Math.max(6, Math.min(100, Math.floor((wrap.clientHeight - headH - 2) / rowH)));
    adaptivePageSizes.agg = count;
    return count;
  }
  const estAvail = Math.max(220, (window.innerHeight || 900) - 340);
  const count = Math.max(6, Math.min(100, Math.floor(estAvail / 38)));
  adaptivePageSizes.agg = count;
  return count;
}

let insBatchPage = 1;
let insRecPage = 1;
let aggState = { domain: "recruitment", page: 1, sourceId: "", q: "" };
let nodePage = 1;
let schPage = 1;
let histPage = 1;
let llmPage = 1;
let tplPage = 1;
let tplCache = { role: "", items: [] };
let llmDrafts = {}; // preserve unsaved edits across pages

const VIEW_TITLE = {
  pipelines: "流水线",
  inspector: "体检与溯源",
  workbench: "Agent 协作台",
  orchestrations: "Agent 编排",
  nodes: "节点管理",
  services: "服务与数据库",
  config: "配置与模板",
};

const ROLE_NAMES = {
  controller: "主控 controller",
  probe: "站点探测 probe",
  js_reverse: "JS 逆向 js_reverse",
  build: "采集开发 build",
  schedule: "分页决策 Agent (schedule · 本地)",
  execute: "采集实施 execute",
  clean: "清洗处理 clean",
  inspect: "数据体检 inspect",
  repair: "质检修复 repair",
  template_curator: "模板沉淀 template_curator",
};

const ROLE_SHORT = {
  controller: "主控",
  probe: "探测",
  js_reverse: "逆向",
  build: "开发",
  schedule: "分页",
  execute: "实施",
  clean: "清洗",
  inspect: "体检",
  repair: "修复",
  template_curator: "沉淀",
};

const STAGE_ROLES = [
  ["controller", "主控"],
  ["probe", "站点探测"],
  ["js_reverse", "JS 逆向"],
  ["build", "采集开发"],
  ["schedule", "分页决策"],
  ["clean", "清洗规范"],
  ["execute", "双端实施"],
  ["inspect", "数据体检"],
  ["repair", "质检修复"],
  ["template_curator", "模板沉淀"],
];

const PG_TABLE_DOCS = {
  pdl_sources: "数据源注册表与活跃版本/批次指针",
  pdl_source_versions: "不可变流程包版本与双端验证报告",
  pdl_batches: "运行/试跑/重放批次元数据与质量摘要",
  pdl_clean_records: "已清洗结构化记录（支持异常过滤与 JSONB 查询）",
  pdl_in_flight: "在途批次版本固化锁",
  pdl_nodes: "执行节点与代理链路（不含私有凭据）",
  pdl_schedules: "5 字段 Cron 定时任务（UTC+8）",
  pdl_agent_invocations: "人工发起 Agent 修正审计记录",
  pdl_agent_sessions: "多 Agent 协作会话主表",
  pdl_agent_events: "协作会话事件与工单流",
};

function exitStatusHtml(code) {
  if (code === 0) return df.status("正常放行 (0)", "green");
  if (code === 2) return df.status("带告警放行 (2)", "amber");
  if (code === 3) return df.status("执行失败 (3)", "red");
  return df.status("未运行");
}

function gateDecisionTag(dec) {
  if (dec === "allow") return df.tag("门禁：放行", "green");
  if (dec === "allow_with_warning") return df.tag("门禁：带告警放行", "amber");
  if (dec === "block") return df.tag("门禁：阻断", "red");
  return dec ? df.tag("门禁：" + dec) : "";
}

function sessionStatusHtml(status, activeRole = "") {
  if (status === "running" || status === "active") {
    return `<span class="pill pill-accent"><span class="dot pulse"></span>运行中${activeRole ? " · " + df.esc(activeRole) : ""}</span>`;
  }
  if (status === "waiting_local_browser") return '<span class="pill pill-warn"><span class="dot pulse"></span>待接入本地无痕</span>';
  if (status === "awaiting_approval") return '<span class="pill pill-warn"><span class="dot pulse"></span>待审批上线</span>';
  if (status === "completed") return df.status("已完成", "green");
  if (status === "blocked") return df.status("已阻断", "amber");
  if (status === "error") return df.status("异常", "red");
  if (status === "cancelled") return df.status("已中止");
  return df.status(status || "空闲");
}

/* ---------------- Navigation ---------------- */
function switchView(view) {
  currentView = view;
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
  df.el("viewTitle").textContent = VIEW_TITLE[view] || view;
  df.el("pipePolicyBar")?.classList.toggle("hidden", view !== "pipelines");
  df.el("nodeControlsBar")?.classList.toggle("hidden", view !== "nodes");
  df.el("serviceControlsBar")?.classList.toggle("hidden", view !== "services");
  df.el("orchControlsBar")?.classList.toggle("hidden", view !== "orchestrations");
  df.el("refreshBtn")?.classList.toggle("hidden", view === "workbench");

  if (view === "pipelines") {
    requestAnimationFrame(() => { if (stateCache) renderPipelines(stateCache); });
  } else if (view === "inspector") {
    requestAnimationFrame(() => loadBatchesPage(insBatchPage));
  } else if (view === "workbench") {
    if (!selectedSession) initWorkbenchSession();
    else { renderWorkbenchOrchSelector(); renderTaskFields(); }
    requestAnimationFrame(() => renderSessions(sessionsCache));
  } else if (view === "orchestrations") {
    renderOrchView();
    requestAnimationFrame(() => renderOrchList());
  } else if (view === "nodes") {
    requestAnimationFrame(() => { if (stateCache) renderNodes(); });
  } else if (view === "services") {
    refreshDbStatus();
    requestAnimationFrame(() => {
      renderSchedules();
      loadHistoryPage();
    });
  } else if (view === "config") {
    renderTemplates();
    if (llmCache) {
      requestAnimationFrame(() => {
        if (document.querySelector(".llm-card")) captureLlmDrafts();
        renderLlmConfig(llmCache);
      });
    }
  }
}

document.querySelectorAll(".nav-item").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.view)));
document.querySelectorAll("#view-config [data-subtab]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const target = btn.dataset.subtab;
    document.querySelectorAll("#view-config [data-subtab]").forEach((x) => x.classList.toggle("active", x.dataset.subtab === target));
    document.querySelectorAll("#view-config .subtab-panel").forEach((p) => p.classList.toggle("active", p.id === `subtab-${target}`));
    if (target === "cfg-llm" && llmCache) {
      requestAnimationFrame(() => {
        if (document.querySelector(".llm-card")) captureLlmDrafts();
        renderLlmConfig(llmCache);
      });
    } else if (target === "cfg-custom") {
      requestAnimationFrame(() => renderCustomAgents());
    } else if (target === "cfg-templates") {
      requestAnimationFrame(() => renderTemplates(true));
    }
  });
});

df.el("refreshBtn")?.addEventListener("click", () => refreshAll(true));

async function refreshAll(notify = false) {
  try {
    const [st, llm, sessions, prompts, customRes, orchRes] = await Promise.all([
      df.api("/api/state"),
      df.api("/api/agent/config"),
      df.api("/api/agent/sessions"),
      df.api("/api/agent/prompts"),
      df.api("/api/agent/custom").catch(() => ({ agents: [], presets: [], tool_profiles: {}, hook_stages: {} })),
      df.api("/api/agent/orchestrations").catch(() => ({ orchestrations: [], available_roles: [], categories: {}, conditions: {}, failure_policies: {} })),
    ]);
    stateCache = st;
    promptsCache = prompts.prompts || {};
    dbCache = st.database || null;
    customAgentsCache = customRes.agents || [];
    customPresetsCache = customRes.presets || [];
    customToolProfiles = customRes.tool_profiles || {};
    customHookStages = customRes.hook_stages || {};
    orchsCache = orchRes.orchestrations || [];
    orchAvailableRoles = orchRes.available_roles || [];
    orchCategories = orchRes.categories || {};
    orchConditions = orchRes.conditions || {};
    orchFailurePolicies = orchRes.failure_policies || {};
    orchPromptFieldTypes = orchRes.prompt_field_types || {};
    sessionsCache = sessions.sessions || [];
    const ncOrch = df.el("navCountOrchs");
    if (ncOrch) ncOrch.textContent = orchsCache.length || "";
    for (const ca of customAgentsCache) {
      ROLE_NAMES[ca.role_id] = `${ca.name} (${ca.role_id})`;
      ROLE_SHORT[ca.role_id] = ca.short_label || (ca.name || ca.role_id).slice(0, 2);
    }
    df.el("serverTime").textContent = (st.server_time || "").slice(11, 19);

    const allSources = (st.domains || []).flatMap((d) => d.sources || []);
    df.el("navCountSources").textContent = allSources.length || "";
    df.el("navCountBatches").textContent = (st.total_batches ?? st.database?.tables?.pdl_batches ?? 0) || "";
    df.el("navCountNodes").textContent = (st.nodes || []).length || "";

    const topSb = df.el("topSingboxBadge");
    const sb = st.singbox || {};
    topSb.className = "pill " + (sb.running ? "pill-ok" : sb.binary ? "pill-accent" : "pill-warn");
    topSb.textContent = sb.running ? `sing-box (${(sb.active_ports || []).length}口)` : sb.binary ? "sing-box 就绪" : "无 sing-box";

    updateRailPgBadge(dbCache);
    populateSourceFilters(allSources);
    renderPipelineMetrics(st);
    renderPipelines(st);
    renderSessions(sessions.sessions || []);
    renderNodes();
    renderLlmConfig(llm);
    renderCustomAgents();
    renderPromptEditor();
    renderServicesView();

    if (currentView === "inspector") loadBatchesPage();
    if (currentView === "workbench") renderWorkbenchOrchSelector();
    if (currentView === "orchestrations") renderOrchView();
    if (currentView === "services") loadHistoryPage();
    if (currentView === "config") renderTemplates();
    if (notify) df.toast("状态已刷新");
  } catch (err) {
    df.toast("刷新失败：" + err.message, true);
  }
}

function updateRailPgBadge(db) {
  const dot = df.el("railPgDot");
  const txt = df.el("railPgText");
  if (!dot || !txt) return;
  if (!db) {
    dot.className = "pg-dot warn";
    txt.textContent = "PG 未知";
    return;
  }
  if (db.read_only || db.backend === "json_read_only") {
    dot.className = "pg-dot warn";
    txt.textContent = "JSON 缓存（只读）";
  } else if (db.connected) {
    dot.className = "pg-dot ok";
    txt.textContent = `PG 已连接 (${db.latency_ms ?? 0}ms)`;
  } else if (!db.enabled) {
    dot.className = "pg-dot";
    txt.textContent = "PG 已禁用 (JSON)";
  } else {
    dot.className = "pg-dot warn";
    txt.textContent = "PG 离线";
  }
}

function populateSourceFilters(allSources) {
  for (const id of ["insFilterSource", "histSourceFilter"]) {
    const sel = df.el(id);
    if (!sel) continue;
    const prev = sel.value;
    sel.innerHTML =
      '<option value="">全部数据源</option>' +
      allSources.map((s) => `<option value="${df.esc(s.source_id)}">${df.esc(s.name || s.source_id)}</option>`).join("");
    if (prev && allSources.some((s) => s.source_id === prev)) sel.value = prev;
  }
}

/* ---------------- VIEW 1: PIPELINES ---------------- */
const PIPE_VIEW_KEY = "pdl-pipeline-view-v2";
const pipeState = {
  mode: "serial",
  attentionOnly: false,
  selectedByDomain: {},
  pages: {},
  hiddenDomains: new Set(),
  foldedDomains: new Set(),
  domainOrder: [],
  runningSources: new Set(),
  batchProgress: {},
};

(function restorePipeView() {
  try {
    const saved = JSON.parse(localStorage.getItem(PIPE_VIEW_KEY) || "null");
    if (Array.isArray(saved?.order)) pipeState.domainOrder = saved.order.filter((x) => typeof x === "string");
    for (const id of saved?.hidden || []) if (typeof id === "string") pipeState.hiddenDomains.add(id);
    for (const id of saved?.folded || []) if (typeof id === "string") pipeState.foldedDomains.add(id);
  } catch {}
})();
function savePipeView() {
  try {
    localStorage.setItem(
      PIPE_VIEW_KEY,
      JSON.stringify({
        order: pipeState.domainOrder,
        hidden: [...pipeState.hiddenDomains],
        folded: [...pipeState.foldedDomains],
      })
    );
  } catch {}
}

function sourceMetrics(s) {
  const b = s.latest_batch || s.active_batch || null;
  const qs = b?.quality_summary || {};
  return {
    batch: b,
    qs,
    exitCode: b ? b.exit_code : null,
    recCount: qs.unique_records ?? qs.clean_records ?? null,
    durMs: b?.duration_ms ?? null,
    evalAt: b?.finished_at || b?.started_at || null,
    running: pipeState.runningSources.has(s.source_id),
  };
}
function needsAttention(s) {
  const c = sourceMetrics(s).exitCode;
  return c === 2 || c === 3;
}
function orderedDomains(st) {
  const domains = st?.domains || [];
  const map = new Map(domains.map((d) => [d.domain, d]));
  const out = [];
  for (const id of pipeState.domainOrder) {
    if (map.has(id)) { out.push(map.get(id)); map.delete(id); }
  }
  return out.concat([...map.values()]);
}
function getPipeSelectedSet(domain) {
  return (pipeState.selectedByDomain[domain] ??= new Set());
}

function setPipeMode(mode) {
  pipeState.mode = mode === "concurrent" ? "concurrent" : "serial";
  df.el("pipeMode").value = pipeState.mode;
  df.el("modeSerialBtn")?.classList.toggle("active", pipeState.mode === "serial");
  df.el("modeConcBtn")?.classList.toggle("active", pipeState.mode === "concurrent");
  const inp = df.el("maxWorkersInput");
  if (inp) inp.disabled = pipeState.mode !== "concurrent";
}

function renderPipelineMetrics(st) {
  const allSources = (st.domains || []).flatMap((d) => d.sources || []);
  const released = allSources.filter((s) => !!s.active_batch_id).length;
  const totalRecords = allSources.reduce((sum, s) => sum + (sourceMetrics(s).recCount || 0), 0);
  const runningCnt = pipeState.runningSources.size + (st.in_flight || []).length;
  const okCnt = allSources.filter((s) => sourceMetrics(s).exitCode === 0).length;
  const attnCnt = allSources.filter(needsAttention).length;

  const pill = df.el("globalStatusPill");
  pill.className = runningCnt > 0 ? "df-status blue" : "df-status green";
  pill.textContent = runningCnt > 0 ? `运行中 (${runningCnt})` : "空闲";
  df.el("stopAllBtn").disabled = runningCnt === 0;

  df.el("pipelineMetrics").innerHTML = df.metrics([
    ["数据源", allSources.length, "db", "", `${released} 已放行`],
    ["记录总数", df.num(totalRecords), "layers"],
    ["运行中", runningCnt, "pulse", runningCnt > 0 ? "blue" : ""],
    ["体检正常", okCnt, "ok", "green"],
    ["需关注", attnCnt, "warn", "amber", "", `id="attentionMetric" aria-pressed="${pipeState.attentionOnly}" data-click="togglePipeAttention"`],
  ]);
}

function togglePipeAttention() {
  pipeState.attentionOnly = !pipeState.attentionOnly;
  pipeState.pages = {};
  if (stateCache) {
    renderPipelineMetrics(stateCache);
    renderPipelines(stateCache);
  }
}

function renderPipeChooser(list) {
  const chooser = df.el("pipeChooser");
  chooser.hidden = pipeState.attentionOnly || !list.length;
  if (chooser.hidden) return;
  const visible = list.filter((d) => !pipeState.hiddenDomains.has(d.domain));
  const showAll = df.el("pipeShowAll");
  showAll.checked = visible.length === list.length;
  showAll.indeterminate = visible.length > 0 && !showAll.checked;

  const toggleBtn = df.el("pipeToggleAll");
  const allExpanded = visible.length > 0 && visible.every((d) => !pipeState.foldedDomains.has(d.domain));
  toggleBtn.disabled = !visible.length;
  toggleBtn.setAttribute("aria-expanded", String(allExpanded));
  toggleBtn.querySelector("span").textContent = allExpanded ? "全部折叠" : "全部展开";

  df.el("pipeChoices").innerHTML = list
    .map(
      (d) => `<div class="pipe-choice">
        <label>
          <input type="checkbox" ${pipeState.hiddenDomains.has(d.domain) ? "" : "checked"} data-change="toggleDomainVisibleFromInput" ${df.args(d.domain)} />
          <span class="truncate">${df.esc(d.name)}</span>
          <span class="df-count">${(d.sources || []).length}</span>
        </label>
        <button type="button" class="pipe-grip" data-domain="${df.esc(d.domain)}" ${list.length < 2 ? "disabled" : ""} title="拖动排序">
          <svg width="10" height="14" viewBox="0 0 14 18"><path d="M4 4h.01M10 4h.01M4 9h.01M10 9h.01M4 14h.01M10 14h.01" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"/></svg>
        </button>
      </div>`
    )
    .join("");
}

function toggleDomainVisible(domain, checked) {
  if (checked) pipeState.hiddenDomains.delete(domain);
  else pipeState.hiddenDomains.add(domain);
  savePipeView();
  if (stateCache) renderPipelines(stateCache);
}
df.el("pipeShowAll")?.addEventListener("change", (e) => {
  for (const d of stateCache?.domains || []) {
    if (e.target.checked) pipeState.hiddenDomains.delete(d.domain);
    else pipeState.hiddenDomains.add(d.domain);
  }
  savePipeView();
  if (stateCache) renderPipelines(stateCache);
});
df.el("pipeToggleAll")?.addEventListener("click", (e) => {
  const shouldFold = e.currentTarget.getAttribute("aria-expanded") === "true";
  for (const d of stateCache?.domains || []) {
    if (pipeState.hiddenDomains.has(d.domain)) continue;
    if (shouldFold) pipeState.foldedDomains.add(d.domain);
    else pipeState.foldedDomains.delete(d.domain);
  }
  savePipeView();
  if (stateCache) renderPipelines(stateCache);
});

function togglePipeGroup(domain) {
  if (pipeState.foldedDomains.has(domain)) pipeState.foldedDomains.delete(domain);
  else pipeState.foldedDomains.add(domain);
  savePipeView();
  if (stateCache) renderPipelines(stateCache);
}
function togglePipeSource(domain, sid, checked) {
  const set = getPipeSelectedSet(domain);
  if (checked) set.add(sid); else set.delete(sid);
  if (stateCache) renderPipelines(stateCache);
}
function togglePipeSelectAll(domain, checked) {
  const dom = (stateCache?.domains || []).find((d) => d.domain === domain);
  if (!dom) return;
  const set = getPipeSelectedSet(domain);
  const pool = pipeState.attentionOnly ? dom.sources.filter(needsAttention) : dom.sources;
  for (const s of pool) { if (checked) set.add(s.source_id); else set.delete(s.source_id); }
  renderPipelines(stateCache);
}
function setPipePage(domain, page) {
  pipeState.pages[domain] = page;
  if (stateCache) renderPipelines(stateCache);
}

function renderStepIcons(exitCode, running) {
  const c0 = running ? "blue" : exitCode === 3 ? "red" : exitCode != null ? "green" : "";
  const c1 = running ? "" : exitCode === 0 ? "green" : exitCode === 2 ? "amber" : exitCode === 3 ? "red" : "";
  const c2 = running ? "" : exitCode === 0 ? "green" : exitCode === 2 ? "amber" : exitCode === 3 ? "red" : "";
  return `<span class="${c0}">${df.icon("collect", true)}</span><i></i><span class="${c1}">${df.icon("clean", true)}</span><i></i><span class="${c2}">${df.icon(exitCode === 2 || exitCode === 3 ? "warn" : "ok", true)}</span>`;
}

function renderPipelines(st) {
  const pane = df.el("domainList");
  const list = orderedDomains(st);
  renderPipeChooser(list);

  const overview = !pipeState.attentionOnly;
  const visibleDomains = list.filter((d) =>
    overview ? !pipeState.hiddenDomains.has(d.domain) : (d.sources || []).some(needsAttention)
  );
  if (!visibleDomains.length) {
    pane.innerHTML = `<div class="df-card pane">${df.empty(
      pipeState.attentionOnly ? "没有需要关注的数据源" : "暂无数据源",
      pipeState.attentionOnly ? "当前未发现带告警或执行失败的渠道。" : "前往 Agent 协作台接入新数据源即可在流水线查看。",
      pipeState.attentionOnly ? "ok" : "db",
      pipeState.attentionOnly
        ? '<button type="button" class="btn sm" data-click="togglePipeAttention">清除筛选</button>'
        : `<button type="button" class="btn sm primary" data-click="switchView" ${df.args('workbench')}>前往 Agent 协作台</button>`
    )}</div>`;
    return;
  }

  const schList = st.schedules || [];
  const attnBar = pipeState.attentionOnly
    ? `<div class="df-notice attention-bar"><span>仅显示带告警与执行失败的数据源</span><button type="button" class="btn xs" data-click="togglePipeAttention">清除筛选</button></div>`
    : "";

  const expandedPipeCount = visibleDomains.filter((d) => !(overview && pipeState.foldedDomains.has(d.domain))).length || 1;
  const pipePageSize = getPipePageSize(expandedPipeCount);

  pane.innerHTML =
    attnBar +
    visibleDomains
      .map((d) => {
        const domId = d.domain;
        const allDomSources = d.sources || [];
        const visibleSrcs = (pipeState.attentionOnly ? allDomSources.filter(needsAttention) : allDomSources).slice();
        visibleSrcs.sort((a, b) => Number(needsAttention(b)) - Number(needsAttention(a)) || (sourceMetrics(b).recCount || 0) - (sourceMetrics(a).recCount || 0));

        const selected = getPipeSelectedSet(domId);
        const checkedInView = visibleSrcs.filter((s) => selected.has(s.source_id)).length;
        const totalPages = Math.max(1, Math.ceil(visibleSrcs.length / pipePageSize));
        const page = Math.max(1, Math.min(pipeState.pages[domId] || 1, totalPages));
        const pageItems = visibleSrcs.slice((page - 1) * pipePageSize, page * pipePageSize);
        const releasedRecords = allDomSources.reduce((acc, s) => acc + (s.active_batch?.quality_summary?.unique_records || 0), 0);
        const domSchedules = schList.filter((sc) => allDomSources.some((s) => s.source_id === sc.source_id)).length;
        const prog = pipeState.batchProgress[domId];
        const busy = Boolean(prog);
        const folded = overview && pipeState.foldedDomains.has(domId);

        const rowsHtml = pageItems.length
          ? pageItems
              .map((s) => {
                const m = sourceMetrics(s);
                const attn = needsAttention(s);
                const mono = (s.name || s.source_id || "?").slice(0, 1).toUpperCase();
                const openAttr = `data-click="openPipeDrawer" ${df.args(domId, s.source_id)}`;
                return `<tr class="${attn ? "alert-row" : ""}">
                  <td style="width:36px;text-align:center;"><input type="checkbox" ${busy ? "disabled" : ""} ${selected.has(s.source_id) ? "checked" : ""} data-change="togglePipeSourceFromInput" ${df.args(domId, s.source_id)} /></td>
                  <td>
                    <button type="button" class="pipe-name" ${openAttr}>
                      <b class="${domId === "news" ? "news" : ""}">${df.esc(mono)}</b>
                      <span>
                        <span>${df.esc(s.name || s.source_id)} <span class="df-tag">${df.esc(s.active_version || "v1")}</span></span>
                        <code class="df-id">${df.esc(s.source_id)}</code>
                      </span>
                    </button>
                  </td>
                  <td class="num">${m.recCount == null ? "—" : df.num(m.recCount)}</td>
                  <td>${m.running ? df.status("运行中", "blue") : exitStatusHtml(m.exitCode)}</td>
                  <td><button type="button" class="pipe-steps" ${openAttr}>${renderStepIcons(m.exitCode, m.running)}</button></td>
                  <td class="num">${df.duration(m.durMs)}</td>
                  <td class="muted-xs">${df.esc(df.time(m.evalAt, true))}</td>
                  <td class="act">
                    <div class="pipe-tools">
                      <button type="button" class="blue" ${busy || m.running ? "disabled" : ""} data-click="runSourceNow" ${df.args(s.source_id)} title="单跑采集">${df.icon("play", true)}</button>
                      ${m.batch ? `<button type="button" data-click="openBatchInInspector" ${df.args(m.batch.run_id)}>体检</button>` : ""}
                      <button type="button" ${openAttr} title="详情与版本切换">${df.icon("more", true)}</button>
                    </div>
                  </td>
                </tr>`;
              })
              .join("")
          : `<tr><td colspan="8">${df.empty("本大类暂无数据源", "可通过 Agent 协作台接入新数据源。", "db")}</td></tr>`;

        const progBar = prog
          ? `<div class="df-notice"><span>执行中 · ${prog.completed}/${prog.total}</span><div class="row-gap"><progress max="${prog.total || 1}" value="${prog.completed}"></progress><button type="button" class="btn xs danger" data-click="cancelDomainRun" ${df.args(domId)}>停止</button></div></div>`
          : "";

        return `<section class="pipe-group${folded ? " folded" : ""}">
          <div class="pipe-head">
            <div class="row-gap">
              <button type="button" class="pipe-fold" aria-expanded="${!folded}" data-click="togglePipeGroup" ${df.args(domId)}>
                ${df.icon("down", true)}${df.esc(d.name)} <span class="df-count">${visibleSrcs.length}</span>
              </button>
              <span class="muted-xs">${df.num(releasedRecords)} 条已放行 · ${domSchedules} 个定时</span>
              <button type="button" class="df-link-btn" data-click="openAggDrawer" ${df.args(domId)}>聚合看板 ${df.icon("up", true)}</button>
            </div>
            <div class="row-gap">
              <button type="button" class="btn sm" data-click="openNewScheduleDrawer" ${df.args(domId)}>${df.icon("cal", true)}定时</button>
              <button type="button" class="btn sm primary" ${busy || !visibleSrcs.length ? "disabled" : ""} data-click="runDomainPipelines" ${df.args(domId)}>
                ${df.icon("play", true)}执行${checkedInView ? "已选" : "全部"} (${checkedInView || visibleSrcs.length})
              </button>
            </div>
          </div>
          ${progBar}
          <div class="df-table-wrap">
            <table class="df-table">
              <thead>
                <tr>
                  <th style="width:36px;text-align:center;"><input type="checkbox" ${busy || !visibleSrcs.length ? "disabled" : ""} ${checkedInView && checkedInView === visibleSrcs.length ? "checked" : ""} data-change="togglePipeSelectAllFromInput" ${df.args(domId)} /></th>
                  <th>数据源</th>
                  <th class="num">记录数</th>
                  <th>体检</th>
                  <th>流水线阶段</th>
                  <th class="num">耗时</th>
                  <th>最近时间</th>
                  <th class="act">操作</th>
                </tr>
              </thead>
              <tbody>${rowsHtml}</tbody>
            </table>
          </div>
          ${df.pager(visibleSrcs.length, page, pipePageSize, "setPipePage", "个数据源", false, domId)}
        </section>`;
      })
      .join("");
}

function openPipeDrawer(domain, sid) {
  const dom = (stateCache?.domains || []).find((d) => d.domain === domain);
  const s = dom?.sources?.find((x) => x.source_id === sid);
  if (!s) return;
  const m = sourceMetrics(s);
  const verOpts = Object.keys(s.versions || {})
    .map((v) => `<option value="${df.esc(v)}" ${v === s.active_version ? "selected" : ""}>${df.esc(v)}</option>`)
    .join("");
  const reasonsHtml = (m.qs.reasons || []).map((r) => `<div class="df-alert warn">${df.esc(r)}</div>`).join("");

  df.drawer(
    "pipeDrawer",
    s.name || sid,
    `
    <div class="row-gap">
      <code class="df-id">${df.esc(sid)}</code>
      ${m.running ? df.status("运行中", "blue") : exitStatusHtml(m.exitCode)}
      ${gateDecisionTag(m.batch?.gate_decision)}
    </div>
    ${reasonsHtml}
    <div class="drawer-kv"><small>数据大类</small><span>${df.esc(dom.name)} (${df.esc(domain)})</span></div>
    <div class="drawer-kv"><small>入口 URL</small><span class="truncate" style="max-width:260px;">${df.esc(s.url || "—")}</span></div>
    <div class="drawer-kv"><small>流程版本</small>
      <span class="row-gap">
        <select id="drawerVerSelect" style="min-height:28px;">${verOpts}</select>
        <button type="button" class="btn xs" data-click="switchSourceVersion" ${df.args(sid)}>切换</button>
      </span>
    </div>
    <div class="drawer-kv"><small>已放行批次</small><span class="df-id">${df.esc(s.active_batch_id || "无")}</span></div>
    <div class="drawer-kv"><small>最近记录数</small><span>${m.recCount == null ? "—" : df.num(m.recCount)}</span></div>
    <div class="drawer-kv"><small>采集耗时</small><span>${df.duration(m.durMs)}</span></div>
    <div class="drawer-kv"><small>最近体检时间</small><span>${df.esc(df.time(m.evalAt, false))}</span></div>
    <div id="drawerPagBox" class="stack-xs" style="margin-top:4px;">
      <div class="muted-xs" style="font-weight:600;">分页决策预估与策略</div>
      <div class="muted-xs">正在加载分页决策预估...</div>
    </div>
    <div class="row-gap" style="margin-top:8px;">
      <button type="button" class="btn sm primary" data-click="runDrawerSource" ${df.args(sid)}>${df.icon("play", true)}单跑采集</button>
      ${m.batch ? `<button type="button" class="btn sm" data-click="inspectDrawerBatch" ${df.args(m.batch.run_id)}>体检与溯源</button>` : ""}
      <button type="button" class="btn sm" data-click="downloadSource" ${df.args(sid, s.active_version || "v1")}>导出包 (.zip)</button>
      ${needsAttention(s) && m.batch ? `<button type="button" class="btn sm warn" data-click="reviseDrawerSource" ${df.args(sid, m.batch.run_id)}>人工修正</button>` : ""}
    </div>`
  );
  loadDrawerPaginationPreview(sid);
}

async function loadDrawerPaginationPreview(sid) {
  const box = df.el("drawerPagBox");
  if (!box) return;
  try {
    const data = await df.api(`/api/sources/${encodeURIComponent(sid)}/pagination-preview`);
    const ps = data.pagination_scheduling || {};
    const avail = data.available_nodes || [];
    const bound = new Set(Array.isArray(ps.page_nodes) ? ps.page_nodes : []);
    const nodeChecks = avail
      .map(
        (nid) => `<label class="inline-check muted-xs"><input type="checkbox" class="dr-pag-node" value="${df.esc(nid)}" ${bound.has(nid) ? "checked" : ""} /><code>${df.esc(nid)}</code></label>`
      )
      .join("");
    box.innerHTML = `
      <div class="muted-xs" style="font-weight:600;">分页决策预估（只读，零请求）</div>
      ${df.renderPaginationCard(data.preview)}
      <div class="df-card" style="padding:10px 12px;margin-top:6px;">
        <div class="muted-xs" style="font-weight:600;margin-bottom:7px;">分页调度设置（下次运行生效）</div>
        <div class="form-grid-2">
          <label class="df-field">最低并发页数<input id="drPagMin" type="number" min="1" placeholder="默认(3/16)" value="${df.esc(ps.min_parallel_pages ?? "")}" /></label>
          <label class="df-field">请求间隔(秒)<input id="drPagDelay" type="number" min="0" max="60" step="0.1" placeholder="0" value="${df.esc(ps.request_delay_sec ?? "")}" /></label>
          <div class="wide df-field">绑定分页出口节点（最多 8 个，留空自动使用启用池）
            <div class="page-nodes-box">${nodeChecks || '<span class="muted-xs">暂无可用 HTTP 节点</span>'}</div>
          </div>
        </div>
        <div class="row-gap" style="margin-top:8px;">
          <button type="button" class="btn xs primary" data-click="saveSourcePaginationConfig" ${df.args(sid)}>保存分页配置</button>
        </div>
      </div>`;
  } catch (err) {
    box.innerHTML = `<div class="muted-xs" style="font-weight:600;">分页决策预估</div><div class="df-alert warn">${df.esc(err.message)}</div>`;
  }
}

async function saveSourcePaginationConfig(sid) {
  const rawMin = df.el("drPagMin")?.value.trim() || "";
  const rawDelay = df.el("drPagDelay")?.value.trim() || "";
  const nodes = [...document.querySelectorAll(".dr-pag-node:checked")].map((el) => el.value);
  try {
    await df.api(`/api/sources/${encodeURIComponent(sid)}/pagination-config`, {
      method: "POST",
      body: JSON.stringify({
        min_parallel_pages: rawMin === "" ? null : parseInt(rawMin, 10),
        request_delay_sec: rawDelay === "" ? null : parseFloat(rawDelay),
        page_nodes: nodes,
      }),
    });
    df.toast("分页调度配置已保存（已持久化至 PostgreSQL）");
    await loadDrawerPaginationPreview(sid);
  } catch (err) {
    df.toast("保存分页配置失败：" + err.message, true);
  }
}

async function openAggDrawer(domain) {
  aggState = { domain, page: 1, sourceId: "", q: "" };
  await loadAggDrawerPage(1);
}

async function loadAggDrawerPage(page = 1) {
  aggState.page = page;
  try {
    const aggPageSize = getAggPageSize();
    const qs = new URLSearchParams({
      page: String(page),
      page_size: String(aggPageSize),
    });
    if (aggState.sourceId) qs.set("source_id", aggState.sourceId);
    if (aggState.q) qs.set("q", aggState.q);
    const data = await df.api(`/api/aggregate/${encodeURIComponent(aggState.domain)}?${qs.toString()}`);
    const dims = data.dimensions || {};
    const makeBars = (title, pairs) => {
      const maxv = Math.max(1, ...(pairs || []).map((p) => p[1]));
      const rows = (pairs || [])
        .slice(0, 4)
        .map(
          ([k, v]) => `<div class="bar-row"><span class="truncate" style="width:54px;">${df.esc(k)}</span><div class="bar-fill" style="width:${Math.round((v / maxv) * 60)}px;"></div><span class="muted-xs">${df.esc(v)}</span></div>`
        )
        .join("");
      return `<div class="agg-stat"><div class="agg-stat-title">${df.esc(title)}</div>${rows || '<div class="muted-xs">暂无</div>'}</div>`;
    };
    const items = data.items || [];
    const rowsHtml = items.length
      ? items
          .map(
            (r) => `<tr>
              <td><code class="df-id">${df.esc(r.record_id || r.job_id || r.news_id || "")}</code></td>
              <td class="truncate" style="max-width:200px;">${df.esc(r.title || r.name || "—")}</td>
              <td>${df.esc(r.source_id || "—")}</td>
              <td>${df.esc((r.cities || r.locations || []).slice(0, 2).join("、") || "—")}</td>
            </tr>`
          )
          .join("")
      : `<tr><td colspan="4">${df.empty("暂无已放行聚合记录", "正常放行与带告警放行的正式批次均纳入聚合。", "layers")}</td></tr>`;

    df.drawer(
      "aggDrawer",
      `聚合看板 · ${aggState.domain}（共 ${df.num(data.total_records)} 条）`,
      `
      <div class="row-gap">
        <button type="button" class="btn xs ${aggState.domain === "recruitment" ? "primary" : ""}" data-click="openAggDrawer" ${df.args('recruitment')}>招聘职位</button>
        <button type="button" class="btn xs ${aggState.domain === "news" ? "primary" : ""}" data-click="openAggDrawer" ${df.args('news')}>新闻快讯</button>
        <input type="search" id="aggSearchInput" value="${df.esc(aggState.q)}" placeholder="过滤关键词/标题" style="margin-left:auto;width:170px;" data-keydown="searchAggregate" />
      </div>
      <div class="agg-bars-grid">
        ${makeBars("按数据源", dims.by_source)}
        ${makeBars("按城市", dims.by_city)}
        ${makeBars("按关键词", dims.by_keyword)}
      </div>
      <div class="df-card pane">
        <div class="df-table-wrap">
          <table class="df-table">
            <thead><tr><th>记录 ID</th><th>标题</th><th>数据源</th><th>城市</th></tr></thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
        ${df.pager(data.total ?? data.total_records, data.page || 1, data.page_size || aggPageSize, "loadAggDrawerPage", "条记录")}
      </div>`,
      "var(--df-size-report)"
    );
  } catch (err) {
    df.toast("聚合查询失败：" + err.message, true);
  }
}

async function runDomainPipelines(domain) {
  const dom = (stateCache?.domains || []).find((d) => d.domain === domain);
  if (!dom) return;
  const visible = pipeState.attentionOnly ? dom.sources.filter(needsAttention) : dom.sources;
  const selected = getPipeSelectedSet(domain);
  const checked = visible.filter((s) => selected.has(s.source_id)).map((s) => s.source_id);
  const targets = checked.length ? checked : visible.map((s) => s.source_id);
  if (!targets.length) return;

  const prog = { total: targets.length, completed: 0, cancelled: false };
  pipeState.batchProgress[domain] = prog;
  renderPipelineMetrics(stateCache);
  renderPipelines(stateCache);

  const workers =
    pipeState.mode === "concurrent"
      ? Math.max(1, Math.min(8, parseInt(df.el("maxWorkersInput")?.value || "3", 10) || 3))
      : 1;
  let cursor = 0;
  async function worker() {
    while (cursor < targets.length && !prog.cancelled) {
      const sid = targets[cursor++];
      pipeState.runningSources.add(sid);
      renderPipelineMetrics(stateCache);
      renderPipelines(stateCache);
      try {
        await df.api(`/api/sources/${encodeURIComponent(sid)}/run`, { method: "POST", body: "{}" });
      } catch (err) {
        df.toast(`${sid} 执行失败：${err.message}`, true);
      } finally {
        pipeState.runningSources.delete(sid);
        prog.completed += 1;
        await refreshAll();
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(workers, targets.length) }, () => worker()));
  delete pipeState.batchProgress[domain];
  df.toast(`${dom.name} 批量执行完成（${prog.completed}/${prog.total}）`);
  await refreshAll();
}

function cancelDomainRun(domain) {
  if (pipeState.batchProgress[domain]) pipeState.batchProgress[domain].cancelled = true;
}
function cancelAllPipelineRuns() {
  for (const dom of Object.keys(pipeState.batchProgress)) pipeState.batchProgress[dom].cancelled = true;
}

async function runSourceNow(sourceId) {
  pipeState.runningSources.add(sourceId);
  if (stateCache) { renderPipelineMetrics(stateCache); renderPipelines(stateCache); }
  try {
    const res = await df.api(`/api/sources/${encodeURIComponent(sourceId)}/run`, {
      method: "POST",
      body: JSON.stringify({ record_pagination_session: true }),
    });
    df.toast(
      res.exit_code === 2
        ? `${sourceId} 采集完成（带告警放行，退出码 2）`
        : `${sourceId} 运行完成（退出码 ${res.exit_code}）`,
      res.exit_code === 3
    );
    await refreshAll();
    selectedBatchId = res.run_id;
    switchView("inspector");
    await loadBatchDetail(res.run_id);
  } catch (err) {
    df.toast("单跑失败：" + err.message, true);
  } finally {
    pipeState.runningSources.delete(sourceId);
    if (stateCache) { renderPipelineMetrics(stateCache); renderPipelines(stateCache); }
  }
}

async function switchSourceVersion(sourceId) {
  const ver = df.el("drawerVerSelect")?.value;
  if (!ver) return;
  try {
    await df.api(`/api/sources/${encodeURIComponent(sourceId)}/switch`, {
      method: "POST",
      body: JSON.stringify({ version: ver, note: "控制台切换版本" }),
    });
    df.el("pipeDrawer")?.close();
    df.toast(`已切换 ${sourceId} 至 ${ver}`);
    await refreshAll();
  } catch (err) {
    df.toast("切换失败：" + err.message, true);
  }
}

/* ---------------- VIEW 2: INSPECTOR & PROVENANCE (Server-Paginated) ---------------- */
function switchInsTab(tab) {
  document.querySelectorAll("[data-instab]").forEach((b) => b.classList.toggle("active", b.dataset.instab === tab));
  for (const k of ["records", "fields", "pagination", "diag"]) {
    df.el(`ins-tab-${k}`)?.classList.toggle("active", k === tab);
  }
}
function switchProvTab(tab) {
  document.querySelectorAll("[data-provtab]").forEach((b) => b.classList.toggle("active", b.dataset.provtab === tab));
  for (const k of ["record", "attempts", "raw"]) {
    df.el(`prov-tab-${k}`)?.classList.toggle("active", k === tab);
  }
}

let _insRecTimer = null;
function debounceInsRecords() {
  clearTimeout(_insRecTimer);
  _insRecTimer = setTimeout(() => { insRecPage = 1; loadBatchRecordsPage(); }, 220);
}

async function openBatchInInspector(runId) {
  selectedBatchId = runId;
  switchView("inspector");
  await loadBatchDetail(runId);
}

async function loadBatchesPage(page = insBatchPage) {
  insBatchPage = page;
  const batchPageSize = calcListPageSize("batchList", ".batch-item", 74, 5, "insBatch");
  const qs = new URLSearchParams({ page: String(page), page_size: String(batchPageSize) });
  const src = df.el("insFilterSource")?.value || "";
  const ec = df.el("insFilterExit")?.value || "";
  if (src) qs.set("source_id", src);
  if (ec !== "") qs.set("exit_code", ec);

  try {
    const data = await df.api(`/api/batches?${qs.toString()}`);
    const st = data.stats || {};
    df.el("navCountBatches").textContent = st.total_batches || "";
    df.el("batchBackendPill").textContent = data.backend === "postgresql" ? "PG SQL" : "JSON";
    df.el("batchBackendPill").className = "pill " + (data.backend === "postgresql" ? "pill-ok" : "pill");

    df.el("inspectorMetrics").innerHTML = df.metrics([
      ["总批次数", df.num(st.total_batches), "layers"],
      ["通过 (0)", df.num(st.ok_batches), "ok", "green"],
      ["带告警放行 (2)", df.num(st.warn_batches), "warn", "amber"],
      ["执行失败 (3)", df.num(st.fail_batches), "warn", "red"],
      ["累计记录", df.num(st.total_records), "db", "blue"],
    ]);

    const items = data.items || [];
    df.el("batchList").innerHTML = items.length
      ? items
          .map(
            (b) => `<div class="batch-item ${selectedBatchId === b.run_id ? "selected" : ""}" data-click="loadBatchDetail" ${df.args(b.run_id)}>
              <div class="batch-item-top">
                <strong class="truncate">${df.esc(b.source_id)} <span class="muted-xs">${df.esc(b.flow_version)}</span></strong>
                ${exitStatusHtml(b.exit_code)}
              </div>
              <div class="batch-item-id">${df.esc(b.run_id)}</div>
              <div class="muted-xs">${df.esc(df.time(b.started_at, true))} · ${df.num((b.quality_summary || {}).unique_records ?? 0)} 条</div>
            </div>`
          )
          .join("")
      : df.empty("暂无批次", "可前往流水线运行数据源产生批次。", "layers");

    df.el("batchPager").innerHTML = df.pager(data.total, data.page, data.page_size, "loadBatchesPage", "批", true);
  } catch (err) {
    df.toast("加载批次失败：" + err.message, true);
  }
}

async function loadBatchDetail(runId) {
  selectedBatchId = runId;
  insRecPage = 1;
  document.querySelectorAll(".batch-item").forEach((el) => el.classList.toggle("selected", el.textContent.includes(runId)));
  try {
    const detail = await df.api(`/api/batches/${encodeURIComponent(runId)}`);
    currentBatchDetail = detail;
    const q = detail.quality || {};
    const runMeta = detail.run || {};

    df.el("insSelectedRunPill").classList.remove("hidden");
    df.el("insSelectedRunPill").textContent = runId;

    const revBtn = df.el("initiateRevisionBtn");
    revBtn.disabled = false;
    revBtn.dataset.click = "initiateRevision";
    revBtn.dataset.args = JSON.stringify([runMeta.source_id, runMeta.run_id]);

    const repBtn = df.el("replayBatchBtn");
    repBtn.disabled = false;
    repBtn.dataset.click = "replayBatch";
    repBtn.dataset.args = revBtn.dataset.args;

    df.el("insBatchSummary").innerHTML = `
      ${exitStatusHtml(q.exit_code)}
      <span class="pill">任务 ${df.esc(q.logical_tasks ?? 0)}</span>
      <span class="pill">尝试 ${df.esc(q.attempts ?? 0)}</span>
      <span class="pill">恢复 ${df.esc(q.recovered_timeouts ?? 0)}</span>
      <span class="pill">唯一 ${df.esc(q.unique_records ?? 0)}</span>
      <span class="pill">耗时 ${df.duration(runMeta.duration_ms)}</span>
      <span class="pill">模型 ${df.esc(runMeta.model_calls ?? 0)}</span>
    `;

    // Fields & Changes tab
    const reasonsHtml = (q.reasons || []).length ? `<div class="df-alert warn">${df.esc(q.reasons.join("；"))}</div>` : "";
    const fsRows = Object.entries(q.field_stats || {})
      .map(
        ([f, s]) => `<tr><td><code>${df.esc(f)}</code></td><td class="num">${df.esc(s.missing_fraction || "—")}</td><td class="num">${df.esc(s.empty_count ?? 0)}</td></tr>`
      )
      .join("");
    df.el("insFieldsBox").innerHTML = `
      ${reasonsHtml}
      <div class="muted-xs">基线：${df.esc(q.baseline || "无（首次）")} · 原始缺失：${df.esc(JSON.stringify(q.source_missing || []))} · 清洗新增缺失：${df.esc(JSON.stringify(q.clean_missing || []))}</div>
      ${fsRows ? `<table class="df-table"><thead><tr><th>字段</th><th class="num">缺失比例</th><th class="num">空值数</th></tr></thead><tbody>${fsRows}</tbody></table>` : ""}
      <pre class="code-box">${df.esc(JSON.stringify(q.changes || {}, null, 2))}</pre>
    `;

    // Pagination Decision tab
    const pagBox = df.el("insPaginationBox");
    if (pagBox) {
      pagBox.innerHTML = df.renderPaginationCard(runMeta.pagination_decision);
    }

    // Diagnostics & Repair tab
    df.el("insDiagBox").innerHTML = `
      <div class="muted-xs" style="font-weight:600;">anomalies.json</div>
      <pre class="code-box">${df.esc(detail.anomalies ? JSON.stringify(detail.anomalies, null, 2) : "无异常归因包")}</pre>
      <div class="muted-xs" style="font-weight:600;">repair_log</div>
      <pre class="code-box">${df.esc(detail.repair_log ? JSON.stringify(detail.repair_log, null, 2) : "无自动/人工修复记录")}</pre>
    `;

    await loadBatchRecordsPage(1);
  } catch (err) {
    df.toast("加载批次详情失败：" + err.message, true);
  }
}

async function loadBatchRecordsPage(page = insRecPage) {
  if (!selectedBatchId) return;
  insRecPage = page;
  const recPageSize = calcTablePageSize("insRecordsBody", 34, 6, "insRec");
  const qs = new URLSearchParams({
    page: String(page),
    page_size: String(recPageSize),
    anomalies_only: df.el("insRecAnomOnly")?.checked ? "1" : "0",
  });
  const q = df.el("insRecSearch")?.value.trim();
  if (q) qs.set("q", q);
  try {
    const data = await df.api(`/api/batches/${encodeURIComponent(selectedBatchId)}/records?${qs.toString()}`);
    const items = data.items || [];
    df.el("insRecordsBody").innerHTML = items.length
      ? items
          .map((r) => {
            const rid = r.record_id || r.job_id || r.news_id || "";
            const hasAnom = (r.anomalies || []).length > 0;
            const loc = (r.cities || r.locations || []).slice(0, 2).join("、") || (r.keywords || []).slice(0, 2).join("、") || "—";
            return `<tr class="${hasAnom ? "alert-row" : ""}">
              <td><code class="df-id">${df.esc(rid)}</code></td>
              <td class="truncate" style="max-width:170px;">${df.esc(r.title || r.name || rid)}</td>
              <td class="muted-xs truncate" style="max-width:100px;">${df.esc(loc)}</td>
              <td class="num">${hasAnom ? df.status("异常", "amber") : df.status("正常", "green")}</td>
              <td class="act"><button type="button" class="btn xs" data-click="loadProvenance" ${df.args(selectedBatchId, rid)}>溯源</button></td>
            </tr>`;
          })
          .join("")
      : `<tr><td colspan="5">${df.empty("无匹配记录", "调整搜索或取消「仅看异常」。", "layers")}</td></tr>`;
    df.el("insRecordsPager").innerHTML = df.pager(data.total, data.page, data.page_size, "loadBatchRecordsPage", "条");
  } catch (err) {
    df.toast("加载清洗记录失败：" + err.message, true);
  }
}

async function loadProvenance(runId, recordId) {
  try {
    const data = await df.api(`/api/batches/${encodeURIComponent(runId)}/provenance?record_id=${encodeURIComponent(recordId)}`);
    df.el("provRecordPill").classList.remove("hidden");
    df.el("provRecordPill").textContent = recordId;
    df.el("provRecordBox").innerHTML = `
      <div class="row-gap" style="margin-bottom:8px;">
        <span class="muted-xs" style="font-weight:600;">raw_refs：</span>
        ${(data.record?.raw_refs || []).map((r) => `<span class="df-tag blue">${df.esc(r)}</span>`).join("") || '<span class="muted-xs">无</span>'}
      </div>
      <pre class="code-box">${df.esc(JSON.stringify(data.record || {}, null, 2))}</pre>`;
    df.el("provAttemptsBox").innerHTML = (data.attempts || []).length
      ? (data.attempts || [])
          .map(
            (a) => `<div class="result-card ${a.status === "ok" ? "decision" : "blocked"}" style="margin-bottom:7px;">
              <div class="row-gap" style="justify-content:space-between;">
                <strong>${df.esc(a.task_id)} · attempt ${df.esc(a.attempt ?? "")}</strong>
                ${df.status(a.status || "—", a.status === "ok" ? "green" : "amber")}
              </div>
              <div class="muted-xs">${df.esc(a.raw_file || "")} · HTTP ${df.esc(a.http_status ?? "—")} · ${df.esc(a.duration_ms ?? 0)}ms</div>
            </div>`
          )
          .join("")
      : df.empty("无尝试记录");
    const rawEntries = Object.entries(data.raw_files || {});
    df.el("provRawBox").innerHTML = rawEntries.length
      ? rawEntries
          .map(
            ([k, v]) => `<div class="stack-xs" style="margin-bottom:8px;"><div class="muted-xs" style="font-weight:600;">${df.esc(k)}</div><pre class="code-box">${df.esc(v.slice(0, 6000))}</pre></div>`
          )
          .join("")
      : df.empty("无原始响应快照");
  } catch (err) {
    df.toast("加载溯源失败：" + err.message, true);
  }
}

async function replayBatch(sourceId, runId) {
  const ok = await df.confirm("离线重放批次", `使用 ${sourceId} 当前活跃版本离线重放历史批次 ${runId}（零站点请求）？`, "开始重放", false);
  if (!ok) return;
  try {
    const res = await df.api(`/api/sources/${encodeURIComponent(sourceId)}/replay`, {
      method: "POST",
      body: JSON.stringify({ source_run_id: runId }),
    });
    df.toast(
      res.exit_code === 2
        ? `重放完成：${res.run_id}（带告警放行，退出码 2）`
        : `重放完成：${res.run_id} (退出码 ${res.exit_code})`,
      res.exit_code === 3
    );
    await loadBatchesPage(1);
    await loadBatchDetail(res.run_id);
  } catch (err) {
    df.toast("离线重放失败：" + err.message, true);
  }
}

function initiateRevision(sourceId, batchId) {
  df.drawer(
    "revDrawer",
    `人工发起修正 · ${sourceId}`,
    `<div class="muted-sm">关联历史批次：<code class="df-id">${df.esc(batchId)}</code></div>
     <label class="df-field">需要修正的问题描述
       <textarea id="revIssueInput" rows="4">核查异常缺失字段并离线重放修正</textarea>
     </label>
     <div class="row-gap">
       <button type="button" class="btn sm primary" data-click="submitRevision" ${df.args(sourceId, batchId)}>创建修正会话</button>
       <button type="button" class="btn sm" data-click="closeRevision">取消</button>
     </div>`
  );
}
async function submitRevision(sourceId, batchId) {
  const issue = df.el("revIssueInput")?.value.trim();
  if (!issue) return df.toast("请填写问题描述", true);
  try {
    const sess = await df.api("/api/agent/revisions", {
      method: "POST",
      body: JSON.stringify({ source_id: sourceId, batch_id: batchId, issue }),
    });
    df.el("revDrawer")?.close();
    df.toast("已创建人工修正会话");
    await refreshAll();
    switchView("workbench");
    await openSession(sess.session_id);
  } catch (err) {
    df.toast("创建修正会话失败：" + err.message, true);
  }
}

/* ---------------- VIEW 3: AGENT WORKBENCH ---------------- */
const TASK_META = {
  onboard: { hint: "接入新源并完成探测 → 开发 → 分页决策 → 清洗 → 双端验收交付。", submit: "提交接入" },
  probe: { hint: "仅派发站点探测验证入口、分页与最小依赖。", submit: "提交探测" },
  pagination_decide: { hint: "派发本地确定性分页决策 Agent（零 LLM、零站点请求）输出串并预估。", submit: "执行分页决策" },
  fields: { hint: "基于历史原始载荷离线验证新增字段并重放，0 站点请求生成候选包待审批。", submit: "提交新增字段" },
  warn: { hint: "人工针对已有数据源发起告警排查与 A/B/C/D 四分类修复。", submit: "提交复核" },
  custom: { hint: "选择并派发你创建的个性化 Agent（受 Sandbox 沙箱约束）。", submit: "派发自定义 Agent" },
  orchestration: { hint: "按所选自定义编排顺序执行全部启用环节。", submit: "开始运行编排" },
  follow: { hint: "在当前会话补充信息或向主控提问。", submit: "发送追问" },
};

/* ---------------- SHARED PROMPT TEMPLATE RENDERER & COLLECTOR ---------------- */
function renderPromptTemplateFields(container, tpl, idPrefix) {
  if (!container) return;
  const fields = tpl?.fields || [];
  if (!fields.length) {
    container.innerHTML = `<div class="task-field wide muted-xs">该编排尚未配置提问模板字段，请前往「Agent 编排 → 提问模板」添加。</div>`;
    return;
  }
  const sources = (stateCache?.domains || []).flatMap((d) => d.sources || []);
  const srcOpts = sources.map((s) => `<option value="${df.esc(s.source_id)}">${df.esc(s.name || s.source_id)} (${df.esc(s.source_id)})</option>`).join("");
  const proxyNodes = (stateCache?.nodes || []).filter((n) => n.enabled && (n.mode === "singbox" || n.mode === "chain" || n.proxy_url));
  const proxyOpts = proxyNodes.map((n) => `<option value="${df.esc(n.node_id)}">${df.esc(n.node_id)} (${df.esc(n.mode || "proxy")})</option>`).join("");
  const enabledCustom = customAgentsCache.filter((a) => a.enabled !== false);
  const customOpts = enabledCustom.map((a) => `<option value="${df.esc(a.role_id)}">${df.esc(a.name)} (${df.esc(a.role_id)})</option>`).join("");
  const sessOpts = sessionsCache.map((s) => `<option value="${df.esc(s.session_id)}">${df.esc(s.title)} (${df.esc(s.session_id)})</option>`).join("");

  container.innerHTML = fields
    .map((f) => {
      const elId = `${idPrefix}_${f.key}`;
      const cls = f.wide ? "task-field wide" : "task-field";
      const reqAttr = f.required ? "required" : "";
      const defVal = f.default ?? "";
      const ph = df.esc(f.placeholder || "");
      if (f.type === "checkbox") {
        return `<label class="opt-in-box"><input id="${df.esc(elId)}" type="checkbox" ${defVal ? "checked" : ""} data-change="updateFlowWithChips" ${df.args(idPrefix)} /><span>${df.esc(f.label)}</span></label>`;
      }
      if (f.type === "textarea" || f.type === "json") {
        return `<label class="${cls}">${df.esc(f.label)}<textarea id="${df.esc(elId)}" rows="${f.type === "json" ? 1 : 2}" placeholder="${ph}" ${reqAttr}>${df.esc(defVal)}</textarea></label>`;
      }
      if (f.type === "source_select") {
        const emptyOpt = f.required ? (sources.length ? "" : '<option value="">暂无已注册数据源</option>') : '<option value="">不指定</option>';
        return `<label class="${cls}">${df.esc(f.label)}<select id="${df.esc(elId)}" ${reqAttr}>${emptyOpt}${srcOpts}</select></label>`;
      }
      if (f.type === "proxy_select") {
        return `<label class="${cls}">${df.esc(f.label)}<select id="${df.esc(elId)}"><option value="">云主机直连（默认）</option>${proxyOpts}</select></label>`;
      }
      if (f.type === "custom_agent_select") {
        const emptyOpt = enabledCustom.length ? "" : '<option value="">暂无已启用自定义 Agent</option>';
        return `<label class="${cls}">${df.esc(f.label)}<select id="${df.esc(elId)}" ${reqAttr} data-change="updateFlow" ${df.args(idPrefix)}>${emptyOpt}${customOpts}</select></label>`;
      }
      if (f.type === "session_select") {
        const emptyOpt = sessionsCache.length ? "" : '<option value="">暂无会话</option>';
        return `<label class="${cls}">${df.esc(f.label)}<select id="${df.esc(elId)}" ${reqAttr}>${emptyOpt}${sessOpts}</select></label>`;
      }
      return `<label class="${cls}">${df.esc(f.label)}<input id="${df.esc(elId)}" type="text" value="${df.esc(defVal)}" placeholder="${ph}" ${reqAttr} /></label>`;
    })
    .join("");
}

function collectPromptTemplateValues(tpl, idPrefix) {
  const out = {};
  for (const f of tpl?.fields || []) {
    const el = df.el(`${idPrefix}_${f.key}`);
    if (!el) continue;
    if (f.type === "checkbox") out[f.key] = Boolean(el.checked);
    else if (f.type === "json") {
      const raw = el.value.trim();
      out[f.key] = raw ? JSON.parse(raw) : null;
    } else {
      out[f.key] = el.value.trim();
    }
  }
  return out;
}

function renderTaskFields() {
  const box = df.el("taskFields");
  if (!box) return;
  df.el("targetPreview")?.classList.add("hidden");

  if (isCurrentSessionLocked()) {
    df.el("taskHint").textContent = "会话已开始，编排已锁定；可继续补充上下文或向主控提问。";
    df.el("intakeSubmitBtn").textContent = "发送追问";
    df.el("previewTargetBtn")?.classList.add("hidden");
    box.innerHTML = `<label class="task-field wide">补充说明 / 追问主控<textarea id="inNotes" rows="2" placeholder="输入补充上下文或提问..." required></textarea></label>`;
    return;
  }

  const orch = getSelectedWbOrch();
  const tpl = orch?.prompt_template || { hint: "填写参数后按编排步骤执行。", submit_label: "开始运行编排", show_target_preview: false, fields: [] };
  df.el("taskHint").textContent = tpl.hint || "";
  df.el("intakeSubmitBtn").textContent = tpl.submit_label || "提交任务";
  df.el("previewTargetBtn")?.classList.toggle("hidden", !tpl.show_target_preview);
  renderPromptTemplateFields(box, tpl, "wb");
  if (!currentSessionDetail?.subsession_order?.length) renderExpectedFlow();
}

df.el("taskResetBtn")?.addEventListener("click", renderTaskFields);
df.el("stopAgentBtn")?.addEventListener("click", cancelCurrentAgentSession);

async function initWorkbenchSession() {
  const data = await df.api("/api/agent/sessions");
  const sessions = data.sessions || [];
  renderSessions(sessions);
  if (sessions.length) await openSession(sessions[0].session_id);
  else await createNewAgentSession();
}
async function createNewAgentSession() {
  try {
    const sess = await df.api("/api/agent/sessions", { method: "POST", body: JSON.stringify({ title: "新协作会话" }) });
    activeTaskKind = "onboard";
    selectedWbOrchId = "orch_intake_full";
    wbSessionPage = 1;
    await refreshSessionsOnly();
    await openSession(sess.session_id);
  } catch (err) {
    df.toast("新建会话失败：" + err.message, true);
  }
}
async function deleteCurrentAgentSessionNow() {
  if (!selectedSession) return;
  const s = currentSessionDetail?.session;
  if (s?.status === "running") return df.toast("运行中的会话无法直接删除，请先停止。", true);
  if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
  df.el("deleteAgentSessBtn")?.blur();
  df.el("delSessWrap")?.classList.add("force-closed");
  try {
    await df.api(`/api/agent/sessions/${encodeURIComponent(selectedSession)}`, { method: "DELETE" });
    closeEventStream();
    selectedSession = null;
    currentSessionDetail = null;
    selectedTicketId = "";
    df.toast("会话已删除");
    const data = await df.api("/api/agent/sessions");
    renderSessions(data.sessions || []);
    if ((data.sessions || []).length) await openSession(data.sessions[0].session_id);
    else await createNewAgentSession();
  } catch (err) {
    df.toast("删除会话失败：" + err.message, true);
  }
}
async function cancelCurrentAgentSession() {
  if (!selectedSession) return;
  if (!(await df.confirm("中止会话", "确定中止当前进行中/等待中的协作会话？", "中止会话"))) return;
  try {
    await df.api(`/api/agent/sessions/${encodeURIComponent(selectedSession)}/cancel`, { method: "POST", body: "{}" });
    df.toast("会话已中止");
    await refreshSessionsOnly();
    await openSession(selectedSession);
  } catch (err) {
    df.toast("中止会话失败：" + err.message, true);
  }
}
async function refreshSessionsOnly() {
  const data = await df.api("/api/agent/sessions");
  renderSessions(data.sessions || []);
}
function setWbSessionPage(p) {
  wbSessionPage = p;
  renderSessions(sessionsCache);
}
function renderSessions(sessions) {
  sessionsCache = Array.isArray(sessions) ? sessions : [];
  const listEl = df.el("wbSessionList");
  const pagerEl = df.el("wbSessionPager");
  const countPill = df.el("wbSessCountPill");
  if (countPill) countPill.textContent = String(sessionsCache.length);
  if (!listEl || !pagerEl) return;
  const wbPageSize = calcListPageSize("wbSessionList", ".wb-sess-item", 56, 4, "wbSess");
  const totalPages = Math.max(1, Math.ceil(sessionsCache.length / wbPageSize));
  wbSessionPage = Math.max(1, Math.min(wbSessionPage, totalPages));
  const slice = sessionsCache.slice((wbSessionPage - 1) * wbPageSize, wbSessionPage * wbPageSize);
  listEl.innerHTML = slice.length
    ? slice
        .map((s) => {
          const st = s.status || "idle";
          const dotCls = st === "running" || st === "active" ? "running" : st === "completed" ? "ok" : st === "blocked" || st === "waiting_local_browser" || st === "awaiting_approval" ? "blocked" : st === "error" ? "error" : "";
          const selCls = selectedSession === s.session_id ? "selected" : "";
          return `<button type="button" class="wb-sess-item ${selCls}" data-click="openSession" ${df.args(s.session_id)}>
            <div class="row-gap" style="justify-content:space-between;flex-wrap:nowrap;">
              <strong class="truncate" style="font-size:12.5px;">${df.esc(s.title || s.session_id)}</strong>
              <span class="st-dot ${dotCls}" style="flex:none;"></span>
            </div>
            <div class="muted-xs truncate">${df.esc(s.ticket_count || 0)} 工单 · ${df.esc(st)}${s.orchestration_name ? " · " + df.esc(s.orchestration_name) : ""}</div>
          </button>`;
        })
        .join("")
    : df.empty("暂无会话", "点击上方「新建会话」开始。", "bot");
  pagerEl.innerHTML = df.pager(sessionsCache.length, wbSessionPage, wbPageSize, "setWbSessionPage", "个", true);
}
function closeEventStream() {
  if (activeEventSource) { activeEventSource.close(); activeEventSource = null; }
  if (sseRefreshTimer) { clearTimeout(sseRefreshTimer); sseRefreshTimer = null; }
  df.el("sseStatusBadge")?.classList.add("hidden");
}
async function previewTarget() {
  try {
    const raw = (df.el("wb_structured_sample")?.value || df.el("inSample")?.value || "").trim();
    const res = await df.api("/api/agent/target/normalize", {
      method: "POST",
      body: JSON.stringify({
        url: df.el("wb_url")?.value || df.el("inUrl")?.value || "",
        goal_text: df.el("wb_goal_text")?.value || df.el("inGoal")?.value || "",
        source_id: (df.el("wb_source_id")?.value || df.el("inSourceId")?.value || "").trim() || null,
        structured_sample: raw ? JSON.parse(raw) : null,
      }),
    });
    const pre = df.el("targetPreview");
    pre.classList.remove("hidden");
    pre.textContent = JSON.stringify(res.target, null, 2);
  } catch (err) {
    df.toast("目标解析失败：" + err.message, true);
  }
}
df.el("taskForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = df.el("intakeSubmitBtn");
  btn.disabled = true;
  try {
    if (!selectedSession) await createNewAgentSession();
    let payload;
    if (isCurrentSessionLocked()) {
      payload = {
        task_kind: "follow",
        use_llm: df.el("inUseLlm").checked,
        orchestration_id: selectedWbOrchId,
        content: (df.el("inNotes")?.value || "").trim(),
      };
    } else {
      const orch = getSelectedWbOrch();
      const tpl = orch?.prompt_template || { fields: [] };
      const inputs = collectPromptTemplateValues(tpl, "wb");
      const baseKind = ORCH_TO_TASK_KIND[selectedWbOrchId] || "orchestration";
      payload = {
        task_kind: baseKind,
        use_llm: df.el("inUseLlm").checked,
        orchestration_id: selectedWbOrchId,
        inputs,
        ...inputs,
      };
      if (baseKind === "warn" && inputs.focus_field) {
        payload.content = `关注字段：${inputs.focus_field}\n${inputs.content || ""}`.trim();
      }
      if (baseKind === "pagination_decide") {
        payload.content = `派发分页决策 Agent 对 ${inputs.source_id || ""} 执行只读分页决策预估`;
      }
    }
    await df.api(`/api/agent/sessions/${encodeURIComponent(selectedSession)}/message`, { method: "POST", body: JSON.stringify(payload) });
    closeWorkbenchComposerModal();
    await refreshSessionsOnly();
    await openSession(selectedSession);
  } catch (err) {
    df.toast("提交失败：" + err.message, true);
  } finally {
    btn.disabled = false;
  }
});

function renderExpectedFlow() {
  const feed = df.el("subChatFeed");
  const badge = df.el("subActiveBadge");
  df.el("subSessionTabs").innerHTML = "";
  badge.className = "pill";
  badge.textContent = "等待派发";
  if (activeTaskKind === "follow") {
    feed.innerHTML = df.empty("补充 / 追问模式", "由主控直接答复，按需再派发专职工单。", "bot");
    return;
  }
  const customSel = df.el("wb_role_id")?.value || "";
  const orchObj = getSelectedWbOrch();
  let roles = [];
  if (selectedWbOrchId === "orch_custom_agent") {
    roles = customSel ? [customSel] : [];
  } else if (orchObj) {
    roles = (orchObj.steps || []).filter((s) => s.enabled !== false).map((s) => s.role);
  }
  feed.innerHTML = `<div style="font-weight:600;font-size:12.5px;">预计派发的专职 Agent</div>` +
    roles.map((r) => `<div class="role-preview-row"><span class="role-badge role-${df.esc(r)}">${df.esc(ROLE_SHORT[r] || r)}</span><div><div style="font-weight:600;font-size:12.5px;">${df.esc(ROLE_NAMES[r] || r)}</div><div class="muted-xs">agents/${df.esc(r)}/work/tkt_${df.esc(r)}_*</div></div></div>`).join("");
}

function focusTicket(ticketId) {
  selectedTicketId = ticketId;
  renderMainSessionPane();
  renderSubSessionPane();
}

function buildLocalBrowserCardHtml(d, sid) {
  const cmds = d.commands || {};
  const winCmd = cmds.windows_powershell || "";
  const tunCmd = cmds.ssh_reverse_tunnel || "";
  return `<div class="local-browser-card">
    <strong style="color:var(--df-warning);">请求接入用户本地无痕 Google Chrome (--incognito)</strong>
    <div class="muted-xs">原因：${df.esc(d.reason || "云端有头 CDP 受阻")}</div>
    <div class="cmd-copy-row"><pre class="code-box">${df.esc(winCmd)}</pre><button type="button" class="btn xs" data-click="copyText" ${df.args(winCmd)}>复制</button></div>
    <div class="cmd-copy-row"><pre class="code-box">${df.esc(tunCmd)}</pre><button type="button" class="btn xs" data-click="copyText" ${df.args(tunCmd)}>复制</button></div>
    <div class="row-gap">
      <input data-local-cdp="${df.esc(sid)}" type="text" value="${df.esc(d.default_cdp_url || "http://127.0.0.1:19222")}" style="flex:1;min-width:160px;" />
      <label class="inline-check muted-xs"><input data-local-incog="${df.esc(sid)}" type="checkbox" />已确认无痕模式启动</label>
      <button type="button" class="btn primary xs" data-click="attachLocalBrowser" ${df.args(sid)}>继续探测</button>
    </div>
  </div>`;
}
async function attachLocalBrowser(sid) {
  const cdpInput = document.querySelector(`[data-local-cdp="${CSS.escape(sid)}"]`);
  const chk = document.querySelector(`[data-local-incog="${CSS.escape(sid)}"]`);
  if (!chk?.checked) return df.toast("请先勾选确认已以无痕模式启动 Chrome。", true);
  try {
    await df.api(`/api/agent/sessions/${encodeURIComponent(sid)}/attach-local-browser`, {
      method: "POST",
      body: JSON.stringify({ cdp_url: cdpInput?.value.trim() || "http://127.0.0.1:19222", incognito_confirmed: true, use_llm: df.el("inUseLlm").checked }),
    });
    await openSession(sid);
  } catch (err) {
    df.toast("接入失败：" + err.message, true);
  }
}

function renderStageStrip(detail) {
  const strip = df.el("agentStageStrip");
  const s = detail?.session || {};
  const events = detail?.events || [];
  if (!events.length) { strip.innerHTML = ""; return; }
  const doneRoles = new Set();
  const blockedRoles = new Set();
  for (const ev of events) {
    if (ev.type === "decision" && ev.data?.role) {
      if (/阻断|暂不|未通过|失败|等待用户接入/i.test((ev.data.body || {}).decision || "")) blockedRoles.add(ev.data.role);
      else doneRoles.add(ev.data.role);
    }
  }
  const hasJsRev = events.some((ev) => ev.data?.target_role === "js_reverse" || ev.data?.role === "js_reverse") || s.active_role === "js_reverse";
  const stages = (s.kind === "probe" ? STAGE_ROLES.filter(([r]) => ["controller", "probe", "js_reverse"].includes(r)) : STAGE_ROLES).filter(([r]) => r !== "js_reverse" || hasJsRev);
  strip.innerHTML = stages
    .map(([role, label], idx) => {
      let cls = "", ico = String(idx + 1);
      if (s.status === "running" && s.active_role === role) cls = "step-running";
      else if (s.status === "waiting_local_browser" && role === "probe") { cls = "step-warn"; ico = "!"; }
      else if (blockedRoles.has(role) && !doneRoles.has(role)) { cls = "step-warn"; ico = "!"; }
      else if (doneRoles.has(role)) { cls = "step-ok"; ico = "✓"; }
      return `<span class="stage-step ${cls}"><i>${ico}</i>${df.esc(label)}</span>`;
    })
    .join("");
}

function renderMainSessionPane() {
  const detail = currentSessionDetail;
  if (!detail) return;
  const s = detail.session || {};
  const events = detail.events || [];
  const subs = detail.subsessions || {};
  df.el("agentGrid")?.classList.remove("new-task");
  if (!events.length) {
    const o = getSelectedWbOrch();
    const stepNames = (o?.steps || []).filter((x) => x.enabled !== false).map((x) => x.label || x.role).join(" → ");
    df.el("mainChatFeed").innerHTML = `
      <div class="wb-ready-card">
        <div class="row-gap" style="justify-content:space-between;">
          <strong>主会话已就绪 · 等待提交首条任务</strong>
          ${df.tag(o ? `编排：${o.name}` : "未绑定编排", "blue")}
        </div>
        <div class="muted-xs">点击左侧垂直帘「任务派发」按钮，在浮窗中选择编排并填写提问模板后提交；会话开始后，该编排将自动锁定且不可变更。</div>
        <div class="row-gap" style="margin-top:2px;"><button type="button" class="btn primary xs" data-click="openWorkbenchComposerModal">打开任务派发</button></div>
        ${stepNames ? `<div class="muted-xs"><strong>预计流程：</strong>${df.esc(stepNames)}</div>` : ""}
      </div>`;
    return;
  }

  const parts = [];
  for (const ev of events) {
    const ts = df.esc((ev.timestamp || "").slice(11, 19));
    if (ev.type === "user_message") {
      parts.push(`<div class="msg-row user"><div class="msg-meta"><strong>你</strong><span class="pill">${df.esc(ev.data?.task_kind || "task")}</span><span>${ts}</span></div><div class="msg-bubble">${df.esc(ev.data?.content || "")}</div></div>`);
    } else if (ev.type === "dispatch") {
      const t = ev.data || {};
      const sub = subs[t.ticket_id] || {};
      const lastDec = (sub.decisions || [])[sub.decisions?.length - 1];
      parts.push(`<button type="button" class="handoff-card ${selectedTicketId === t.ticket_id ? "chosen" : ""}" data-click="focusTicket" ${df.args(t.ticket_id)}>
        <span class="role-badge role-${df.esc(t.target_role)}">${df.esc(ROLE_SHORT[t.target_role] || t.target_role)}</span>
        <div class="handoff-body">
          <div class="row-gap"><strong>${df.esc(ROLE_NAMES[t.target_role] || t.target_role)}</strong><span class="ticket-code">${df.esc(t.ticket_id)}</span></div>
          <div class="muted-xs truncate">${df.esc(lastDec ? lastDec.body?.decision : t.purpose)}</div>
        </div>
        ${sessionStatusHtml(sub.status === "ok" ? "completed" : sub.status)}
      </button>`);
    } else if (ev.type === "decision" && ev.data?.role === "controller") {
      const body = ev.data.body || {};
      parts.push(`<div class="result-card decision ${/阻断|未通过|等待/.test(body.decision || "") ? "blocked" : ""}">
        <div class="row-gap" style="justify-content:space-between;"><strong>主控 controller</strong><span class="muted-xs">${ts}</span></div>
        <div><strong>decision：</strong>${df.esc(body.decision)}</div>
        <div class="muted-xs"><strong>basis：</strong>${df.esc(body.basis)}</div>
      </div>`);
    } else if (ev.type === "local_browser_request") {
      parts.push(buildLocalBrowserCardHtml(ev.data || {}, s.session_id));
    } else if (ev.type === "overlap_warning") {
      const ow = ev.data || {};
      parts.push(`<div class="action-card overlap-card">
        <div class="row-gap" style="justify-content:space-between;">
          <strong>同域源 ID 重合度告警</strong>
          ${ow.blocked ? df.status("已阻断上线", "red") : df.status("需人工复核", "amber")}
        </div>
        <div class="muted-xs">${df.esc(ow.message || "")}</div>
        <div class="row-gap"><span class="df-tag">重合源 ${df.esc(ow.peer_source_id || "")}</span><span class="df-tag">重合率 ${Math.round((ow.overlap_ratio || 0) * 100)}%（${df.esc(ow.shared_count ?? 0)}/${df.esc(ow.candidate_count ?? 0)}）</span></div>
      </div>`);
    } else if (ev.type === "approval_candidate") {
      const c = ev.data || {};
      const matched = (detail.approval_candidates || []).find((x) => x.candidate_id === c.candidate_id) || c;
      const doneRes = matched.approval_result;
      const patchTxt = JSON.stringify(c.mapping_patch || {}, null, 2);
      const afterM = c.after_metrics || {};
      const statusBadge = doneRes
        ? (doneRes.status === "approved" ? df.status(`已发布 ${doneRes.new_version || ""}`, "green") : doneRes.status === "verified" ? df.status("已双端复验", "green") : doneRes.status === "rejected" ? df.status("已放弃") : df.status("复验未通过", "red"))
        : df.status("等待审批", "amber");
      parts.push(`<div class="action-card approval-card">
        <div class="row-gap" style="justify-content:space-between;">
          <strong>候选修订包 · ${df.esc(c.source_id || "")} → ${df.esc(c.next_version || "v2")}（${c.kind === "fields" ? "新增字段" : "A 类修复"}）</strong>
          ${statusBadge}
        </div>
        <div class="muted-xs">${df.esc(c.summary || "")}</div>
        <pre class="code-box" style="max-height:110px;">${df.esc(patchTxt)}</pre>
        <div class="row-gap muted-xs">
          <span>重放退出码：${df.esc(afterM.exit_code ?? "—")}</span>
          <span>站点请求：${df.esc(afterM.site_requests ?? 0)} 次</span>
          ${afterM.new_field ? `<span>新字段非空：${df.esc(afterM.new_field_non_empty ?? 0)}/${df.esc(afterM.new_field_total ?? 0)}</span>` : ""}
        </div>
        ${doneRes ? "" : `<div class="row-gap">
          <button type="button" class="btn primary xs" data-click="approveCandidate" ${df.args(s.session_id, 'verify_and_activate')}>双端复验并发布新版本</button>
          <button type="button" class="btn xs" data-click="approveCandidate" ${df.args(s.session_id, 'dual_verify')}>仅双端复验</button>
          <button type="button" class="btn danger xs" data-click="approveCandidate" ${df.args(s.session_id, 'reject')}>放弃候选</button>
        </div>`}
      </div>`);
    } else if (ev.type === "reprobe_suggestion") {
      const rs = ev.data || {};
      parts.push(`<div class="action-card">
        <div class="row-gap" style="justify-content:space-between;">
          <strong>建议回流增量重探 · ${df.esc(rs.source_id || "")} → ${df.esc(rs.next_version || "v2")}</strong>
          ${df.tag("B 类 / 缺字段", "amber")}
        </div>
        <div class="muted-xs">${df.esc(rs.reason || "")}</div>
        <div class="row-gap"><button type="button" class="btn warn xs" data-click="triggerReprobeFromSession" ${df.args(s.session_id)}>发起增量重探 (${df.esc(rs.next_version || "v2")})</button></div>
      </div>`);
    } else if (ev.type === "template_curation_suggestion") {
      const ts = ev.data || {};
      parts.push(`<div class="action-card">
        <div class="row-gap" style="justify-content:space-between;">
          <strong>可沉淀为复用模板 · ${df.esc(ts.target_role || "probe")}/${df.esc(ts.kind || "composite")}/${df.esc(ts.name || "")}/${df.esc(ts.version || "v1")}</strong>
          ${df.tag("模板沉淀", "blue")}
        </div>
        <div class="muted-xs">${df.esc(ts.reason || "")}</div>
        <div class="row-gap"><button type="button" class="btn xs primary" data-click="triggerCurateFromSession" ${df.args(s.session_id)}>派发模板沉淀 Agent 入库</button></div>
      </div>`);
    }
  }
  df.el("mainChatFeed").innerHTML = parts.join("");
}

async function approveCandidate(sid, action) {
  const label = action === "verify_and_activate" ? "双端复验并正式启用新版本" : action === "dual_verify" ? "仅执行双端复验" : "放弃此候选包";
  if (!(await df.confirm("候选包审批", `确定要执行：${label}？`, "确认", action !== "reject"))) return;
  try {
    const res = await df.api(`/api/agent/sessions/${encodeURIComponent(sid)}/approve-candidate`, {
      method: "POST",
      body: JSON.stringify({ action }),
    });
    df.toast(res.status === "approved" ? `已发布并启用 ${res.new_version}` : res.status === "verified" ? "双端复验通过" : res.status === "rejected" ? "已放弃候选包" : "双端复验未通过", res.status === "verify_failed");
    await openSession(sid, { keepStream: true });
    await refreshAll();
  } catch (err) {
    df.toast("审批操作失败：" + err.message, true);
  }
}

async function triggerReprobeFromSession(sid) {
  try {
    const res = await df.api(`/api/agent/sessions/${encodeURIComponent(sid)}/reprobe`, { method: "POST", body: JSON.stringify({}) });
    df.toast(`已发起增量重探：${res.source_id} → ${res.flow_version}`);
    await refreshSessionsOnly();
    await openSession(res.session_id);
  } catch (err) {
    df.toast("发起重探失败：" + err.message, true);
  }
}

async function triggerCurateFromSession(sid) {
  try {
    const res = await df.api(`/api/agent/sessions/${encodeURIComponent(sid)}/curate-from-session`, { method: "POST", body: JSON.stringify({}) });
    df.toast(res.report?.admitted ? `模板已入库：${res.report.template_ref}` : `模板未通过门禁：${res.report?.reason || ""}`, !res.report?.admitted);
    await openSession(sid, { keepStream: true });
  } catch (err) {
    df.toast("模板沉淀失败：" + err.message, true);
  }
}

function renderSubSessionPane() {
  const detail = currentSessionDetail;
  if (!detail) return;
  const order = detail.subsession_order || [];
  const subs = detail.subsessions || {};
  if (!order.length) { renderExpectedFlow(); return; }
  if (!selectedTicketId || !subs[selectedTicketId]) selectedTicketId = order[order.length - 1];

  df.el("subSessionTabs").innerHTML = order
    .map((tid) => `<button type="button" class="sub-tab ${tid === selectedTicketId ? "active" : ""}" data-click="focusTicket" ${df.args(tid)}><span class="st-dot ${df.esc(subs[tid].status)}"></span>${df.esc(ROLE_SHORT[subs[tid].role] || subs[tid].role)}</button>`)
    .join("");
  const cur = subs[selectedTicketId];
  df.el("subActiveBadge").textContent = `${cur.role} · ${cur.ticket_id}`;
  const cards = [`<div class="msg-row user"><div class="msg-meta"><strong>工单指令</strong><span class="ticket-code">${df.esc(cur.ticket_id)}</span></div><div class="msg-bubble">${df.esc(cur.purpose || "")}</div></div>`];
  if (cur.pagination_decision) {
    cards.push(df.renderPaginationCard(cur.pagination_decision));
  }
  for (const dec of cur.decisions || []) {
    const b = dec.body || {};
    cards.push(`<div class="result-card decision ${/阻断|未通过|失败/.test(b.decision || "") ? "blocked" : ""}"><div><strong>decision：</strong>${df.esc(b.decision)}</div><div class="muted-xs"><strong>basis：</strong>${df.esc(b.basis)}</div></div>`);
  }
  for (const te of cur.tool_events || []) {
    const d = te.data || {};
    cards.push(`<div class="result-card status"><div class="muted-xs"><strong>${te.type === "tool_call" ? "调用" : "返回"}</strong> <code>${df.esc(d.tool || "")}</code> · ${df.esc(d.summary || JSON.stringify(d.args || {}))}</div></div>`);
  }
  for (const req of cur.local_browser_requests || []) cards.push(buildLocalBrowserCardHtml(req, detail.session.session_id));
  df.el("subChatFeed").innerHTML = cards.join("");
}

function openHandoffFilesModal() {
  const detail = currentSessionDetail;
  const subs = detail?.subsessions || {};
  const sections = (detail?.subsession_order || []).map((tid) => {
    const sub = subs[tid];
    const items = [...(sub.authorized_inputs || []).map((p) => ["输入", p]), ...(sub.artifacts || []).map((p) => ["产出", p])];
    if (!items.length) return "";
    return `<div><div class="row-gap" style="margin-bottom:4px;"><strong>${df.esc(ROLE_NAMES[sub.role] || sub.role)}</strong><span class="ticket-code">${df.esc(tid)}</span></div>` +
      items.map(([tag, p]) => `<div class="drawer-kv"><span>${df.tag(tag)} <code class="df-id" style="display:inline;">${df.esc(p)}</code></span><button class="btn xs" data-click="copyText" ${df.args(p)}>复制</button></div>`).join("") + `</div>`;
  }).filter(Boolean);
  df.drawer("handoffDrawer", "交接文件", sections.join("") || df.empty("当前会话暂无交接文件"));
}

async function openSession(sid, { keepStream = false } = {}) {
  if (!keepStream) closeEventStream();
  selectedSession = sid;
  renderSessions(sessionsCache);
  const detail = await df.api(`/api/agent/sessions/${encodeURIComponent(sid)}`);
  currentSessionDetail = detail;
  const s = detail.session || {};
  const isRunning = s.status === "running" || s.status === "active";
  const canStop = ["running", "active", "waiting_local_browser", "awaiting_approval"].includes(s.status);
  df.el("agentSessStatusPill").outerHTML = `<span id="agentSessStatusPill">${sessionStatusHtml(s.status, s.active_role)}</span>`;
  df.el("deleteAgentSessBtn").disabled = isRunning;
  df.el("delSessWrap")?.classList.toggle("is-disabled", isRunning);
  const stopBtn = df.el("stopAgentBtn");
  if (stopBtn) stopBtn.disabled = !canStop;
  if (s.orchestration_locked && s.orchestration_id) {
    selectedWbOrchId = s.orchestration_id;
    activeTaskKind = "follow";
  } else if (!s.orchestration_locked && (detail.events || []).length === 0) {
    if (activeTaskKind === "follow") activeTaskKind = ORCH_TO_TASK_KIND[selectedWbOrchId] || "onboard";
    selectedWbOrchId = TASK_KIND_TO_ORCH[activeTaskKind] || selectedWbOrchId || "orch_intake_full";
  }
  renderWorkbenchOrchSelector();
  renderTaskFields();
  const isLiveProg = s.status === "running" || s.status === "active" || s.status === "waiting_local_browser" || s.status === "awaiting_approval";
  df.el("timelineProgress").textContent = (isLiveProg && s.progress_message) ? s.progress_message : (detail.target?.url || "");
  const tp = df.el("agentTargetPill");
  tp.classList.toggle("hidden", !s.source_id);
  if (s.source_id) tp.textContent = `${s.domain || "—"} / ${s.source_id}`;
  const sp = df.el("agentSessionIdPill");
  sp.classList.remove("hidden");
  sp.textContent = s.session_id;
  df.el("agentBlock").classList.toggle("hidden", !["blocked", "waiting_local_browser", "awaiting_approval"].includes(s.status));
  renderStageStrip(detail);
  renderMainSessionPane();
  renderSubSessionPane();

  if (!keepStream && isRunning) {
    df.el("sseStatusBadge").classList.remove("hidden");
    activeEventSource = df.openEventStream(
      `/api/agent/sessions/${encodeURIComponent(sid)}/stream?after=${(detail.events || []).length}`,
      {
        onMessage: (ev) => {
          if (ev.type === "done") {
            closeEventStream();
            openSession(sid, { keepStream: true }).then(() => refreshAll());
            return;
          }
          if (!sseRefreshTimer) {
            sseRefreshTimer = setTimeout(() => {
              sseRefreshTimer = null;
              openSession(sid, { keepStream: true });
            }, 200);
          }
        },
        onError: () => closeEventStream(),
      }
    );
  }
}

/* ---------------- VIEW 4: AGENT ORCHESTRATIONS ---------------- */
function switchOrchTab(tab) {
  document.querySelectorAll("[data-orchtab]").forEach((b) => b.classList.toggle("active", b.dataset.orchtab === tab));
  df.el("orch-tab-step")?.classList.toggle("active", tab === "step");
  df.el("orch-tab-prompt")?.classList.toggle("active", tab === "prompt");
  df.el("orch-tab-run")?.classList.toggle("active", tab === "run");
  if (tab === "prompt") renderOrchPromptEditor();
  if (tab === "run") renderOrchRunPanel();
}

function markOrchDirty(flag = true) {
  orchDirty = flag;
  df.el("orchDirtyPill")?.classList.toggle("hidden", !flag);
}

function renderOrchView() {
  renderOrchMetrics();
  renderOrchRolePicker();
  renderOrchList();
  if (!selectedOrchId && orchsCache.length) {
    selectOrch(orchsCache[0].orch_id);
  } else if (orchDraft) {
    renderOrchCanvas();
    renderOrchStepInspector();
    renderOrchRunPanel();
  }
}

function renderOrchMetrics() {
  const builtinCnt = orchsCache.filter((o) => o.builtin).length;
  const customCnt = orchsCache.filter((o) => !o.builtin).length;
  const activeCnt = orchsCache.filter((o) => o.enabled !== false).length;
  const box = df.el("orchMetrics");
  if (!box) return;
  box.innerHTML = df.metrics([
    ["编排总数", orchsCache.length, "pair"],
    ["系统沉淀", builtinCnt, "layers", "blue"],
    ["用户自定义", customCnt, "bot", "green"],
    ["启用中", activeCnt, "ok", "green"],
    ["可用环节角色", orchAvailableRoles.length, "node"],
  ]);
}

function renderOrchRolePicker() {
  const sel = df.el("orchAddRoleSelect");
  if (!sel) return;
  sel.innerHTML = orchAvailableRoles
    .map((r) => {
      const tag = r.kind === "custom" ? "[自定义] " : r.kind === "gate" ? "[门禁] " : "";
      return `<option value="${df.esc(r.role)}">${df.esc(tag + r.label)} (${df.esc(r.role)})</option>`;
    })
    .join("");
}

function setOrchPage(p) { orchPage = p; renderOrchList(); }

function renderOrchList() {
  const listEl = df.el("orchList");
  const pagerEl = df.el("orchPager");
  if (!listEl || !pagerEl) return;
  const q = (df.el("orchSearchInput")?.value || "").trim().toLowerCase();
  const cat = df.el("orchCatFilter")?.value || "all";
  const filtered = orchsCache.filter((o) => {
    if (cat === "builtin" && !o.builtin) return false;
    if (cat === "custom_only" && o.builtin) return false;
    if (q && !`${o.orch_id} ${o.name} ${o.description || ""}`.toLowerCase().includes(q)) return false;
    return true;
  });
  df.el("orchTotalPill").textContent = String(filtered.length);
  const orchPageSize = calcListPageSize("orchList", ".orch-item", 62, 5, "orch");
  const totalPages = Math.max(1, Math.ceil(filtered.length / orchPageSize));
  orchPage = Math.max(1, Math.min(orchPage, totalPages));
  const slice = filtered.slice((orchPage - 1) * orchPageSize, orchPage * orchPageSize);

  listEl.innerHTML = slice.length
    ? slice
        .map(
          (o) => `<div class="orch-item ${selectedOrchId === o.orch_id ? "selected" : ""}" data-click="selectOrch" ${df.args(o.orch_id)}>
            <div class="row-gap" style="justify-content:space-between;flex-wrap:nowrap;">
              <strong class="truncate">${df.esc(o.name)}</strong>
              ${o.builtin ? df.tag(o.is_modified ? "已改写" : "内置", o.is_modified ? "amber" : "blue") : df.tag("自定义", "green")}
            </div>
            <div class="muted-xs truncate">${df.esc(o.orch_id)} · ${(o.steps || []).filter((s) => s.enabled !== false).length}/${(o.steps || []).length} 步</div>
          </div>`
        )
        .join("")
    : df.empty("无匹配编排", "调整筛选或点击右上角「新建编排」。", "pair");
  pagerEl.innerHTML = df.pager(filtered.length, orchPage, orchPageSize, "setOrchPage", "个", true);
}

function selectOrch(orchId) {
  const found = orchsCache.find((o) => o.orch_id === orchId);
  if (!found) return;
  selectedOrchId = orchId;
  orchDraft = JSON.parse(JSON.stringify(found));
  selectedOrchStepIdx = 0;
  markOrchDirty(false);
  renderOrchList();
  renderOrchCanvas();
  renderOrchStepInspector();
  renderOrchPromptEditor();
  renderOrchRunPanel();
}

function renderOrchCanvas() {
  if (!orchDraft) return;
  df.el("orchCanvasTitle").textContent = orchDraft.name || orchDraft.orch_id;
  const badge = df.el("orchCanvasBadge");
  badge.classList.remove("hidden");
  badge.className = "pill " + (orchDraft.builtin ? "pill-accent" : "pill-ok");
  badge.textContent = orchDraft.builtin ? (orchDraft.is_modified ? "系统沉淀 · 已改写" : "系统沉淀") : "用户自定义";
  df.el("orchSaveBtn").disabled = false;
  df.el("orchCloneBtn").disabled = false;
  df.el("orchResetBtn").classList.toggle("hidden", !(orchDraft.builtin && orchDraft.is_modified));
  df.el("orchDeleteBtn").classList.toggle("hidden", Boolean(orchDraft.builtin));

  df.el("orchMetaName").value = orchDraft.name || "";
  df.el("orchMetaDesc").value = orchDraft.description || "";
  df.el("orchMetaEnabled").checked = orchDraft.enabled !== false;

  const steps = orchDraft.steps || [];
  const canvas = df.el("orchFlowCanvas");
  if (!steps.length) {
    canvas.innerHTML = df.empty("暂无环节", "从下方选择角色点击「追加到末尾」。", "pair");
    return;
  }
  const html = [];
  steps.forEach((s, idx) => {
    const roleMeta = orchAvailableRoles.find((r) => r.role === s.role) || {};
    const shortTxt = roleMeta.short_label || ROLE_SHORT[s.role] || s.role.slice(0, 2);
    const condLbl = orchConditions[s.condition] || s.condition;
    const failLbl = orchFailurePolicies[s.on_failure] || s.on_failure;
    html.push(`<div class="orch-node ${idx === selectedOrchStepIdx ? "selected" : ""} ${s.enabled === false ? "disabled" : ""}" data-click="selectOrchStep" ${df.args(idx)}>
      <div class="orch-node-idx">${idx + 1}</div>
      <span class="role-badge role-${df.esc(s.role)}">${df.esc(shortTxt)}</span>
      <div class="orch-node-body">
        <div class="row-gap"><strong>${df.esc(s.label || s.role)}</strong><code class="df-id" style="display:inline;">${df.esc(s.role)}</code>${s.enabled === false ? df.tag("已停用") : ""}</div>
        <div class="muted-xs truncate">${df.esc(s.purpose || "未填写指令说明")}</div>
        <div class="row-gap muted-xs" style="margin-top:2px;">
          <span class="df-tag">${df.esc(condLbl)}</span>
          <span class="df-tag">${df.esc("失败：" + failLbl)}</span>
        </div>
      </div>
      <div class="orch-node-ops" data-click="ignoreStepClick">
        <button type="button" class="btn xs" data-click="moveOrchStep" ${df.args(idx, -1)} ${idx === 0 ? "disabled" : ""} title="上移">↑</button>
        <button type="button" class="btn xs" data-click="moveOrchStep" ${df.args(idx, 1)} ${idx === steps.length - 1 ? "disabled" : ""} title="下移">↓</button>
        <button type="button" class="btn xs" data-click="toggleOrchStep" ${df.args(idx)} title="启用/停用">${s.enabled === false ? "开" : "关"}</button>
        <button type="button" class="btn xs danger" data-click="removeOrchStep" ${df.args(idx)} ${steps.length <= 1 ? "disabled" : ""} title="移除">×</button>
      </div>
    </div>`);
    if (idx < steps.length - 1) {
      html.push(`<div class="orch-arrow">↓</div>`);
    }
  });
  canvas.innerHTML = html.join("");
}

function selectOrchStep(idx) {
  selectedOrchStepIdx = idx;
  renderOrchCanvas();
  renderOrchStepInspector();
}

function renderOrchStepInspector() {
  const box = df.el("orchStepInspector");
  if (!box || !orchDraft || !(orchDraft.steps || []).length) return;
  const s = orchDraft.steps[selectedOrchStepIdx];
  if (!s) return;
  const roleOpts = orchAvailableRoles.map((r) => `<option value="${df.esc(r.role)}" ${s.role === r.role ? "selected" : ""}>${df.esc(r.label)} (${df.esc(r.role)})</option>`).join("");
  const condOpts = Object.entries(orchConditions).map(([k, v]) => `<option value="${df.esc(k)}" ${s.condition === k ? "selected" : ""}>${df.esc(v)}</option>`).join("");
  const failOpts = Object.entries(orchFailurePolicies).map(([k, v]) => `<option value="${df.esc(k)}" ${s.on_failure === k ? "selected" : ""}>${df.esc(v)}</option>`).join("");
  box.innerHTML = `
    <div class="row-gap" style="justify-content:space-between;">
      <strong>环节 #${selectedOrchStepIdx + 1} · ${df.esc(s.step_id)}</strong>
      <label class="inline-check muted-xs"><input type="checkbox" ${s.enabled !== false ? "checked" : ""} data-change="setStepEnabled" />启用</label>
    </div>
    <label class="df-field">执行角色<select data-change="setStepRole">${roleOpts}</select></label>
    <label class="df-field">环节名称<input type="text" value="${df.esc(s.label || "")}" data-input="setStepLabel" /></label>
    <label class="df-field">执行条件<select data-change="setStepCondition">${condOpts}</select></label>
    <label class="df-field">失败策略<select data-change="setStepOnFailure">${failOpts}</select></label>
    <label class="df-field">环节指令 / 职责说明<textarea rows="5" data-input="setStepPurpose">${df.esc(s.purpose || "")}</textarea></label>
  `;
}

function updateDraftStepField(key, val) {
  if (!orchDraft || !orchDraft.steps[selectedOrchStepIdx]) return;
  orchDraft.steps[selectedOrchStepIdx][key] = val;
  markOrchDirty(true);
  if (key !== "purpose" && key !== "label") renderOrchCanvas();
  else {
    const nodes = df.el("orchFlowCanvas")?.querySelectorAll(".orch-node");
    const n = nodes?.[selectedOrchStepIdx];
    if (n && key === "label") {
      const st = n.querySelector("strong");
      if (st) st.textContent = val;
    }
  }
}

function moveOrchStep(idx, delta) {
  if (!orchDraft) return;
  const ni = idx + delta;
  if (ni < 0 || ni >= orchDraft.steps.length) return;
  const tmp = orchDraft.steps[idx];
  orchDraft.steps[idx] = orchDraft.steps[ni];
  orchDraft.steps[ni] = tmp;
  selectedOrchStepIdx = ni;
  markOrchDirty(true);
  renderOrchCanvas();
  renderOrchStepInspector();
}

function toggleOrchStep(idx) {
  if (!orchDraft || !orchDraft.steps[idx]) return;
  orchDraft.steps[idx].enabled = orchDraft.steps[idx].enabled === false;
  markOrchDirty(true);
  renderOrchCanvas();
  renderOrchStepInspector();
}

function removeOrchStep(idx) {
  if (!orchDraft || orchDraft.steps.length <= 1) return;
  orchDraft.steps.splice(idx, 1);
  selectedOrchStepIdx = Math.max(0, Math.min(selectedOrchStepIdx, orchDraft.steps.length - 1));
  markOrchDirty(true);
  renderOrchCanvas();
  renderOrchStepInspector();
}

function addOrchStepFromSelect() {
  if (!orchDraft) return;
  const role = df.el("orchAddRoleSelect")?.value;
  if (!role) return;
  const meta = orchAvailableRoles.find((r) => r.role === role) || {};
  orchDraft.steps.push({
    step_id: `s_${Date.now().toString(36).slice(-4)}_${role}`,
    role,
    label: meta.label || role,
    purpose: `执行 ${meta.label || role} 环节`,
    condition: "always",
    on_failure: "block",
    enabled: true,
  });
  selectedOrchStepIdx = orchDraft.steps.length - 1;
  markOrchDirty(true);
  renderOrchCanvas();
  renderOrchStepInspector();
}

async function saveCurrentOrch() {
  if (!orchDraft) return;
  try {
    await df.api(`/api/agent/orchestrations/${encodeURIComponent(orchDraft.orch_id)}/update`, {
      method: "POST",
      body: JSON.stringify({
        name: orchDraft.name,
        description: orchDraft.description,
        category: orchDraft.category,
        enabled: orchDraft.enabled,
        steps: orchDraft.steps,
        prompt_template: orchDraft.prompt_template,
      }),
    });
    markOrchDirty(false);
    df.toast(`已保存编排：${orchDraft.name}`);
    await refreshAll();
    selectOrch(orchDraft.orch_id);
  } catch (err) {
    df.toast("保存编排失败：" + err.message, true);
  }
}

function openNewOrchDrawer() {
  df.drawer(
    "newOrchDrawer",
    "新建自定义 Agent 编排",
    `<label class="df-field">编排 ID (orch_id)<input id="noId" type="text" placeholder="如 my_check_flow" /></label>
     <label class="df-field">编排名称<input id="noName" type="text" placeholder="如 每日质量与合规联检" /></label>
     <label class="df-field">说明<textarea id="noDesc" rows="2" placeholder="简述编排目标"></textarea></label>
     <label class="df-field">初始起始角色<select id="noStartRole">${orchAvailableRoles.map((r) => `<option value="${df.esc(r.role)}">${df.esc(r.label)}</option>`).join("")}</select></label>
     <button type="button" class="btn sm primary" data-click="submitNewOrch">创建编排</button>`
  );
}

async function submitNewOrch() {
  const orch_id = (df.el("noId")?.value || "").trim().toLowerCase();
  const name = (df.el("noName")?.value || "").trim();
  const role = df.el("noStartRole")?.value || "schedule";
  const rMeta = orchAvailableRoles.find((r) => r.role === role) || {};
  if (!orch_id || !name) return df.toast("请填写编排 ID 和名称", true);
  try {
    await df.api("/api/agent/orchestrations", {
      method: "POST",
      body: JSON.stringify({
        orch_id,
        name,
        description: (df.el("noDesc")?.value || "").trim(),
        category: "custom",
        steps: [{ step_id: `s_1_${role}`, role, label: rMeta.label || role, purpose: "", condition: "always", on_failure: "block", enabled: true }],
      }),
    });
    df.el("newOrchDrawer")?.close();
    df.toast(`已创建编排：${name}`);
    await refreshAll();
    selectOrch(orch_id);
  } catch (err) {
    df.toast("创建失败：" + err.message, true);
  }
}

function cloneCurrentOrch() {
  if (!orchDraft) return;
  const defId = `${orchDraft.orch_id}_copy`.slice(0, 44);
  df.drawer(
    "cloneOrchDrawer",
    `克隆编排 · ${orchDraft.name}`,
    `<label class="df-field">新编排 ID<input id="coId" type="text" value="${df.esc(defId)}" /></label>
     <label class="df-field">新编排名称<input id="coName" type="text" value="${df.esc(orchDraft.name + "（副本）")}" /></label>
     <button type="button" class="btn sm primary" data-click="submitCloneOrch">确认克隆</button>`
  );
}

async function submitCloneOrch() {
  if (!orchDraft) return;
  const new_orch_id = (df.el("coId")?.value || "").trim().toLowerCase();
  const new_name = (df.el("coName")?.value || "").trim();
  try {
    await df.api(`/api/agent/orchestrations/${encodeURIComponent(orchDraft.orch_id)}/clone`, {
      method: "POST",
      body: JSON.stringify({ new_orch_id, new_name }),
    });
    df.el("cloneOrchDrawer")?.close();
    df.toast(`已克隆为：${new_orch_id}`);
    await refreshAll();
    selectOrch(new_orch_id);
  } catch (err) {
    df.toast("克隆失败：" + err.message, true);
  }
}

async function resetCurrentOrch() {
  if (!orchDraft || !orchDraft.builtin) return;
  if (!(await df.confirm("恢复默认", `确定丢弃对「${orchDraft.name}」的修改并恢复系统默认？`, "恢复"))) return;
  try {
    await df.api(`/api/agent/orchestrations/${encodeURIComponent(orchDraft.orch_id)}/reset`, { method: "POST", body: "{}" });
    df.toast("已恢复系统默认编排");
    await refreshAll();
    selectOrch(orchDraft.orch_id);
  } catch (err) {
    df.toast("恢复失败：" + err.message, true);
  }
}

async function deleteCurrentOrch() {
  if (!orchDraft || orchDraft.builtin) return;
  if (!(await df.confirm("删除编排", `确定删除自定义编排「${orchDraft.name}」？`, "删除"))) return;
  const delId = orchDraft.orch_id;
  try {
    await df.api(`/api/agent/orchestrations/${encodeURIComponent(delId)}/delete`, { method: "POST", body: "{}" });
    df.toast(`已删除 ${delId}`);
    selectedOrchId = "";
    orchDraft = null;
    await refreshAll();
    renderOrchView();
  } catch (err) {
    df.toast("删除失败：" + err.message, true);
  }
}

function renderOrchPromptEditor() {
  const box = df.el("orchPromptEditor");
  if (!box || !orchDraft) return;
  const tpl = (orchDraft.prompt_template ??= {
    hint: `填写参数后按「${orchDraft.name || orchDraft.orch_id}」步骤顺序执行。`,
    submit_label: "开始运行编排",
    show_target_preview: false,
    fields: [{ key: "source_id", label: "数据源（可选）", type: "source_select", required: false, wide: false, placeholder: "", default: "" }],
  });
  const types = Object.keys(orchPromptFieldTypes).length
    ? orchPromptFieldTypes
    : { text: "单行文本", textarea: "多行文本", source_select: "数据源下拉", proxy_select: "代理出口节点", custom_agent_select: "个性化 Agent 下拉", session_select: "协作会话下拉", json: "JSON 结构", checkbox: "勾选开关" };
  const fieldCards = (tpl.fields || [])
    .map((f, idx) => {
      const tOpts = Object.entries(types).map(([k, v]) => `<option value="${df.esc(k)}" ${f.type === k ? "selected" : ""}>${df.esc(v)}</option>`).join("");
      return `<div class="tpl-field-card">
        <div class="row-gap" style="justify-content:space-between;">
          <strong class="muted-xs">字段 #${idx + 1} · <code>{${df.esc(f.key)}}</code></strong>
          <div class="row-gap" style="gap:3px;">
            <button type="button" class="btn xs" data-click="moveOrchPromptField" ${df.args(idx, -1)} ${idx === 0 ? "disabled" : ""}>↑</button>
            <button type="button" class="btn xs" data-click="moveOrchPromptField" ${df.args(idx, 1)} ${idx === tpl.fields.length - 1 ? "disabled" : ""}>↓</button>
            <button type="button" class="btn xs danger" data-click="removeOrchPromptField" ${df.args(idx)} ${tpl.fields.length <= 1 ? "disabled" : ""}>×</button>
          </div>
        </div>
        <div class="form-grid-2" style="gap:5px 7px;">
          <label class="df-field">键名 (key)<input type="text" value="${df.esc(f.key)}" data-input="setPromptKey" ${df.args(idx)} /></label>
          <label class="df-field">控件类型<select data-change="setPromptType" ${df.args(idx)}>${tOpts}</select></label>
          <label class="df-field wide">显示名称<input type="text" value="${df.esc(f.label)}" data-input="setPromptLabel" ${df.args(idx)} /></label>
          <label class="df-field wide">占位提示<input type="text" value="${df.esc(f.placeholder || "")}" data-input="setPromptPlaceholder" ${df.args(idx)} /></label>
          <label class="inline-check muted-xs"><input type="checkbox" ${f.required ? "checked" : ""} data-change="setPromptRequired" ${df.args(idx)} />必填</label>
          <label class="inline-check muted-xs"><input type="checkbox" ${f.wide ? "checked" : ""} data-change="setPromptWide" ${df.args(idx)} />占满整行</label>
        </div>
      </div>`;
    })
    .join("");

  box.innerHTML = `
    <div class="muted-xs">自定义编排提问模板会直接出现在「Agent 协作台」主会话底部；环节指令中可用 <code>{字段键名}</code> 自动注入用户输入。</div>
    <label class="df-field">提交按钮文案<input type="text" value="${df.esc(tpl.submit_label || "")}" data-input="setSubmitLabel" /></label>
    <label class="df-field">底部说明提示<input type="text" value="${df.esc(tpl.hint || "")}" data-input="setPromptHint" /></label>
    <div class="stack-sm">${fieldCards}</div>
    <button type="button" class="btn xs" data-click="addOrchPromptField">+ 添加提问字段</button>
  `;
}

function updateOrchPromptField(idx, key, val) {
  if (!orchDraft?.prompt_template?.fields?.[idx]) return;
  orchDraft.prompt_template.fields[idx][key] = val;
  markOrchDirty(true);
}
function addOrchPromptField() {
  if (!orchDraft) return;
  const fields = (orchDraft.prompt_template.fields ??= []);
  const n = fields.length + 1;
  fields.push({ key: `field_${n}`, label: `自定义字段 ${n}`, type: "text", required: false, wide: false, placeholder: "", default: "" });
  markOrchDirty(true);
  renderOrchPromptEditor();
}
function moveOrchPromptField(idx, delta) {
  const fields = orchDraft?.prompt_template?.fields;
  if (!fields) return;
  const ni = idx + delta;
  if (ni < 0 || ni >= fields.length) return;
  const tmp = fields[idx];
  fields[idx] = fields[ni];
  fields[ni] = tmp;
  markOrchDirty(true);
  renderOrchPromptEditor();
}
function removeOrchPromptField(idx) {
  const fields = orchDraft?.prompt_template?.fields;
  if (!fields || fields.length <= 1) return;
  fields.splice(idx, 1);
  markOrchDirty(true);
  renderOrchPromptEditor();
}

function renderOrchRunPanel() {
  const box = df.el("orchRunPanel");
  if (!box || !orchDraft) return;
  const tpl = orchDraft.prompt_template || { fields: [] };
  box.innerHTML = `
    <div class="muted-xs">运行 <strong>${df.esc(orchDraft.name)}</strong> 后将自动跳转至「Agent 协作台」实时监控。</div>
    <div id="orchRunFields" class="task-fields"></div>
    <label class="inline-check muted-xs"><input id="orRunLlm" type="checkbox" checked />启用 LLM（本地确定性环节始终零 LLM）</label>
    <button type="button" class="btn sm primary" data-click="runCurrentOrch">${df.esc(tpl.submit_label || "运行编排并前往协作台")}</button>
  `;
  renderPromptTemplateFields(df.el("orchRunFields"), tpl, "or");
}

async function runCurrentOrch() {
  if (!orchDraft) return;
  try {
    const inputs = collectPromptTemplateValues(orchDraft.prompt_template, "or");
    const res = await df.api(`/api/agent/orchestrations/${encodeURIComponent(orchDraft.orch_id)}/run`, {
      method: "POST",
      body: JSON.stringify({
        async: true,
        inputs,
        source_id: inputs.source_id || null,
        url: inputs.url || null,
        field_name: inputs.field_name || null,
        goal_text: inputs.goal_text || inputs.content || "",
        use_llm: Boolean(df.el("orRunLlm")?.checked),
      }),
    });
    df.toast(`已启动编排：${orchDraft.name}`);
    switchView("workbench");
    await refreshSessionsOnly();
    await openSession(res.session_id);
  } catch (err) {
    df.toast("启动编排失败：" + err.message, true);
  }
}

/* ---------------- VIEW 5: NODES (Paginated + Drawers) ---------------- */
function setNodePage(p) { nodePage = p; renderNodes(); }
function renderNodes() {
  const nodes = stateCache?.nodes || [];
  const singbox = stateCache?.singbox || {};
  const enabledCnt = nodes.filter((n) => n.enabled).length;
  const sbCnt = nodes.filter((n) => n.mode === "singbox").length;
  const chCnt = nodes.filter((n) => n.mode === "chain").length;
  const cdpCnt = nodes.filter((n) => n.mode === "cdp" || n.mode === "local_cdp").length;

  df.el("nodeMetrics").innerHTML = df.metrics([
    ["节点总数", nodes.length, "node"],
    ["已启用", enabledCnt, "ok", "green"],
    ["sing-box 节点", sbCnt, "server"],
    ["链式组合", chCnt, "pair", "blue"],
    ["浏览器 CDP", cdpCnt, "pulse"],
  ]);

  const sbBadge = df.el("singboxStatusBadge");
  sbBadge.className = "pill " + (singbox.running ? "pill-ok" : singbox.binary ? "pill-accent" : "pill-warn");
  sbBadge.textContent = singbox.running ? `sing-box 运行 (${(singbox.active_ports || []).join(",")})` : singbox.binary ? "sing-box 已就绪" : "未安装 sing-box";
  const sbErr = df.el("singboxError");
  sbErr.classList.toggle("hidden", !singbox.last_error);
  if (singbox.last_error) sbErr.textContent = singbox.last_error;

  const q = (df.el("nodeSearchInput")?.value || "").trim().toLowerCase();
  const mode = df.el("nodeModeFilter")?.value || "";
  const filtered = nodes.filter((n) => {
    if (mode && n.mode !== mode) return false;
    if (q && !`${n.node_id} ${n.name} ${n.endpoint || ""} ${n.server_hint || ""}`.toLowerCase().includes(q)) return false;
    return true;
  });

  const nodePageSize = calcTablePageSize("nodesTableBody", 50, 5, "nodes");
  const totalPages = Math.max(1, Math.ceil(filtered.length / nodePageSize));
  nodePage = Math.max(1, Math.min(nodePage, totalPages));
  const slice = filtered.slice((nodePage - 1) * nodePageSize, nodePage * nodePageSize);

  df.el("nodesTableBody").innerHTML = slice.length
    ? slice
        .map((n) => {
          const avCls = n.mode === "chain" ? "chain" : n.mode === "singbox" ? "relay" : "";
          const tag = n.mode === "chain" ? "CH" : n.mode === "singbox" ? "SB" : n.mode === "cdp" || n.mode === "local_cdp" ? "CR" : "ND";
          const addr = n.mode === "chain" ? `${n.relay_node_id} → ${n.exit_node_id}` : n.endpoint || n.server_hint || "—";
          const caps = n.capabilities || [];
          const capsHtml = caps.slice(0, 2).map((c) => `<span class="df-tag">${df.esc(c)}</span>`).join("")
            + (caps.length > 2 ? `<span class="df-tag" title="${df.esc(caps.join(", "))}">+${caps.length - 2}</span>` : "");
          return `<tr>
            <td title="${df.esc(`${n.name} (${n.node_id})`)}"><div class="node-cell-main"><span class="node-avatar ${avCls}">${tag}</span><div class="node-cell-text"><strong>${df.esc(n.name)}</strong><code class="df-id">${df.esc(n.node_id)}</code></div></div></td>
            <td><div class="node-mode-cell">${df.tag(n.mode)}${n.role ? df.tag(n.role, "blue") : ""}</div></td>
            <td class="muted-xs" title="${df.esc(addr)}">${df.esc(addr)}</td>
            <td title="${df.esc(caps.join(", "))}"><div class="node-caps-cell">${capsHtml}</div></td>
            <td class="num">${df.esc(n.max_concurrency || 4)}</td>
            <td>${n.enabled ? df.status("已启用", "green") : df.status("已停用")}</td>
            <td class="act">
              <div class="row-gap" style="justify-content:flex-end;">
                <button type="button" class="btn xs" data-click="toggleNode" ${df.args(n.node_id, !n.enabled)}>${n.enabled ? "停用" : "启用"}</button>
                ${n.mode === "singbox" || n.mode === "chain" ? `<button type="button" class="btn xs danger" data-click="deleteNode" ${df.args(n.node_id)}>删除</button>` : ""}
              </div>
            </td>
          </tr>`;
        })
        .join("")
    : `<tr><td colspan="7">${df.empty("无匹配节点", "调整筛选条件或导入 sing-box 节点。", "node")}</td></tr>`;

  df.el("nodesPager").innerHTML = df.pager(filtered.length, nodePage, nodePageSize, "setNodePage", "个节点");
}

function openImportNodeDrawer() {
  df.drawer(
    "importNodeDrawer",
    "URL 导入 sing-box 节点",
    `<label class="df-field">VLESS URL（支持多行，凭据隔离存储）
      <textarea id="drImportUris" rows="5" placeholder="vless://...#Label"></textarea>
    </label>
    <label class="df-field">节点角色
      <select id="drImportRole"><option value="relay">前置 / 直出节点 (relay)</option><option value="exit">落地节点 (exit)</option></select>
    </label>
    <button type="button" class="btn sm primary" data-click="submitImportNodes">导入并重载</button>`
  );
}
async function submitImportNodes() {
  const uris = df.el("drImportUris")?.value.trim();
  if (!uris) return df.toast("请输入 VLESS URL", true);
  try {
    await df.api("/api/nodes/import", { method: "POST", body: JSON.stringify({ uris, role: df.el("drImportRole").value }) });
    df.el("importNodeDrawer")?.close();
    df.toast("节点已导入");
    await refreshAll();
  } catch (err) {
    df.toast("导入失败：" + err.message, true);
  }
}
function openChainNodeDrawer() {
  const sbNodes = (stateCache?.nodes || []).filter((n) => n.mode === "singbox");
  const opts = sbNodes.map((n) => `<option value="${df.esc(n.node_id)}">${df.esc(n.name)} (${df.esc(n.role || "relay")})</option>`).join("");
  df.drawer(
    "chainNodeDrawer",
    "新建链式代理 (detour)",
    `<label class="df-field">前置节点 (relay)<select id="drChainRelay">${opts || '<option value="">请先导入 URL 节点</option>'}</select></label>
     <label class="df-field">落地节点 (exit)<select id="drChainExit">${opts || '<option value="">请先导入 URL 节点</option>'}</select></label>
     <label class="df-field">组合名称（可选）<input id="drChainName" type="text" placeholder="HK_Relay → TW_Exit" /></label>
     <button type="button" class="btn sm primary" data-click="submitChainNode">创建链式组合</button>`
  );
}
async function submitChainNode() {
  try {
    await df.api("/api/nodes/chain", {
      method: "POST",
      body: JSON.stringify({ relay_node_id: df.el("drChainRelay").value, exit_node_id: df.el("drChainExit").value, name: df.el("drChainName").value }),
    });
    df.el("chainNodeDrawer")?.close();
    df.toast("已创建链式代理");
    await refreshAll();
  } catch (err) {
    df.toast("创建失败：" + err.message, true);
  }
}
async function toggleNode(nodeId, enabled) {
  try {
    await df.api("/api/nodes", { method: "POST", body: JSON.stringify({ node_id: nodeId, enabled }) });
    await refreshAll();
  } catch (err) { df.toast(err.message, true); }
}
async function deleteNode(nodeId) {
  if (!(await df.confirm("删除节点", `确定删除节点 ${nodeId}？`, "删除"))) return;
  try {
    await df.api("/api/nodes/delete", { method: "POST", body: JSON.stringify({ node_id: nodeId }) });
    df.toast("节点已删除");
    await refreshAll();
  } catch (err) { df.toast("删除失败：" + err.message, true); }
}
async function reloadSingbox() {
  try {
    await df.api("/api/nodes/reload", { method: "POST", body: "{}" });
    df.toast("已触发 sing-box 重载");
    await refreshAll();
  } catch (err) { df.toast("重载失败：" + err.message, true); }
}

/* ---------------- VIEW 5: SERVICES, POSTGRESQL & SCHEDULES ---------------- */
function switchSvcTab(tab) {
  document.querySelectorAll("[data-svctab]").forEach((b) => b.classList.toggle("active", b.dataset.svctab === tab));
  for (const k of ["pg", "schedules", "history"]) df.el(`svc-tab-${k}`)?.classList.toggle("active", k === tab);
  if (tab === "history") requestAnimationFrame(() => loadHistoryPage());
  if (tab === "schedules") requestAnimationFrame(() => renderSchedules());
}

async function reconnectDb() {
  try {
    const status = await df.api("/api/db/config", {method: "POST", body: "{}"});
    await refreshDbStatus();
    df.toast(status.connected ? "已重连 PostgreSQL" : status.last_error || "PostgreSQL 已禁用", !status.connected);
  } catch (err) {
    df.toast("重连失败：" + err.message, true);
  }
}

async function refreshDbStatus() {
  try {
    dbCache = await df.api("/api/db/status");
    updateRailPgBadge(dbCache);
    renderServicesView();
  } catch (err) {
    df.toast("读取数据库状态失败：" + err.message, true);
  }
}

function renderServicesView() {
  const db = dbCache || stateCache?.database || {};
  const tables = db.tables || {};
  const readOnly = db.read_only || db.backend === "json_read_only";
  const backend = readOnly ? "JSON 缓存（只读）" : db.connected ? "PostgreSQL" : "本地 JSON";
  const scheds = stateCache?.schedules || [];
  const inFlight = (stateCache?.in_flight || []).length;
  df.el("svcSchCount").textContent = scheds.length;

  df.el("svcMetrics").innerHTML = df.metrics([
    ["存储后端", backend, "db", db.connected && !readOnly ? "green" : "amber"],
    ["PG 数据源", df.num(tables.pdl_sources ?? 0), "layers"],
    ["PG 批次", df.num(tables.pdl_batches ?? 0), "clock"],
    ["PG 清洗记录", df.num(tables.pdl_clean_records ?? 0), "file", "blue"],
    ["定时任务", scheds.length, "cal"],
    ["在途批次", inFlight, "pulse", inFlight > 0 ? "blue" : ""],
  ]);

  const badge = df.el("svcDbBackendBadge");
  badge.className = "pill " + (db.connected && !readOnly ? "pill-ok" : "pill-warn");
  badge.textContent = db.connected && !readOnly ? `PostgreSQL v${db.server_version || ""} · ${db.latency_ms ?? 0}ms` : backend;

  const sb = stateCache?.singbox || {};
  df.el("svcStatusStrip").innerHTML = `
    <div class="svc-cell"><div class="svc-cell-title">PostgreSQL ${db.connected ? df.status("已连接", "green") : df.status("离线", "amber")}</div><small>${df.esc(db.last_error || `源：${db.dsn_source || "—"}`)}</small></div>
    <div class="svc-cell"><div class="svc-cell-title">Cron 调度器 ${df.status("运行中", "green")}</div><small>UTC+8 · ${scheds.filter((s) => s.enabled).length}/${scheds.length} 启用</small></div>
    <div class="svc-cell"><div class="svc-cell-title">sing-box ${sb.running ? df.status("运行中", "green") : df.status(sb.binary ? "就绪" : "未安装")}</div><small>${(sb.active_ports || []).length} 个活动端口</small></div>
    <div class="svc-cell"><div class="svc-cell-title">LLM 渠道 ${llmCache?.valid ? df.status("就绪", "green") : df.status("缺项", "amber")}</div><small>7 核心 + 可选 JS 逆向</small></div>`;

  // Populate PG form values (do not overwrite password)
  const cfg = db.config || {};
  if (document.activeElement?.closest("#dbConfigForm") == null) {
    df.el("pgHost").value = cfg.host || "127.0.0.1";
    df.el("pgPort").value = cfg.port || 5432;
    df.el("pgDbname").value = cfg.dbname || "plain_data_layer";
    df.el("pgUser").value = cfg.user || "pdl";
    df.el("pgSslmode").value = cfg.sslmode || "prefer";
    df.el("pgEnabled").checked = cfg.enabled !== false;
    df.el("pgPassword").placeholder = cfg.password_set ? "已设置密码（留空保持不变）" : "请输入密码";
  }
  df.el("dbCfgPath").textContent = db.config_file || "config/database.yaml";
  const alertBox = df.el("dbAlertBox");
  if (readOnly || db.last_error) {
    alertBox.className = "df-alert warn";
    alertBox.textContent = `${backend}：${db.last_error || "暂停写入，请检查数据库状态"}`;
  } else {
    alertBox.className = "df-alert hidden";
  }

  // PG Table rows
  df.el("pgTablesBody").innerHTML = Object.entries(PG_TABLE_DOCS)
    .map(
      ([tbl, desc]) => `<tr><td><code class="df-id">${df.esc(tbl)}</code></td><td class="muted-xs">${df.esc(desc)}</td><td class="num">${df.num(tables[tbl] ?? 0)}</td></tr>`
    )
    .join("");
}

async function testPgConnection() {
  try {
    const res = await df.api("/api/db/test", {
      method: "POST",
      body: JSON.stringify({
        host: df.el("pgHost").value.trim(),
        port: parseInt(df.el("pgPort").value || "5432", 10),
        dbname: df.el("pgDbname").value.trim(),
        user: df.el("pgUser").value.trim(),
        password: df.el("pgPassword").value,
        sslmode: df.el("pgSslmode").value,
      }),
    });
    if (res.ok) df.toast(`连接成功：PostgreSQL ${res.server_version} (${res.latency_ms}ms)`);
    else df.toast(`连接失败：${res.error}`, true);
  } catch (err) {
    df.toast("测试连接失败：" + err.message, true);
  }
}

df.el("dbConfigForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const status = await df.api("/api/db/config", {
      method: "POST",
      body: JSON.stringify({
        enabled: df.el("pgEnabled").checked,
        host: df.el("pgHost").value.trim(),
        port: parseInt(df.el("pgPort").value || "5432", 10),
        dbname: df.el("pgDbname").value.trim(),
        user: df.el("pgUser").value.trim(),
        password: df.el("pgPassword").value,
        sslmode: df.el("pgSslmode").value,
      }),
    });
    df.el("pgPassword").value = "";
    dbCache = status;
    updateRailPgBadge(status);
    renderServicesView();
    df.toast(status.connected ? "已保存并成功连接 PostgreSQL" : `配置已保存，但当前无法连接：${status.last_error || "已禁用"}`, !status.connected && status.enabled);
  } catch (err) {
    df.toast("保存失败：" + err.message, true);
  }
});

async function previewLocalToPg() {
  try {
    const res = await df.api("/api/db/sync", { method: "POST", body: JSON.stringify({ dry_run: true }) });
    if (!res.preview?.diff) throw new Error("未返回迁移差异");
    const box = df.drawer("migrationPreview", "本地数据迁移到 PG · 只读预览",
      '<p>请核对差异。实际迁移需使用命令行工具。</p><pre class="code-box"></pre>');
    box.querySelector("pre").textContent = JSON.stringify(res.preview.diff, null, 2);
  } catch (err) {
    df.toast("预览失败：" + err.message, true);
  }
}

// Schedules
function setSchPage(p) { schPage = p; renderSchedules(); }
function renderSchedules() {
  const scheds = stateCache?.schedules || [];
  const schPageSize = calcTablePageSize("schedulesTableBody", 46, 5, "sch");
  const totalPages = Math.max(1, Math.ceil(scheds.length / schPageSize));
  schPage = Math.max(1, Math.min(schPage, totalPages));
  const slice = scheds.slice((schPage - 1) * schPageSize, schPage * schPageSize);

  df.el("schedulesTableBody").innerHTML = slice.length
    ? slice
        .map(
          (s) => `<tr>
            <td><strong>${df.esc(s.name)}</strong><code class="df-id">${df.esc(s.schedule_id)}</code></td>
            <td>${df.esc(s.source_id)}</td>
            <td><span class="df-tag blue">${df.esc(s.cron)}</span></td>
            <td class="muted-xs">${df.esc(df.time(s.next_run_at, true))}</td>
            <td>${s.last_exit_code != null ? exitStatusHtml(s.last_exit_code) : df.status("待触发")}</td>
            <td>${s.enabled ? df.status("启用中", "green") : df.status("已暂停")}</td>
            <td class="act">
              <div class="row-gap" style="justify-content:flex-end;">
                <button type="button" class="btn xs" data-click="toggleSchedule" ${df.args(s.schedule_id, !s.enabled)}>${s.enabled ? "暂停" : "启用"}</button>
                <button type="button" class="btn xs danger" data-click="deleteSchedule" ${df.args(s.schedule_id)}>删除</button>
              </div>
            </td>
          </tr>`
        )
        .join("")
    : `<tr><td colspan="7">${df.empty("暂无定时任务", "点击「新建定时任务」配置 5 字段 Cron。", "cal")}</td></tr>`;

  df.el("schedulesPager").innerHTML = df.pager(scheds.length, schPage, schPageSize, "setSchPage", "个任务");
}

function openNewScheduleDrawer(domain = "") {
  const sources = (stateCache?.domains || []).flatMap((d) => (!domain || d.domain === domain ? d.sources || [] : []));
  const opts = sources.map((s) => `<option value="${df.esc(s.source_id)}">${df.esc(s.name || s.source_id)}</option>`).join("");
  df.drawer(
    "newSchDrawer",
    "新建定时任务（Cron · UTC+8）",
    `<label class="df-field">数据源<select id="drSchSource">${opts || '<option value="demo_jobs">demo_jobs</option>'}</select></label>
     <label class="df-field">Cron 表达式<input id="drSchCron" type="text" value="0 9 * * *" /></label>
     <div class="row-gap">
       <button type="button" class="btn xs" data-click="dailyCron">每天 09:00</button>
       <button type="button" class="btn xs" data-click="weekdayCron">工作日 09:00</button>
       <button type="button" class="btn xs" data-click="sixHourCron">每 6 小时</button>
     </div>
     <label class="df-field">名称（可选）<input id="drSchName" type="text" placeholder="每日例行采集" /></label>
     <button type="button" class="btn sm primary" data-click="submitNewSchedule">创建定时任务</button>`
  );
}
async function submitNewSchedule() {
  try {
    await df.api("/api/schedules", {
      method: "POST",
      body: JSON.stringify({ source_id: df.el("drSchSource").value, cron: df.el("drSchCron").value.trim(), name: df.el("drSchName").value.trim() }),
    });
    df.el("newSchDrawer")?.close();
    df.toast("定时任务已创建");
    await refreshAll();
  } catch (err) {
    df.toast("创建失败：" + err.message, true);
  }
}
async function toggleSchedule(id, enabled) {
  try {
    await df.api(`/api/schedules/${encodeURIComponent(id)}/toggle`, { method: "POST", body: JSON.stringify({ enabled }) });
    await refreshAll();
  } catch (err) { df.toast(err.message, true); }
}
async function deleteSchedule(id) {
  if (!(await df.confirm("删除定时任务", `确定删除定时任务 ${id}？`, "删除"))) return;
  try {
    await df.api(`/api/schedules/${encodeURIComponent(id)}`, { method: "DELETE" });
    df.toast("已删除定时任务");
    await refreshAll();
  } catch (err) { df.toast(err.message, true); }
}

// Execution history (server-paginated)
let _histTimer = null;
function debounceHist() {
  clearTimeout(_histTimer);
  _histTimer = setTimeout(() => { histPage = 1; loadHistoryPage(); }, 220);
}
async function loadHistoryPage(page = histPage) {
  histPage = page;
  const histPageSize = calcTablePageSize("historyTableBody", 39, 6, "hist");
  const qs = new URLSearchParams({ page: String(page), page_size: String(histPageSize) });
  const src = df.el("histSourceFilter")?.value || "";
  const mode = df.el("histModeFilter")?.value || "";
  const ec = df.el("histExitFilter")?.value || "";
  const q = df.el("histSearchInput")?.value.trim() || "";
  if (src) qs.set("source_id", src);
  if (mode) qs.set("mode", mode);
  if (ec !== "") qs.set("exit_code", ec);
  if (q) qs.set("q", q);
  try {
    const data = await df.api(`/api/batches?${qs.toString()}`);
    const items = data.items || [];
    df.el("historyTableBody").innerHTML = items.length
      ? items
          .map(
            (b) => `<tr>
              <td><code class="df-id">${df.esc(b.run_id)}</code></td>
              <td>${df.esc(b.source_id)}</td>
              <td>${df.tag(b.flow_version || "v1")}</td>
              <td class="muted-xs">${df.esc(b.mode || "run")}</td>
              <td class="num">${df.num((b.quality_summary || {}).unique_records ?? 0)}</td>
              <td class="num">${df.duration(b.duration_ms)}</td>
              <td>${exitStatusHtml(b.exit_code)}</td>
              <td class="muted-xs">${df.esc(df.time(b.started_at, true))}</td>
              <td class="act"><button type="button" class="btn xs" data-click="openBatchInInspector" ${df.args(b.run_id)}>查看</button></td>
            </tr>`
          )
          .join("")
      : `<tr><td colspan="9">${df.empty("暂无执行记录", "调整筛选条件或执行数据源。", "clock")}</td></tr>`;
    df.el("historyPager").innerHTML = df.pager(data.total, data.page, data.page_size, "loadHistoryPage", "条记录");
  } catch (err) {
    df.toast("加载执行历史失败：" + err.message, true);
  }
}

/* ---------------- VIEW 6: CONFIG, PROMPTS & TEMPLATES (Paginated) ---------------- */
function captureLlmDrafts() {
  document.querySelectorAll(".llm-card").forEach((card) => {
    const role = card.dataset.role;
    const d = (llmDrafts[role] ??= {});
    card.querySelectorAll("input[data-field]").forEach((inp) => {
      const f = inp.dataset.field;
      if (f === "api_key" && !inp.value.trim()) return;
      d[f] = inp.value.trim();
    });
  });
}
function setLlmPage(p) {
  captureLlmDrafts();
  llmPage = p;
  if (llmCache) renderLlmConfig(llmCache);
}
function getLlmPageSize() {
  const grid = df.el("llmGrid");
  if (!grid || grid.clientHeight < 120 || grid.clientWidth < 200) return llmLastPageSize || 9;
  const cs = getComputedStyle(grid);
  const colTracks = (cs.gridTemplateColumns || "").split(" ").filter((t) => t && t !== "none");
  const cols = Math.max(1, colTracks.length || Math.floor((grid.clientWidth + 10) / 320));
  const padY = (parseFloat(cs.paddingTop) || 0) + (parseFloat(cs.paddingBottom) || 0);
  const gap = parseFloat(cs.rowGap) || 10;
  const availH = Math.max(0, grid.clientHeight - padY);
  const firstCard = grid.querySelector(".llm-card");
  const cardH = firstCard && firstCard.offsetHeight > 80 ? firstCard.offsetHeight : 172;
  const rows = Math.max(2, Math.floor((availH + gap) / (cardH + gap)));
  return Math.max(cols * 2, cols * rows);
}

if (typeof ResizeObserver !== "undefined") {
  const llmGridEl = df.el("llmGrid");
  if (llmGridEl) {
    let llmResizeRaf = 0;
    new ResizeObserver(() => {
      if (!llmCache || llmGridEl.clientHeight < 120) return;
      if (llmResizeRaf) cancelAnimationFrame(llmResizeRaf);
      llmResizeRaf = requestAnimationFrame(() => {
        llmResizeRaf = 0;
        const nextSize = getLlmPageSize();
        if (nextSize !== llmLastPageSize) {
          if (document.querySelector(".llm-card")) captureLlmDrafts();
          renderLlmConfig(llmCache);
        }
      });
    }).observe(llmGridEl);
  }
}

function renderLlmConfig(llm) {
  llmCache = llm;
  const ctrlModel = llm?.roles?.controller?.model;
  df.el("orchModelPill").textContent = ctrlModel ? `controller · ${ctrlModel}` : "controller";
  const badge = df.el("llmBadge");
  badge.className = "pill " + (llm.valid ? "pill-ok" : "pill-warn");
  badge.innerHTML = `<span class="dot"></span>${llm.valid ? "模型就绪" : `缺 ${llm.errors.length} 项`}`;
  df.el("llmFilePath").textContent = llm.config_file || "config/agents/llm.yaml";

  const errEl = df.el("llmErrors");
  errEl.classList.toggle("hidden", !(llm.errors || []).length);
  if ((llm.errors || []).length) errEl.textContent = "配置校验未通过：" + llm.errors.map((e) => `${e.role}.${e.field}`).join("、");

  const entries = Object.entries(llm.roles || {});
  const pageSize = getLlmPageSize();
  llmLastPageSize = pageSize;
  adaptivePageSizes.llm = pageSize;
  const totalPages = Math.max(1, Math.ceil(entries.length / pageSize));
  llmPage = Math.max(1, Math.min(llmPage, totalPages));
  const slice = entries.slice((llmPage - 1) * pageSize, llmPage * pageSize);

  df.el("llmGrid").innerHTML = slice
    .map(([role, r]) => {
      const d = llmDrafts[role] || {};
      const titleTip = `${r.name} (${role})`;
      const badgeTip = r.execution_mode === "local"
        ? "本地确定性执行 · 零 LLM · 免配密钥"
        : r.inherited_from
          ? `自定义角色 · 继承 ${r.inherited_from}`
          : "";
      return `<div class="llm-card" data-role="${df.esc(role)}">
        <div class="llm-card-head">
          <strong class="llm-card-title" title="${df.esc(titleTip)}">${df.esc(r.name)} <span class="muted-xs">(${df.esc(role)})</span></strong>
          <span class="llm-card-badges" ${badgeTip ? `title="${df.esc(badgeTip)}"` : ""}>
            ${r.custom ? df.tag("自定义", "blue") : ""}
            ${r.execution_mode === "local" ? df.status("本地 · 零 LLM", "green") : r.configured ? df.status(r.inherited_from ? "已继承" : "就绪", "green") : r.optional ? df.status("可选", "amber") : df.status("缺项", "red")}
          </span>
        </div>
        <div class="llm-card-fields">
          <input type="text" data-field="base_url" value="${df.esc(d.base_url ?? r.base_url)}" placeholder="base_url" />
          <input type="password" data-field="api_key" value="${df.esc(d.api_key || "")}" placeholder="api_key（当前：${df.esc(r.api_key_masked || "未填写")}）" />
          <input type="text" data-field="model" value="${df.esc(d.model ?? r.model)}" placeholder="model" />
          <input type="text" data-field="reasoning_effort" value="${df.esc(d.reasoning_effort ?? (r.reasoning_effort || ""))}" placeholder="reasoning_effort（可选）" />
        </div>
      </div>`;
    })
    .join("");
  df.el("llmPager").innerHTML = df.pager(entries.length, llmPage, pageSize, "setLlmPage", "个角色");
}

df.el("saveLlmBtn")?.addEventListener("click", async () => {
  captureLlmDrafts();
  try {
    const res = await df.api("/api/agent/config", { method: "POST", body: JSON.stringify({ agents: llmDrafts }) });
    llmDrafts = {};
    renderLlmConfig(res);
    df.toast(res.valid ? "模型配置已保存并通过校验" : `已保存，仍有 ${res.errors.length} 项缺失`, !res.valid);
  } catch (err) { df.toast("保存失败：" + err.message, true); }
});

function setCustomAgentPage(p) { customAgentPage = p; renderCustomAgents(); }

function renderCustomAgents() {
  const tbody = df.el("customAgentsTableBody");
  const pager = df.el("customAgentsPager");
  if (!tbody || !pager) return;
  const q = (df.el("customAgentSearch")?.value || "").trim().toLowerCase();
  const filtered = customAgentsCache.filter((a) => !q || `${a.role_id} ${a.name} ${a.description || ""}`.toLowerCase().includes(q));
  const customPageSize = calcTablePageSize("customAgentsTableBody", 46, 5, "custom");
  const totalPages = Math.max(1, Math.ceil(filtered.length / customPageSize));
  customAgentPage = Math.max(1, Math.min(customAgentPage, totalPages));
  const slice = filtered.slice((customAgentPage - 1) * customPageSize, customAgentPage * customPageSize);

  tbody.innerHTML = slice.length
    ? slice
        .map((a) => {
          const tpLabel = customToolProfiles[a.tool_profile]?.label || a.tool_profile;
          const hkLabel = a.hook_stage === "post_inspect" ? "接入验收后" : "手动派发";
          const modeTxt = a.execution_mode === "local" ? "本地 · 零 LLM" : `LLM · 继承 ${a.inherit_llm_from || "controller"}`;
          return `<tr>
            <td><strong>${df.esc(a.name)}</strong><code class="df-id">${df.esc(a.role_id)}</code></td>
            <td><span class="role-badge" style="width:auto;padding:0 7px;">${df.esc(a.short_label || a.name.slice(0, 2))}</span></td>
            <td class="muted-xs">${df.esc(tpLabel)}</td>
            <td>${df.tag(hkLabel, a.hook_stage === "post_inspect" ? "blue" : "")}</td>
            <td class="muted-xs">${df.esc(modeTxt)}</td>
            <td>${a.enabled !== false ? df.status("启用中", "green") : df.status("已停用")}</td>
            <td class="act">
              <div class="row-gap" style="justify-content:flex-end;">
                <button type="button" class="btn xs" data-click="dispatchCustomAgentShortcut" ${df.args(a.role_id)}>派发</button>
                <button type="button" class="btn xs" data-click="openCustomAgentDrawer" ${df.args(a.role_id)}>编辑</button>
                <button type="button" class="btn xs" data-click="toggleCustomAgent" ${df.args(a.role_id, a.enabled === false)}>${a.enabled === false ? "启用" : "停用"}</button>
                <button type="button" class="btn xs danger" data-click="deleteCustomAgent" ${df.args(a.role_id)}>删除</button>
              </div>
            </td>
          </tr>`;
        })
        .join("")
    : `<tr><td colspan="7">${df.empty("暂无个性化 Agent", "点击右上角「+ 新建个性化 Agent」可套用模板快速创建。", "bot")}</td></tr>`;
  pager.innerHTML = df.pager(filtered.length, customAgentPage, customPageSize, "setCustomAgentPage", "个");
}

function applyCustomPreset(presetId) {
  const p = customPresetsCache.find((x) => x.preset_id === presetId);
  if (!p) return;
  if (df.el("caRoleId") && !df.el("caRoleId").disabled) df.el("caRoleId").value = p.role_id;
  if (df.el("caName")) df.el("caName").value = p.name;
  if (df.el("caShort")) df.el("caShort").value = p.short_label;
  if (df.el("caDesc")) df.el("caDesc").value = p.description;
  if (df.el("caToolProfile")) df.el("caToolProfile").value = p.tool_profile;
  if (df.el("caHookStage")) df.el("caHookStage").value = p.hook_stage;
  if (df.el("caExecMode")) df.el("caExecMode").value = p.execution_mode;
  if (df.el("caPrompt")) df.el("caPrompt").value = p.system_prompt;
}

function openCustomAgentDrawer(roleId = "") {
  const existing = roleId ? customAgentsCache.find((a) => a.role_id === roleId) : null;
  const isEdit = Boolean(existing);
  const promptText = existing ? (promptsCache[existing.role_id]?.content || "") : "";
  const presetBtns = isEdit
    ? ""
    : `<div class="row-gap" style="margin-bottom:4px;"><span class="muted-xs" style="font-weight:600;">快捷预设：</span>${customPresetsCache.map((p) => `<button type="button" class="btn xs" data-click="applyCustomPreset" ${df.args(p.preset_id)}>${df.esc(p.name)}</button>`).join("")}</div>`;
  const tpOpts = Object.entries(customToolProfiles).map(([k, v]) => `<option value="${df.esc(k)}" ${(existing?.tool_profile || "readonly_data") === k ? "selected" : ""}>${df.esc(v.label)}</option>`).join("");
  const hkOpts = Object.entries(customHookStages).map(([k, v]) => `<option value="${df.esc(k)}" ${(existing?.hook_stage || "manual") === k ? "selected" : ""}>${df.esc(v)}</option>`).join("");
  const inheritOpts = ["controller", "probe", "build", "clean", "inspect", "repair"].map((r) => `<option value="${r}" ${(existing?.inherit_llm_from || "controller") === r ? "selected" : ""}>${r}</option>`).join("");

  df.drawer(
    "customAgentDrawer",
    isEdit ? `编辑个性化 Agent · ${existing.role_id}` : "新建个性化 Agent",
    `${presetBtns}
     <div class="form-grid-2">
       <label class="df-field">角色标识 (role_id)<input id="caRoleId" type="text" value="${df.esc(existing?.role_id || "")}" ${isEdit ? "disabled" : ""} placeholder="如 salary_insight" /></label>
       <label class="df-field">简称（2-4字）<input id="caShort" type="text" value="${df.esc(existing?.short_label || "")}" placeholder="如 洞察" /></label>
       <label class="df-field wide">显示名称<input id="caName" type="text" value="${df.esc(existing?.name || "")}" placeholder="如 薪资与技能洞察 Agent" /></label>
       <label class="df-field">工具权限档位<select id="caToolProfile">${tpOpts}</select></label>
       <label class="df-field">触发时机<select id="caHookStage">${hkOpts}</select></label>
       <label class="df-field">执行模式<select id="caExecMode"><option value="llm" ${(existing?.execution_mode || "llm") === "llm" ? "selected" : ""}>LLM ReAct 工具循环</option><option value="local" ${existing?.execution_mode === "local" ? "selected" : ""}>本地确定性（零 LLM）</option></select></label>
       <label class="df-field">默认继承模型渠道<select id="caInherit">${inheritOpts}</select></label>
       <label class="df-field wide">职责简介<input id="caDesc" type="text" value="${df.esc(existing?.description || "")}" placeholder="简述用途与边界" /></label>
       <label class="df-field wide">系统提示词 (system_prompt.md)<textarea id="caPrompt" rows="6" class="mono-area" placeholder="定义 Agent 目标、工具使用规则与输出格式...">${df.esc(promptText)}</textarea></label>
     </div>
     <div class="row-gap">
       <button type="button" class="btn sm primary" data-click="submitCustomAgent" ${df.args(isEdit)}>${isEdit ? "保存修改（提示词生成新版）" : "创建个性化 Agent"}</button>
       <button type="button" class="btn sm" data-click="closeCustomAgent">取消</button>
     </div>`,
    "min(560px, 95vw)"
  );
}

async function submitCustomAgent(isEdit) {
  const role_id = (df.el("caRoleId")?.value || "").trim().toLowerCase();
  const payload = {
    role_id,
    name: (df.el("caName")?.value || "").trim(),
    short_label: (df.el("caShort")?.value || "").trim(),
    description: (df.el("caDesc")?.value || "").trim(),
    tool_profile: df.el("caToolProfile")?.value || "readonly_data",
    hook_stage: df.el("caHookStage")?.value || "manual",
    execution_mode: df.el("caExecMode")?.value || "llm",
    inherit_llm_from: df.el("caInherit")?.value || "controller",
    system_prompt: (df.el("caPrompt")?.value || "").trim(),
  };
  if (!role_id || !payload.name) return df.toast("请填写 role_id 与显示名称", true);
  try {
    if (isEdit) {
      await df.api(`/api/agent/custom/${encodeURIComponent(role_id)}/update`, { method: "POST", body: JSON.stringify(payload) });
      df.toast(`已更新个性化 Agent：${payload.name}`);
    } else {
      await df.api("/api/agent/custom", { method: "POST", body: JSON.stringify(payload) });
      df.toast(`已创建个性化 Agent：${payload.name}`);
    }
    df.el("customAgentDrawer")?.close();
    await refreshAll();
  } catch (err) {
    df.toast("保存失败：" + err.message, true);
  }
}

async function toggleCustomAgent(roleId, enabled) {
  try {
    await df.api(`/api/agent/custom/${encodeURIComponent(roleId)}/update`, { method: "POST", body: JSON.stringify({ enabled }) });
    await refreshAll();
  } catch (err) {
    df.toast("切换失败：" + err.message, true);
  }
}

async function deleteCustomAgent(roleId) {
  if (!(await df.confirm("删除个性化 Agent", `确定删除自定义 Agent「${roleId}」及其提示词目录？`, "删除"))) return;
  try {
    await df.api(`/api/agent/custom/${encodeURIComponent(roleId)}/delete`, { method: "POST", body: "{}" });
    delete ROLE_NAMES[roleId];
    delete ROLE_SHORT[roleId];
    df.toast(`已删除 ${roleId}`);
    await refreshAll();
  } catch (err) {
    df.toast("删除失败：" + err.message, true);
  }
}

async function dispatchCustomAgentShortcut(roleId) {
  switchView("workbench");
  await createNewAgentSession();
  selectedWbOrchId = "orch_custom_agent";
  activeTaskKind = "custom";
  renderWorkbenchOrchSelector();
  renderTaskFields();
  const sel = df.el("wb_role_id");
  if (sel) sel.value = roleId;
  renderExpectedFlow();
}

function renderPromptEditor() {
  const sel = df.el("promptRoleSelect");
  const cur = sel.value || "controller";
  if (!sel.options.length) {
    Object.keys(promptsCache).forEach((r) => {
      const opt = document.createElement("option");
      opt.value = r; opt.textContent = ROLE_NAMES[r] || r; sel.appendChild(opt);
    });
  }
  sel.value = cur;
  const p = promptsCache[cur];
  if (!p) return;
  df.el("promptMeta").textContent = `生效 ${p.version} · 共 ${(p.versions || []).length} 版`;
  df.el("promptEditor").value = p.content || "";
}
async function savePrompt() {
  try {
    await df.api("/api/agent/prompts", {
      method: "POST",
      body: JSON.stringify({ role: df.el("promptRoleSelect").value, content: df.el("promptEditor").value, note: df.el("promptNote").value, actor_role: "designer", enable: true }),
    });
    df.toast("已启用新提示词版本（在途工单不受影响）");
    await refreshAll();
  } catch (err) { df.toast("保存提示词失败：" + err.message, true); }
}

function setTplPage(p) { tplPage = p; renderTemplates(true); }
async function renderTemplates(useCache = false) {
  const sel = df.el("templateRoleSelect");
  if (!sel.options.length) {
    ["probe", "js_reverse", "build", "schedule", "execute", "clean", "inspect", "repair", "template_curator"].forEach((r) => {
      const opt = document.createElement("option");
      opt.value = r; opt.textContent = ROLE_NAMES[r] || r; sel.appendChild(opt);
    });
  }
  const role = sel.value || "probe";
  if (!useCache || tplCache.role !== role) {
    const data = await df.api(`/api/agent/templates?role=${encodeURIComponent(role)}`);
    tplCache = {
      role,
      items: [
        ...(data.basic || []).map((t) => ({ ...t, kind: "basic" })),
        ...(data.composite || []).map((t) => ({ ...t, kind: "composite" })),
      ],
    };
  }
  const kind = df.el("templateKindFilter")?.value || "";
  const q = (df.el("templateSearchInput")?.value || "").trim().toLowerCase();
  const filtered = tplCache.items.filter((t) => {
    if (kind && t.kind !== kind) return false;
    const summary = (t.versions?.[t.versions.length - 1] || {}).summary || "";
    if (q && !`${t.name} ${summary}`.toLowerCase().includes(q)) return false;
    return true;
  });
  const tplPageSize = calcTablePageSize("templatesTableBody", 42, 5, "tpl");
  const totalPages = Math.max(1, Math.ceil(filtered.length / tplPageSize));
  tplPage = Math.max(1, Math.min(tplPage, totalPages));
  const slice = filtered.slice((tplPage - 1) * tplPageSize, tplPage * tplPageSize);

  df.el("templatesTableBody").innerHTML = slice.length
    ? slice
        .map((t) => {
          const sum = (t.versions?.[t.versions.length - 1] || {}).summary || "—";
          return `<tr>
            <td><strong>${df.esc(t.name)}</strong></td>
            <td>${df.tag(t.kind, t.kind === "composite" ? "blue" : "")}</td>
            <td><code class="df-id">${df.esc(t.latest_version)}</code></td>
            <td class="muted-xs">${df.esc(sum)}</td>
            <td>${df.status("单测通过", "green")}</td>
          </tr>`;
        })
        .join("")
    : `<tr><td colspan="5">${df.empty("无匹配模板", "调整角色或搜索关键词。", "layers")}</td></tr>`;
  df.el("templatesPager").innerHTML = df.pager(filtered.length, tplPage, tplPageSize, "setTplPage", "个模板");
}

function initAdaptivePaginationObservers() {
  if (typeof ResizeObserver === "undefined") return;
  const observe = (el, key, computeFn, onChange, debounceMs = 0) => {
    if (!el) return;
    let rafId = 0;
    let timer = null;
    new ResizeObserver(() => {
      if (el.clientHeight < 100) return;
      if (rafId) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(() => {
        rafId = 0;
        const prev = adaptivePageSizes[key];
        const next = computeFn();
        if (next !== prev) {
          if (debounceMs > 0) {
            clearTimeout(timer);
            timer = setTimeout(onChange, debounceMs);
          } else {
            onChange();
          }
        }
      });
    }).observe(el);
  };
  observe(df.el("nodesTableBody")?.closest(".df-table-wrap"), "nodes", () => calcTablePageSize("nodesTableBody", 50, 5, "nodes"), () => { if (stateCache) renderNodes(); });
  observe(df.el("domainList"), "pipe", () => getPipePageSize(Math.max(1, df.el("domainList")?.querySelectorAll(".pipe-group:not(.folded)").length || 1)), () => { if (stateCache) renderPipelines(stateCache); });
  observe(df.el("batchList"), "insBatch", () => calcListPageSize("batchList", ".batch-item", 74, 5, "insBatch"), () => loadBatchesPage(insBatchPage), 140);
  observe(df.el("insRecordsBody")?.closest(".df-table-wrap"), "insRec", () => calcTablePageSize("insRecordsBody", 34, 6, "insRec"), () => { if (selectedBatchId) loadBatchRecordsPage(insRecPage); }, 140);
  observe(df.el("wbSessionList"), "wbSess", () => calcListPageSize("wbSessionList", ".wb-sess-item", 56, 4, "wbSess"), () => renderSessions(sessionsCache));
  observe(df.el("orchList"), "orch", () => calcListPageSize("orchList", ".orch-item", 62, 5, "orch"), () => renderOrchList());
  observe(df.el("schedulesTableBody")?.closest(".df-table-wrap"), "sch", () => calcTablePageSize("schedulesTableBody", 46, 5, "sch"), () => renderSchedules());
  observe(df.el("historyTableBody")?.closest(".df-table-wrap"), "hist", () => calcTablePageSize("historyTableBody", 39, 6, "hist"), () => loadHistoryPage(histPage), 140);
  observe(df.el("customAgentsTableBody")?.closest(".df-table-wrap"), "custom", () => calcTablePageSize("customAgentsTableBody", 46, 5, "custom"), () => renderCustomAgents());
  observe(df.el("templatesTableBody")?.closest(".df-table-wrap"), "tpl", () => calcTablePageSize("templatesTableBody", 42, 5, "tpl"), () => renderTemplates(true));
}


// Only explicitly registered functions can run. Attribute values are JSON data.
const consoleActions = {
  addOrchPromptField,
  addOrchStepFromSelect,
  applyCustomPreset,
  approveCandidate,
  attachLocalBrowser,
  cancelAllPipelineRuns,
  cancelDomainRun,
  cloneCurrentOrch,
  closeWorkbenchComposerModal,
  createNewAgentSession,
  debounceHist,
  debounceInsRecords,
  deleteCurrentAgentSessionNow,
  deleteCurrentOrch,
  deleteCustomAgent,
  deleteNode,
  deleteSchedule,
  dispatchCustomAgentShortcut,
  focusTicket,
  initiateRevision,
  loadAggDrawerPage,
  loadBatchDetail,
  loadBatchRecordsPage,
  loadBatchesPage,
  loadHistoryPage,
  loadProvenance,
  moveOrchPromptField,
  moveOrchStep,
  openAggDrawer,
  openBatchInInspector,
  openChainNodeDrawer,
  openCustomAgentDrawer,
  openHandoffFilesModal,
  openImportNodeDrawer,
  openNewOrchDrawer,
  openNewScheduleDrawer,
  openPipeDrawer,
  openSession,
  openWorkbenchComposerModal,
  previewTarget,
  refreshAll,
  reconnectDb,
  refreshDbStatus,
  reloadSingbox,
  removeOrchPromptField,
  removeOrchStep,
  renderPromptEditor,
  replayBatch,
  resetCurrentOrch,
  runCurrentOrch,
  runDomainPipelines,
  runSourceNow,
  saveCurrentOrch,
  savePrompt,
  saveSourcePaginationConfig,
  selectOrch,
  selectOrchStep,
  setCustomAgentPage,
  setLlmPage,
  setNodePage,
  setOrchPage,
  setPipeMode,
  setPipePage,
  setSchPage,
  setTplPage,
  setWbSessionPage,
  submitChainNode,
  submitCloneOrch,
  submitCustomAgent,
  submitImportNodes,
  submitNewOrch,
  submitNewSchedule,
  submitRevision,
  switchInsTab,
  switchOrchTab,
  switchProvTab,
  switchSourceVersion,
  switchSvcTab,
  switchView,
  previewLocalToPg,
  testPgConnection,
  toggleCustomAgent,
  toggleNode,
  toggleOrchStep,
  togglePipeAttention,
  togglePipeGroup,
  toggleSchedule,
  triggerCurateFromSession,
  triggerReprobeFromSession,
};

const elementActions = {
  setPipeModeFromInput(el) { setPipeMode(el.value); },
  resetBatches() { insBatchPage = 1; loadBatchesPage(); },
  resetRecords() { insRecPage = 1; loadBatchRecordsPage(); },
  resetOrchList() { orchPage = 1; renderOrchList(); },
  setOrchName(el) { if (orchDraft) { orchDraft.name = el.value; markOrchDirty(); } },
  setOrchDescription(el) { if (orchDraft) { orchDraft.description = el.value; markOrchDirty(); } },
  setOrchEnabled(el) { if (orchDraft) { orchDraft.enabled = el.checked; markOrchDirty(); } },
  resetNodes() { nodePage = 1; renderNodes(); },
  copyCompose(el) { df.copy('docker compose up -d postgres', el); },
  resetHistory() { histPage = 1; loadHistoryPage(); },
  resetCustomAgents() { customAgentPage = 1; renderCustomAgents(); },
  resetTemplates() { tplPage = 1; renderTemplates(); },
  manageOrch() { closeWorkbenchComposerModal(); switchView('orchestrations'); },
  onWorkbenchOrchChangeFromInput(el) { onWorkbenchOrchChange(el.value); },
  dismissToast(el) { try { el.parentElement.hidePopover() } catch { el.parentElement.classList.remove('fallback-open'); } },
  toggleDomainVisibleFromInput(el, args) { toggleDomainVisible(args[0], el.checked); },
  togglePipeSourceFromInput(el, args) { togglePipeSource(args[0], args[1], el.checked); },
  togglePipeSelectAllFromInput(el, args) { togglePipeSelectAll(args[0], el.checked); },
  runDrawerSource(el, args) { df.el('pipeDrawer').close(); runSourceNow(args[0]); },
  inspectDrawerBatch(el, args) { df.el('pipeDrawer').close(); openBatchInInspector(args[0]); },
  reviseDrawerSource(el, args) { df.el('pipeDrawer').close(); initiateRevision(args[0], args[1]); },
  searchAggregate(el, args, event) { if (event.key === 'Enter') { aggState.q = el.value.trim(); loadAggDrawerPage(1); } },
  closeRevision(el) { df.el('revDrawer').close(); },
  updateFlowWithChips(el, args) { if (args[0] === 'wb') { renderExpectedFlow(); renderWorkbenchOrchStepChips(); } },
  updateFlow(el, args) { if (args[0] === 'wb') renderExpectedFlow(); },
  copyText(el, args) { df.copy(args[0], el); },
  ignoreStepClick(el, args, event) { event.stopPropagation(); },
  setStepEnabled(el) { updateDraftStepField('enabled', el.checked); },
  setStepRole(el) { updateDraftStepField('role', el.value); },
  setStepLabel(el) { updateDraftStepField('label', el.value); },
  setStepCondition(el) { updateDraftStepField('condition', el.value); },
  setStepOnFailure(el) { updateDraftStepField('on_failure', el.value); },
  setStepPurpose(el) { updateDraftStepField('purpose', el.value); },
  setPromptKey(el, args) { updateOrchPromptField(args[0], 'key', el.value.trim().toLowerCase()); },
  setPromptType(el, args) { updateOrchPromptField(args[0], 'type', el.value); },
  setPromptLabel(el, args) { updateOrchPromptField(args[0], 'label', el.value); },
  setPromptPlaceholder(el, args) { updateOrchPromptField(args[0], 'placeholder', el.value); },
  setPromptRequired(el, args) { updateOrchPromptField(args[0], 'required', el.checked); },
  setPromptWide(el, args) { updateOrchPromptField(args[0], 'wide', el.checked); },
  setSubmitLabel(el) { orchDraft.prompt_template.submit_label = el.value; markOrchDirty(true); },
  setPromptHint(el) { orchDraft.prompt_template.hint = el.value; markOrchDirty(true); },
  dailyCron(el) { df.el('drSchCron').value = '0 9 * * *'; },
  weekdayCron(el) { df.el('drSchCron').value = '0 9 * * 1-5'; },
  sixHourCron(el) { df.el('drSchCron').value = '0 */6 * * *'; },
  closeCustomAgent(el) { df.el('customAgentDrawer').close(); },
  closeDrawer(el) { el.closest("dialog").close(); },
  downloadSource(el, [sid, version]) {
    const url = `/api/sources/${encodeURIComponent(sid)}/export?version=${encodeURIComponent(version)}`;
    df.download(url, `${sid}_${version}.zip`).catch((e) => df.toast(e.message, true));
  },
};

for (const type of ["click", "input", "change", "keydown"]) {
  document.addEventListener(type, (event) => {
    const attr = "data-" + type;
    const el = event.target.closest("[" + attr + "]");
    if (!el || el.disabled) return;
    const key = el.getAttribute(attr);
    const args = JSON.parse(el.dataset.args || "[]");
    if (Object.hasOwn(consoleActions, key)) consoleActions[key](...args);
    else if (Object.hasOwn(elementActions, key)) elementActions[key](el, args, event);
  });
}

/* ---------------- Boot ---------------- */
df.initTheme();
initAdaptivePaginationObservers();
renderTaskFields();
refreshAll();
