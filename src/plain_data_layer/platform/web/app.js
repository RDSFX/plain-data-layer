let stateCache = null;
let promptsCache = {};
let llmCache = null;
let selectedBatch = null;
let selectedSession = null;
let currentSessionDetail = null;
let selectedTicketId = "";
let activeTaskKind = "onboard";
let activeEventSource = null;
let sseRefreshTimer = null;

const VIEW_META = {
  pipelines: ["流水线", "双端统一流程包 · 告警不自动唤起 Agent"],
  inspector: ["体检与溯源", "从异常字段穿透至原始响应与请求尝试 · 人工发起修正"],
  workbench: ["Agent 协作台", "实时 SSE 同步派单、decision / basis 与本地无痕 Chrome 接入"],
  config: ["配置与模板", "模型渠道（7 核心 + 可选 JS 逆向）、设计者提示词治理与专职模板库"],
  nodes: ["节点管理", "云端真实有头 Google Chrome CDP、本地无痕接入与 sing-box 链式代理"],
};

const ROLE_NAMES = {
  controller: "主控 controller",
  probe: "站点探测 probe",
  js_reverse: "JS 逆向 js_reverse",
  build: "采集开发 build",
  schedule: "串并决策 schedule",
  execute: "采集实施 execute",
  clean: "清洗处理 clean",
  inspect: "数据体检 inspect",
};

const ROLE_SHORT = {
  controller: "主控",
  probe: "探测",
  js_reverse: "逆向",
  build: "开发",
  schedule: "调度",
  execute: "实施",
  clean: "清洗",
  inspect: "体检",
};

const STAGE_ROLES = [
  ["controller", "主控"],
  ["probe", "站点探测"],
  ["js_reverse", "JS 逆向"],
  ["build", "采集开发"],
  ["schedule", "串并决策"],
  ["clean", "清洗规范"],
  ["execute", "采集实施"],
  ["inspect", "数据体检"],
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
  const pipeBar = document.getElementById("pipePolicyBar");
  const descEl = document.getElementById("viewDesc");
  if (pipeBar) pipeBar.classList.toggle("hidden", view !== "pipelines");
  if (descEl) descEl.classList.toggle("hidden", view === "pipelines");
  if (view === "workbench" && !selectedSession) {
    initWorkbenchSession();
  }
}

document.querySelectorAll(".nav-item").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.view)));
document.querySelectorAll("#view-config .subtab").forEach((btn) => {
  btn.addEventListener("click", () => {
    const target = btn.dataset.subtab;
    document.querySelectorAll("#view-config .subtab").forEach((x) => x.classList.toggle("active", x.dataset.subtab === target));
    document.querySelectorAll("#view-config .subtab-panel").forEach((p) => p.classList.toggle("active", p.id === `subtab-${target}`));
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

    const topSb = document.getElementById("topSingboxBadge");
    const sb = st.singbox || {};
    topSb.className = "pill " + (sb.running ? "pill-ok" : (sb.binary ? "pill-accent" : "pill-warn"));
    topSb.textContent = sb.running ? `sing-box 运行 (${(sb.active_ports || []).length}口)` : (sb.binary ? "sing-box 就绪" : "无 sing-box");

    renderPipelineMetrics(st);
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

/* ---------------- Pipelines (data-flow #pipelines architecture) ---------------- */
const PIPE_VIEW_KEY = "pdl-pipeline-view-v1";
const PIPE_PAGE_SIZE = 8;
const pipeState = {
  mode: "serial",
  attentionOnly: false,
  selectedByDomain: {},
  pages: {},
  hiddenDomains: new Set(),
  foldedDomains: new Set(),
  domainOrder: [],
  runningSources: new Set(),
  batchProgress: {}, // domain -> { total, completed, cancelled }
};

function restorePipeView() {
  try {
    const saved = JSON.parse(localStorage.getItem(PIPE_VIEW_KEY) || "null");
    if (Array.isArray(saved?.order)) pipeState.domainOrder = saved.order.filter((x) => typeof x === "string");
    for (const id of saved?.hidden || []) if (typeof id === "string") pipeState.hiddenDomains.add(id);
    for (const id of saved?.folded || []) if (typeof id === "string") pipeState.foldedDomains.add(id);
  } catch {}
}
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
restorePipeView();

function dfIcon(name, small = false) {
  return `<svg class="ico${small ? " mini" : ""}" aria-hidden="true"><use href="#df-${name}"/></svg>`;
}
function dfNum(n) {
  return n == null ? "—" : Number(n).toLocaleString("en-US");
}
function dfDuration(ms) {
  if (ms == null) return "—";
  if (ms < 60000) return (ms / 1000).toFixed(1) + " 秒";
  return Math.floor(ms / 60000) + " 分 " + Math.floor((ms / 1000) % 60) + " 秒";
}
function formatPipeTime(iso, compact = false) {
  if (!iso) return "—";
  const stamp = String(iso).replace("T", " ").replace("Z", "");
  return compact ? stamp.slice(5, 16) : stamp.slice(0, 19);
}

function sourceMetrics(s) {
  const b = s.latest_batch || s.active_batch || null;
  const qs = b?.quality_summary || {};
  const exitCode = b ? b.exit_code : null;
  const recCount = qs.unique_records ?? qs.clean_records ?? null;
  const durMs = b?.duration_ms ?? null;
  const evalAt = b?.finished_at || b?.started_at || null;
  const running = pipeState.runningSources.has(s.source_id);
  return { batch: b, qs, exitCode, recCount, durMs, evalAt, running };
}

function needsAttention(s) {
  const { exitCode } = sourceMetrics(s);
  return exitCode === 2 || exitCode === 3;
}

function orderedDomains(st) {
  const domains = st?.domains || [];
  const remaining = new Map(domains.map((d) => [d.domain, d]));
  const out = [];
  for (const id of pipeState.domainOrder) {
    if (remaining.has(id)) {
      out.push(remaining.get(id));
      remaining.delete(id);
    }
  }
  return out.concat([...remaining.values()]);
}

function getPipeSelectedSet(domain) {
  if (!pipeState.selectedByDomain[domain]) pipeState.selectedByDomain[domain] = new Set();
  return pipeState.selectedByDomain[domain];
}

function setPipeMode(mode) {
  pipeState.mode = mode === "concurrent" ? "concurrent" : "serial";
  const sel = document.getElementById("pipeMode");
  if (sel) sel.value = pipeState.mode;
  document.getElementById("modeSerialBtn")?.classList.toggle("active", pipeState.mode === "serial");
  document.getElementById("modeConcBtn")?.classList.toggle("active", pipeState.mode === "concurrent");
  const inp = document.getElementById("maxWorkersInput");
  const grp = document.getElementById("concGroup");
  if (inp) inp.disabled = pipeState.mode !== "concurrent";
  if (grp) grp.classList.toggle("disabled", pipeState.mode !== "concurrent");
}

function updateTopRunningStatus() {
  const activeCnt = pipeState.runningSources.size + Object.keys(stateCache?.in_flight || {}).length;
  const pill = document.getElementById("globalStatusPill");
  const stopBtn = document.getElementById("stopAllBtn");
  if (pill) {
    if (activeCnt > 0) {
      pill.className = "pill pill-accent";
      pill.innerHTML = `<span class="dot pulse"></span>运行中 (${activeCnt})`;
    } else {
      pill.className = "pill pill-ok";
      pill.innerHTML = '<span class="dot"></span>空闲';
    }
  }
  if (stopBtn) stopBtn.disabled = activeCnt === 0;
}

function renderPipelineMetrics(st) {
  const el = document.getElementById("pipelineMetrics");
  if (!el || !st) return;
  const allSources = (st.domains || []).flatMap((d) => d.sources || []);
  const released = allSources.filter((s) => !!s.active_batch_id).length;
  const totalRecords = allSources.reduce((sum, s) => sum + (sourceMetrics(s).recCount || 0), 0);
  const runningCnt = pipeState.runningSources.size + Object.keys(st.in_flight || {}).length;
  const okCnt = allSources.filter((s) => sourceMetrics(s).exitCode === 0).length;
  const attnCnt = allSources.filter(needsAttention).length;
  updateTopRunningStatus();

  el.innerHTML = `
    <div class="df-metric">
      <span>${dfIcon("db")}数据源</span>
      <strong>${allSources.length}<em>${released} 已放行</em></strong>
    </div>
    <div class="df-metric">
      <span>${dfIcon("layers")}记录总数</span>
      <strong>${dfNum(totalRecords)}</strong>
    </div>
    <div class="df-metric">
      <span>${dfIcon("pulse")}运行中</span>
      <strong>${runningCnt}</strong>
    </div>
    <div class="df-metric">
      <span>${dfIcon("ok")}体检正常</span>
      <strong class="green">${okCnt}</strong>
    </div>
    <button type="button" id="attentionMetric" class="df-metric" aria-pressed="${pipeState.attentionOnly}" onclick="togglePipeAttention()">
      <span>${dfIcon("warn")}需关注</span>
      <strong class="amber">${attnCnt}${dfIcon("up", true)}</strong>
    </button>
  `;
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
  const chooser = document.getElementById("pipeChooser");
  if (!chooser) return;
  chooser.hidden = pipeState.attentionOnly || !list.length;
  if (chooser.hidden) return;
  const choices = document.getElementById("pipeChoices");
  const showAll = document.getElementById("pipeShowAll");
  const visible = list.filter((d) => !pipeState.hiddenDomains.has(d.domain));
  showAll.checked = visible.length === list.length;
  showAll.indeterminate = visible.length > 0 && !showAll.checked;

  const toggleBtn = document.getElementById("pipeToggleAll");
  const allExpanded = visible.length > 0 && visible.every((d) => !pipeState.foldedDomains.has(d.domain));
  toggleBtn.disabled = !visible.length;
  toggleBtn.setAttribute("aria-expanded", String(allExpanded));
  toggleBtn.querySelector("span").textContent = allExpanded ? "全部折叠" : "全部展开";

  choices.innerHTML = list
    .map(
      (d) => `<div class="pipe-choice">
        <label>
          <input type="checkbox" value="${esc(d.domain)}" ${pipeState.hiddenDomains.has(d.domain) ? "" : "checked"} onchange="toggleDomainVisible('${esc(d.domain)}', this.checked)" />
          <span>${esc(d.name)}</span>
          <span class="df-count" title="渠道数">${(d.sources || []).length}</span>
        </label>
        <button type="button" class="pipe-grip" id="sort-domain-${esc(d.domain)}" data-domain="${esc(d.domain)}" data-name="${esc(d.name)}" ${list.length < 2 ? "disabled" : ""} title="拖动或按方向键排序">
          <svg aria-hidden="true" width="12" height="16" viewBox="0 0 14 18"><path d="M4 4h.01M10 4h.01M4 9h.01M10 9h.01M4 14h.01M10 14h.01" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round"/></svg>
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

function showAllDomains(visible) {
  for (const d of stateCache?.domains || []) {
    if (visible) pipeState.hiddenDomains.delete(d.domain);
    else pipeState.hiddenDomains.add(d.domain);
  }
  savePipeView();
  if (stateCache) renderPipelines(stateCache);
}

document.getElementById("pipeShowAll")?.addEventListener("change", (e) => showAllDomains(e.target.checked));
document.getElementById("pipeToggleAll")?.addEventListener("click", (e) => {
  const shouldFold = e.currentTarget.getAttribute("aria-expanded") === "true";
  for (const d of stateCache?.domains || []) {
    if (pipeState.hiddenDomains.has(d.domain)) continue;
    if (shouldFold) pipeState.foldedDomains.add(d.domain);
    else pipeState.foldedDomains.delete(d.domain);
  }
  savePipeView();
  if (stateCache) renderPipelines(stateCache);
});

(function setupPipeDomainSort() {
  const choices = document.getElementById("pipeChoices");
  if (!choices) return;
  let drag = null;
  function move(id, to) {
    const ids = orderedDomains(stateCache).map((d) => d.domain);
    const from = ids.indexOf(id);
    if (from < 0 || to < 0 || to >= ids.length || from === to) return false;
    ids.splice(from, 1);
    ids.splice(to, 0, id);
    pipeState.domainOrder = ids;
    renderPipelines(stateCache);
    return true;
  }
  choices.addEventListener("keydown", (e) => {
    const h = e.target.closest(".pipe-grip");
    if (!h || drag) return;
    const step = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[e.key];
    if (!step) return;
    e.preventDefault();
    const id = h.dataset.domain;
    const idx = orderedDomains(stateCache).findIndex((d) => d.domain === id);
    if (move(id, idx + step)) {
      savePipeView();
      document.getElementById("sort-domain-" + id)?.focus({ preventScroll: true });
    }
  });
  choices.addEventListener("pointerdown", (e) => {
    const h = e.target.closest(".pipe-grip");
    if (!h || h.disabled || drag || e.button !== 0) return;
    const row = h.closest(".pipe-choice");
    const box = row.getBoundingClientRect();
    drag = {
      id: h.dataset.domain,
      name: h.dataset.name,
      pointer: e.pointerId,
      dx: e.clientX - box.left,
      dy: e.clientY - box.top,
      startX: e.clientX,
      startY: e.clientY,
      original: [...pipeState.domainOrder],
      slots: [...choices.children].map((el) => {
        const r = el.getBoundingClientRect();
        return { x: r.left + r.width / 2, y: r.top + r.height / 2 + choices.scrollTop };
      }),
    };
    choices.setPointerCapture(e.pointerId);
  });
  choices.addEventListener("pointermove", (e) => {
    if (!drag || drag.pointer !== e.pointerId) return;
    if (!drag.ghost) {
      if (Math.hypot(e.clientX - drag.startX, e.clientY - drag.startY) < 5) return;
      const g = (drag.ghost = document.createElement("div"));
      g.className = "pipe-drag-preview";
      g.textContent = drag.name;
      g.style.width = "160px";
      g.style.height = "36px";
      document.body.append(g);
    }
    drag.ghost.style.transform = `translate(${e.clientX - drag.dx}px,${e.clientY - drag.dy}px)`;
    let target = -1;
    let best = Infinity;
    drag.slots.forEach((slot, i) => {
      const dist = Math.hypot(e.clientX - slot.x, e.clientY + choices.scrollTop - slot.y);
      if (dist < best) { best = dist; target = i; }
    });
    if (target >= 0) move(drag.id, target);
  });
  function endDrag(cancel) {
    if (!drag) return;
    const cur = drag;
    drag = null;
    if (choices.hasPointerCapture(cur.pointer)) choices.releasePointerCapture(cur.pointer);
    cur.ghost?.remove();
    if (cancel) {
      pipeState.domainOrder = cur.original;
      renderPipelines(stateCache);
    } else {
      savePipeView();
    }
  }
  choices.addEventListener("pointerup", (e) => { if (e.pointerId === drag?.pointer) endDrag(false); });
  choices.addEventListener("pointercancel", (e) => { if (e.pointerId === drag?.pointer) endDrag(true); });
})();

function togglePipeGroup(domain) {
  if (pipeState.foldedDomains.has(domain)) pipeState.foldedDomains.delete(domain);
  else pipeState.foldedDomains.add(domain);
  savePipeView();
  if (stateCache) renderPipelines(stateCache);
}

function togglePipeSource(domain, sid, checked) {
  const set = getPipeSelectedSet(domain);
  if (checked) set.add(sid);
  else set.delete(sid);
  if (stateCache) renderPipelines(stateCache);
}

function togglePipeSelectAll(domain, checked) {
  const dom = (stateCache?.domains || []).find((d) => d.domain === domain);
  if (!dom) return;
  const set = getPipeSelectedSet(domain);
  const pool = pipeState.attentionOnly ? dom.sources.filter(needsAttention) : dom.sources;
  for (const s of pool) {
    if (checked) set.add(s.source_id);
    else set.delete(s.source_id);
  }
  renderPipelines(stateCache);
}

function setPipePage(domain, page) {
  pipeState.pages[domain] = page;
  if (stateCache) renderPipelines(stateCache);
}

function buildPipePager(domain, total, page, size) {
  if (!total) return "";
  const last = Math.max(1, Math.ceil(total / size));
  const start = (page - 1) * size + 1;
  const end = Math.min(total, page * size);
  const range = `<span>显示 ${dfNum(start)}–${dfNum(end)}，共 ${dfNum(total)} 个数据源</span>`;
  if (last === 1) return `<div class="df-pager">${range}</div>`;
  const btns = [];
  btns.push(`<button type="button" ${page <= 1 ? "disabled" : ""} onclick="setPipePage('${esc(domain)}',${page - 1})" aria-label="上一页">${dfIcon("left", true)}</button>`);
  for (let p = 1; p <= last; p++) {
    btns.push(`<button type="button" ${p === page ? 'aria-current="page"' : ""} onclick="setPipePage('${esc(domain)}',${p})">${p}</button>`);
  }
  btns.push(`<button type="button" ${page >= last ? "disabled" : ""} onclick="setPipePage('${esc(domain)}',${page + 1})" aria-label="下一页">${dfIcon("right", true)}</button>`);
  return `<div class="df-pager">${range}<nav class="df-pages" aria-label="分页">${btns.join("")}</nav></div>`;
}

function renderStatusChip(exitCode, running) {
  if (running) return '<span class="df-status blue">运行中</span>';
  if (exitCode === 0) return '<span class="df-status green">正常</span>';
  if (exitCode === 2) return '<span class="df-status amber">质量阻断</span>';
  if (exitCode === 3) return '<span class="df-status red">执行失败</span>';
  return '<span class="df-status">未运行</span>';
}

function renderStepIcons(exitCode, running) {
  const c0 = running ? "blue" : exitCode === 3 ? "red" : exitCode != null ? "green" : "";
  const c1 = running ? "" : exitCode === 0 ? "green" : exitCode === 2 ? "amber" : exitCode === 3 ? "red" : "";
  const c2 = running ? "" : exitCode === 0 ? "green" : exitCode === 2 ? "amber" : exitCode === 3 ? "red" : "";
  const icon2 = exitCode === 2 || exitCode === 3 ? "warn" : "ok";
  return `<span class="${c0}">${dfIcon("collect", true)}</span><i></i><span class="${c1}">${dfIcon("clean", true)}</span><i></i><span class="${c2}">${dfIcon(icon2, true)}</span>`;
}

function renderPipelines(st) {
  const pane = document.getElementById("domainList");
  if (!pane || !st) return;
  const list = orderedDomains(st);
  renderPipeChooser(list);

  const overview = !pipeState.attentionOnly;
  const visibleDomains = list.filter((d) =>
    overview ? !pipeState.hiddenDomains.has(d.domain) : (d.sources || []).some(needsAttention)
  );

  if (overview && list.length && !visibleDomains.length) {
    pane.innerHTML = `<div class="df-empty">${dfIcon("layers")}<b>未选择大类</b><p>在左侧大类列表中勾选即可查看对应渠道。</p><button type="button" class="btn sm" onclick="showAllDomains(true)">显示全部大类</button></div>`;
    return;
  }
  if (!visibleDomains.length) {
    pane.innerHTML = pipeState.attentionOnly
      ? `<div class="df-empty">${dfIcon("ok")}<b>当前没有需要关注的数据源</b><p>未发现质量阻断或执行失败的渠道。</p><button type="button" class="btn sm" onclick="togglePipeAttention()">清除筛选</button></div>`
      : `<div class="df-empty">${dfIcon("db")}<b>暂无数据源</b><p>前往 Agent 协作台接入新数据源即可在流水线中查看。</p><button type="button" class="btn sm" onclick="switchView('workbench')">前往 Agent 协作台</button></div>`;
    return;
  }

  const attnBanner = pipeState.attentionOnly
    ? `<div class="df-notice attention-bar"><span>仅显示质量阻断与执行失败的数据源</span><button type="button" class="btn xs" onclick="togglePipeAttention()">清除筛选 ${dfIcon("close", true)}</button></div>`
    : "";

  const schList = st.schedules || [];
  pane.innerHTML =
    attnBanner +
    visibleDomains
      .map((d) => {
        const domId = d.domain;
        const allDomSources = d.sources || [];
        const visibleSrcs = (pipeState.attentionOnly ? allDomSources.filter(needsAttention) : allDomSources).slice();
        visibleSrcs.sort((a, b) => Number(needsAttention(b)) - Number(needsAttention(a)) || (sourceMetrics(b).recCount || 0) - (sourceMetrics(a).recCount || 0));

        const selected = getPipeSelectedSet(domId);
        for (const sid of [...selected]) {
          if (!allDomSources.some((s) => s.source_id === sid)) selected.delete(sid);
        }
        const checkedInView = visibleSrcs.filter((s) => selected.has(s.source_id)).length;
        const totalPages = Math.max(1, Math.ceil(visibleSrcs.length / PIPE_PAGE_SIZE));
        const page = Math.max(1, Math.min(pipeState.pages[domId] || 1, totalPages));
        const pageItems = visibleSrcs.slice((page - 1) * PIPE_PAGE_SIZE, page * PIPE_PAGE_SIZE);

        const releasedRecords = allDomSources.reduce((acc, s) => {
          const ab = s.active_batch;
          return acc + (ab?.quality_summary?.unique_records || 0);
        }, 0);
        const domSchedules = schList.filter((sc) => allDomSources.some((s) => s.source_id === sc.source_id)).length;
        const prog = pipeState.batchProgress[domId];
        const busy = Boolean(prog);
        const folded = overview && pipeState.foldedDomains.has(domId);

        const rowsHtml = pageItems
          .map((s) => {
            const sid = s.source_id;
            const m = sourceMetrics(s);
            const attn = needsAttention(s);
            const mono = (s.name || sid || "?").slice(0, 1).toUpperCase();
            const isChecked = selected.has(sid);
            const openAttr = `onclick="openPipeDrawer('${esc(domId)}','${esc(sid)}')"`;
            const inspectBtn = m.batch
              ? `<button type="button" onclick="openBatchInInspector('${esc(m.batch.run_id)}')">体检</button>`
              : "";
            const subNote = m.running
              ? '<small class="pipe-sub-note running">正在执行采集、清洗与体检...</small>'
              : attn && (m.qs.reasons || []).length
              ? `<small class="pipe-sub-note err">${esc(m.qs.reasons[0])}</small>`
              : "";
            return `<tr class="${attn ? "alert-row" : ""}">
              <td><label class="df-pick"><input type="checkbox" id="sel-${esc(sid)}" aria-label="选择 ${esc(sid)}" ${busy ? "disabled" : ""} ${isChecked ? "checked" : ""} onchange="togglePipeSource('${esc(domId)}','${esc(sid)}',this.checked)" /></label></td>
              <td>
                <button type="button" class="pipe-name" ${openAttr}>
                  <b>${esc(mono)}</b>
                  <span>
                    <span class="pipe-name-top">${esc(s.name || sid)}<span class="pipe-ver-tag">${esc(s.active_version || "v1")}</span></span>
                    <code class="df-id">${esc(sid)}</code>
                  </span>
                </button>
                ${subNote}
              </td>
              <td class="num">${m.recCount == null ? "—" : dfNum(m.recCount)}</td>
              <td><button type="button" class="df-status-btn" ${openAttr}>${renderStatusChip(m.exitCode, m.running)}</button></td>
              <td><button type="button" class="pipe-steps" aria-label="查看流水线阶段" ${openAttr}>${renderStepIcons(m.exitCode, m.running)}</button></td>
              <td class="num">${dfDuration(m.durMs)}</td>
              <td>${esc(formatPipeTime(m.evalAt, true))}</td>
              <td>
                <div class="pipe-tools">
                  <button type="button" class="blue" id="runbtn-${esc(sid)}" aria-label="单跑 ${esc(sid)}" ${busy || m.running ? "disabled" : ""} onclick="runSourceNow('${esc(sid)}')" title="单跑采集">${dfIcon("play", true)}</button>
                  ${inspectBtn}
                  <button type="button" aria-label="更多 ${esc(sid)}" ${openAttr} title="查看详情 / 切换版本 / 导出">${dfIcon("more", true)}</button>
                </div>
              </td>
            </tr>`;
          })
          .join("");

        const titleHtml = overview
          ? `<button type="button" class="pipe-fold" id="fold-${esc(domId)}" aria-expanded="${!folded}" onclick="togglePipeGroup('${esc(domId)}')">${dfIcon("down", true)}${esc(d.name)}<span class="df-count">${visibleSrcs.length} 个渠道</span></button>`
          : esc(d.name);

        const progBar = prog
          ? `<div class="df-notice"><span>执行中 · ${prog.completed}/${prog.total}（${pipeState.mode === "concurrent" ? "并发" : "串行"}）</span><div class="row-gap"><progress max="${prog.total || 1}" value="${prog.completed}"></progress><button type="button" class="btn xs danger" onclick="cancelDomainRun('${esc(domId)}')">停止本大类</button></div></div>`
          : "";

        return `<section class="pipe-group${folded ? " folded" : ""}">
          <div class="df-line pipe-head">
            <div class="df-actions">
              <h3>${titleHtml}</h3>
              <small>${dfNum(releasedRecords)} 条已放行 · ${domSchedules} 个定时</small>
              <button type="button" class="df-link-btn" onclick="openAggDialog('${esc(domId)}')">聚合看板 ${dfIcon("up", true)}</button>
            </div>
            <div class="df-actions pipe-run">
              <button type="button" class="btn sm" onclick="openScheduleDialog('${esc(domId)}')">${dfIcon("cal", true)}定时任务</button>
              <div class="df-inline split">
                <button type="button" class="btn sm primary" ${busy || !visibleSrcs.length ? "disabled" : ""} onclick="runDomainPipelines('${esc(domId)}')">${dfIcon("play", true)}执行${checkedInView ? "已选" : pipeState.attentionOnly ? "筛选" : "全部"} (${checkedInView || visibleSrcs.length})</button>
                <button type="button" class="btn sm primary" aria-label="大类操作" popovertarget="extra-${esc(domId)}">${dfIcon("down", true)}</button>
              </div>
              <div popover id="extra-${esc(domId)}" class="pipe-options" onclick="if(event.target.closest('button'))this.hidePopover()">
                <h3>${esc(d.name)} (${esc(domId)})</h3>
                <small class="muted-xs">仅已通过验收放行的批次纳入聚合，单跑不自动触发 Agent。</small>
                <button type="button" class="btn sm" onclick="openAggDialog('${esc(domId)}')">查看聚合维度分布</button>
                <button type="button" class="btn sm" onclick="openScheduleDialog('${esc(domId)}')">管理本大类定时任务</button>
              </div>
            </div>
          </div>
          ${progBar}
          <div class="df-table">
            <table class="pipe-table" aria-label="${esc(d.name)}渠道">
              <thead>
                <tr>
                  <th><label class="df-pick"><input type="checkbox" id="all-${esc(domId)}" aria-label="全选 ${esc(d.name)}" ${busy || !visibleSrcs.length ? "disabled" : ""} ${checkedInView && checkedInView === visibleSrcs.length ? "checked" : ""} data-part="${checkedInView > 0 && checkedInView < visibleSrcs.length}" onchange="togglePipeSelectAll('${esc(domId)}',this.checked)" /></label></th>
                  <th>数据源</th>
                  <th class="num">记录数</th>
                  <th>体检</th>
                  <th>流水线阶段</th>
                  <th class="num">采集耗时</th>
                  <th>体检时间</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>${rowsHtml}</tbody>
            </table>
          </div>
          ${buildPipePager(domId, visibleSrcs.length, page, PIPE_PAGE_SIZE)}
        </section>`;
      })
      .join("");

  pane.querySelectorAll('[data-part="true"]').forEach((el) => { el.indeterminate = true; });
}

async function openBatchInInspector(runId) {
  await loadBatchDetail(runId);
  switchView("inspector");
}

function openPipeDrawer(domain, sid) {
  const dom = (stateCache?.domains || []).find((d) => d.domain === domain);
  const s = dom?.sources?.find((x) => x.source_id === sid);
  if (!s) return;
  const m = sourceMetrics(s);
  const vers = Object.keys(s.versions || {});
  const verOpts = vers
    .map((v) => `<option value="${esc(v)}" ${v === s.active_version ? "selected" : ""}>${esc(v)}</option>`)
    .join("");
  const s0 = m.batch ? (m.exitCode === 3 ? "fail" : "ok") : "";
  const s1 = m.batch ? (m.exitCode === 0 ? "ok" : m.exitCode === 2 ? "warn" : "fail") : "";
  const s2 = m.batch ? (m.exitCode === 0 ? "ok" : m.exitCode === 2 ? "warn" : "fail") : "";
  const reasonsHtml = (m.qs.reasons || [])
    .map((r) => `<div class="df-alert warn">${esc(r)}</div>`)
    .join("");

  document.getElementById("pipeDrawerTitle").textContent = s.name || sid;
  document.getElementById("pipeDrawerBody").innerHTML = `
    <div class="row-gap">
      <code class="df-id">${esc(sid)}</code>
      ${renderStatusChip(m.exitCode, m.running)}
      ${m.batch?.gate_decision ? `<span class="pill ${m.batch.gate_decision === "allow" ? "pill-ok" : "pill-warn"}">门禁：${esc(m.batch.gate_decision)}</span>` : ""}
    </div>
    ${reasonsHtml}
    <div class="drawer-kv"><small>数据大类</small><span>${esc(dom.name)} (${esc(domain)})</span></div>
    <div class="drawer-kv"><small>入口 URL</small><span style="font-size:12px;">${esc(s.url || "—")}</span></div>
    <div class="drawer-kv"><small>流程版本切换</small>
      <span class="row-gap" style="justify-content:flex-end;">
        <select id="ver-${esc(sid)}" style="min-height:28px;padding:2px 8px;font-size:12px;">${verOpts}</select>
        <button type="button" class="btn xs" onclick="switchSourceVersion('${esc(sid)}')">切换</button>
      </span>
    </div>
    <div class="drawer-kv"><small>已放行批次</small><span class="df-id">${esc(s.active_batch_id || "无")}</span></div>
    <div class="drawer-kv"><small>最近记录数</small><span>${m.recCount == null ? "—" : dfNum(m.recCount)}</span></div>
    <div class="drawer-kv"><small>采集耗时</small><span>${dfDuration(m.durMs)}</span></div>
    <div class="drawer-kv"><small>最近体检时间</small><span>${esc(formatPipeTime(m.evalAt, false))}</span></div>
    <div class="drawer-kv"><small>流水线阶段</small>
      <span class="stepper">
        <span class="step-chip ${s0}">0采集</span>
        <span class="step-chip ${s1}">1清洗</span>
        <span class="step-chip ${s2}">2体检</span>
      </span>
    </div>
    <div class="row-gap" style="margin-top:6px;">
      <button type="button" class="btn sm primary" onclick="document.getElementById('pipeDrawer').close(); runSourceNow('${esc(sid)}')">${dfIcon("play", true)}单跑采集</button>
      ${m.batch ? `<button type="button" class="btn sm" onclick="document.getElementById('pipeDrawer').close(); openBatchInInspector('${esc(m.batch.run_id)}')">体检与溯源</button>` : ""}
      <a class="btn sm" href="/api/sources/${encodeURIComponent(sid)}/export?version=${encodeURIComponent(s.active_version || "v1")}" target="_blank">导出包 (.zip)</a>
      <button type="button" class="btn sm" onclick="document.getElementById('pipeDrawer').close(); openScheduleDialog('${esc(domain)}','${esc(sid)}')">定时任务</button>
      ${needsAttention(s) && m.batch ? `<button type="button" class="btn sm warn" onclick="document.getElementById('pipeDrawer').close(); initiateRevision('${esc(sid)}','${esc(m.batch.run_id)}')">交给 Agent 复核</button>` : ""}
    </div>
  `;
  const dlg = document.getElementById("pipeDrawer");
  dlg.onclick = (e) => { if (e.target === dlg) dlg.close(); };
  dlg.showModal();
}

async function openAggDialog(domain) {
  const dlg = document.getElementById("aggDialog");
  dlg.onclick = (e) => { if (e.target === dlg) dlg.close(); };
  dlg.showModal();
  await loadAggregate(domain);
}

function openScheduleDialog(domain, sourceId = "") {
  const dlg = document.getElementById("schDialog");
  const dom = (stateCache?.domains || []).find((d) => d.domain === domain);
  const defaultSid = sourceId || dom?.sources?.[0]?.source_id || "demo_jobs";
  const inp = document.getElementById("schSource");
  if (inp) inp.value = defaultSid;
  dlg.onclick = (e) => { if (e.target === dlg) dlg.close(); };
  dlg.showModal();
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

  const workers = pipeState.mode === "concurrent"
    ? Math.max(1, Math.min(8, parseInt(document.getElementById("maxWorkersInput")?.value || "3", 10) || 3))
    : 1;
  let cursor = 0;
  async function worker() {
    while (cursor < targets.length && !prog.cancelled) {
      const sid = targets[cursor++];
      pipeState.runningSources.add(sid);
      renderPipelineMetrics(stateCache);
      renderPipelines(stateCache);
      try {
        await api(`/api/sources/${encodeURIComponent(sid)}/run`, { method: "POST", body: "{}" });
      } catch (err) {
        console.error(`Run failed for ${sid}:`, err);
      } finally {
        pipeState.runningSources.delete(sid);
        prog.completed += 1;
        await refreshAll();
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(workers, targets.length) }, () => worker()));
  delete pipeState.batchProgress[domain];
  await refreshAll();
}

function cancelDomainRun(domain) {
  if (pipeState.batchProgress[domain]) pipeState.batchProgress[domain].cancelled = true;
}

function cancelAllPipelineRuns() {
  for (const dom of Object.keys(pipeState.batchProgress)) {
    pipeState.batchProgress[dom].cancelled = true;
  }
}

async function runSourceNow(sourceId) {
  pipeState.runningSources.add(sourceId);
  if (stateCache) {
    renderPipelineMetrics(stateCache);
    renderPipelines(stateCache);
  }
  try {
    const res = await api(`/api/sources/${encodeURIComponent(sourceId)}/run`, { method: "POST", body: JSON.stringify({}) });
    await refreshAll();
    selectedBatch = res;
    await loadBatchDetail(res.run_id);
    switchView("inspector");
  } catch (e) {
    alert("单跑失败：" + e.message);
  } finally {
    pipeState.runningSources.delete(sourceId);
    if (stateCache) {
      renderPipelineMetrics(stateCache);
      renderPipelines(stateCache);
    }
  }
}

async function switchSourceVersion(sourceId) {
  const ver = document.getElementById(`ver-${sourceId}`)?.value;
  if (!ver) return;
  try {
    await api(`/api/sources/${encodeURIComponent(sourceId)}/switch`, {
      method: "POST",
      body: JSON.stringify({ version: ver, note: "控制台切换版本" }),
    });
    await refreshAll();
    document.getElementById("pipeDrawer")?.close();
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

/* ---------------- Agent Workbench (data-flow Dual-Pane Style + Ticket IDs + Session CRUD + SSE) ---------------- */
const TASK_META = {
  onboard: { hint: "接入新源并完成探测 → 开发 → 调度 → 清洗 → 双端验收交付。", submit: "提交接入到主会话" },
  probe: { hint: "仅派发站点探测验证入口、分页与最小依赖，不发布流程包。", submit: "提交单独探测" },
  warn: { hint: "人工针对已有数据源发起告警或字段缺失排查。", submit: "提交复核任务" },
  follow: { hint: "在当前会话中补充信息或向主控 controller 提问。", submit: "发送追问" },
};

function renderTaskFields() {
  document.querySelectorAll("#taskTabs .subtab").forEach((b) => b.classList.toggle("active", b.dataset.kind === activeTaskKind));
  const meta = TASK_META[activeTaskKind] || TASK_META.onboard;
  document.getElementById("taskHint").textContent = meta.hint;
  document.getElementById("intakeSubmitBtn").textContent = meta.submit;
  document.getElementById("previewTargetBtn").classList.toggle("hidden", !["onboard", "probe"].includes(activeTaskKind));
  document.getElementById("targetPreview").classList.add("hidden");

  const box = document.getElementById("taskFields");
  if (activeTaskKind === "onboard" || activeTaskKind === "probe") {
    const proxyNodes = (stateCache?.nodes || []).filter((n) => n.enabled && (n.mode === "singbox" || n.mode === "chain" || n.proxy_url));
    const proxyOpts = proxyNodes
      .map((n) => `<option value="${esc(n.node_id)}">${esc(n.node_id)} (${esc(n.mode || "proxy")} · ${esc(n.proxy_url || n.endpoint || "")})</option>`)
      .join("");
    box.innerHTML = `
      <label class="task-field">入口 URL
        <input id="inUrl" type="text" value="https://apply.careers.dji.com/social-recruitment/dji/170070#/" placeholder="https://..." required />
      </label>
      <label class="task-field">数据源 ID（可选，自动识别）
        <input id="inSourceId" type="text" placeholder="例如 dji_jobs（留空自动推导）" />
      </label>
      <label class="task-field wide">探测出口节点（可选，用于地域/IP 限制站点走 sing-box 代理）
        <select id="inProxyNode">
          <option value="">云主机直连（默认）</option>
          ${proxyOpts}
        </select>
      </label>
      <label class="task-field wide">数据目标（自然语言描述）
        <textarea id="inGoal" rows="2">采集该公司全部在招职位，每个岗位一条，需要职位名、工作地点和任职要求。</textarea>
      </label>
      <label class="task-field wide">结构化样例 JSON（可选）
        <textarea id="inSample" rows="1" placeholder='{"job_id":"J01","title":"数据工程师","cities":["深圳"],"require":"掌握 Python"}'></textarea>
      </label>
      <label class="opt-in-box">
        <input id="inEnableJsReverse" type="checkbox" onchange="renderExpectedFlow()" />
        <span><strong>检测到加密密文时，派发 JS 逆向 Agent（js_reverse）</strong> 追踪解密函数与算法特征（成本较高，按需开启）</span>
      </label>
    `;
  } else if (activeTaskKind === "warn") {
    const sources = (stateCache?.domains || []).flatMap((d) => d.sources || []);
    const opts = sources.map((s) => `<option value="${esc(s.source_id)}">${esc(s.source_id)} (${esc(s.domain)})</option>`).join("");
    box.innerHTML = `
      <label class="task-field">数据源
        <select id="inWarnSource">${opts || '<option value="">暂无已注册数据源</option>'}</select>
      </label>
      <label class="task-field">关注字段（可选）
        <input id="inWarnField" type="text" placeholder="例如 require, cities" />
      </label>
      <label class="task-field wide">异常说明
        <textarea id="inNotes" rows="2" placeholder="描述需要人工复核的异常批次、字段缺失或故障现象" required></textarea>
      </label>
    `;
  } else {
    box.innerHTML = `
      <label class="task-field wide">补充说明 / 追问主控
        <textarea id="inNotes" rows="2" placeholder="输入补充上下文、修改约束，或向主控 controller 提问..." required></textarea>
      </label>
    `;
  }
  if (!currentSessionDetail?.subsession_order?.length) renderExpectedFlow();
}

document.getElementById("taskTabs").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-kind]");
  if (!btn) return;
  activeTaskKind = btn.dataset.kind;
  renderTaskFields();
});

document.getElementById("taskResetBtn").addEventListener("click", () => {
  renderTaskFields();
});

document.getElementById("newAgentSessBtn").addEventListener("click", createNewAgentSession);
document.getElementById("deleteAgentSessBtn").addEventListener("click", deleteCurrentAgentSession);
document.getElementById("stopAgentBtn").addEventListener("click", cancelCurrentAgentSession);
document.getElementById("agentSessionSelect").addEventListener("change", (e) => {
  if (e.target.value) openSession(e.target.value);
});

async function initWorkbenchSession() {
  const data = await api("/api/agent/sessions");
  const sessions = data.sessions || [];
  renderSessions(sessions);
  if (sessions.length) {
    await openSession(sessions[0].session_id);
  } else {
    await createNewAgentSession();
  }
}

async function createNewAgentSession() {
  try {
    const sess = await api("/api/agent/sessions", { method: "POST", body: JSON.stringify({ title: "新协作会话" }) });
    activeTaskKind = "onboard";
    await refreshSessionsOnly();
    await openSession(sess.session_id);
  } catch (err) {
    alert("新建会话失败：" + err.message);
  }
}

async function deleteCurrentAgentSession() {
  if (!selectedSession) return;
  const s = currentSessionDetail?.session;
  if (s && s.status === "running") {
    alert("运行中的会话无法直接删除，请先点击【停止】后再删除。");
    return;
  }
  if (!confirm(`确定删除会话「${s?.title || selectedSession}」(${selectedSession})？删除后无法恢复。`)) return;
  try {
    await api(`/api/agent/sessions/${encodeURIComponent(selectedSession)}`, { method: "DELETE" });
    closeEventStream();
    selectedSession = null;
    currentSessionDetail = null;
    selectedTicketId = "";
    const data = await api("/api/agent/sessions");
    const sessions = data.sessions || [];
    renderSessions(sessions);
    if (sessions.length) {
      await openSession(sessions[0].session_id);
    } else {
      await createNewAgentSession();
    }
  } catch (err) {
    alert("删除会话失败：" + err.message);
  }
}

async function cancelCurrentAgentSession() {
  if (!selectedSession) return;
  if (!confirm("确定停止当前会话？")) return;
  try {
    await api(`/api/agent/sessions/${encodeURIComponent(selectedSession)}/cancel`, { method: "POST", body: "{}" });
    await openSession(selectedSession);
  } catch (err) {
    alert("停止会话失败：" + err.message);
  }
}

function renderStageStrip(detail) {
  const strip = document.getElementById("agentStageStrip");
  const s = detail?.session || {};
  const events = detail?.events || [];
  if (!events.length) {
    strip.innerHTML = "";
    return;
  }
  const doneRoles = new Set();
  const blockedRoles = new Set();
  for (const ev of events) {
    if (ev.type === "decision" && ev.data?.role) {
      const text = (ev.data.body || {}).decision || "";
      if (/阻断|暂不|未通过|失败|等待用户接入/i.test(text)) blockedRoles.add(ev.data.role);
      else doneRoles.add(ev.data.role);
    }
  }
  const hasJsRev = events.some((ev) => (ev.type === "dispatch" && ev.data?.target_role === "js_reverse") || (ev.type === "decision" && ev.data?.role === "js_reverse")) || s.active_role === "js_reverse";
  const isProbeOnly = s.kind === "probe";
  const stages = (isProbeOnly ? STAGE_ROLES.filter(([r]) => ["controller", "probe", "js_reverse"].includes(r)) : STAGE_ROLES)
    .filter(([r]) => r !== "js_reverse" || hasJsRev);
  strip.innerHTML = stages.map(([role, label], idx) => {
    let cls = "";
    let icon = String(idx + 1);
    if (s.status === "running" && s.active_role === role) {
      cls = "step-running";
    } else if (s.status === "waiting_local_browser" && role === "probe") {
      cls = "step-warn"; icon = "!";
    } else if (s.status === "error" && s.active_role === role) {
      cls = "step-fail"; icon = "!";
    } else if (blockedRoles.has(role) && !doneRoles.has(role)) {
      cls = "step-warn"; icon = "!";
    } else if (doneRoles.has(role)) {
      cls = "step-ok"; icon = "✓";
    }
    return `<span class="stage-step ${cls}"><i>${icon}</i>${esc(label)}</span>`;
  }).join("");
}

function renderExpectedFlow() {
  const feed = document.getElementById("subChatFeed");
  const badge = document.getElementById("subActiveBadge");
  document.getElementById("subSessionTabs").innerHTML = "";
  badge.className = "pill";
  badge.textContent = "等待派发";

  if (activeTaskKind === "follow") {
    feed.innerHTML = '<div class="empty-state">当前为补充 / 追问模式，由主控直接答复，按需再派发专职工单。</div>';
    return;
  }
  const optJsRev = Boolean(document.getElementById("inEnableJsReverse")?.checked);
  const roles = activeTaskKind === "probe"
    ? (optJsRev ? ["probe", "js_reverse"] : ["probe"])
    : activeTaskKind === "warn"
    ? ["clean", "probe", "inspect"]
    : (optJsRev ? ["probe", "js_reverse", "build", "schedule", "clean", "execute", "inspect"] : ["probe", "build", "schedule", "clean", "execute", "inspect"]);
  const desc = activeTaskKind === "probe"
    ? "仅验证入口、分页与最小运行依赖（必要时自动切换云端有头 Chrome CDP 或请求本地无痕 Chrome），不发布流程包。"
    : "主控按阶段派发独立工单（每个工单锁定提示词版本与工单号 tkt_*），最终通过双端（平台 + 独立 CLI）零模型复验后交付。";

  feed.innerHTML = `
    <div style="font-weight:600;font-size:13px;">预计派发的专职 Agent（含工单号追踪）</div>
    ${roles.map((r) => `
      <div class="role-preview-row">
        <span class="role-badge role-${r}">${esc(ROLE_SHORT[r] || r)}</span>
        <div style="min-width:0;">
          <div style="font-weight:600;font-size:13px;">${esc(ROLE_NAMES[r] || r)}</div>
          <div class="muted-xs">agents/${esc(r)}/work/tkt_${esc(r)}_*</div>
        </div>
      </div>`).join("")}
    <div class="muted-xs">${esc(desc)}</div>
  `;
}

async function previewTarget() {
  try {
    let sample = null;
    const rawSample = (document.getElementById("inSample")?.value || "").trim();
    if (rawSample) sample = JSON.parse(rawSample);
    const res = await api("/api/agent/target/normalize", {
      method: "POST",
      body: JSON.stringify({
        url: document.getElementById("inUrl")?.value || "",
        goal_text: document.getElementById("inGoal")?.value || "",
        source_id: (document.getElementById("inSourceId")?.value || "").trim() || null,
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

document.getElementById("taskForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const submitBtn = document.getElementById("intakeSubmitBtn");
  submitBtn.disabled = true;
  try {
    if (!selectedSession) {
      await createNewAgentSession();
    }
    const useLlm = document.getElementById("inUseLlm").checked;
    let payload = { task_kind: activeTaskKind, use_llm: useLlm };

    if (activeTaskKind === "onboard" || activeTaskKind === "probe") {
      let sample = null;
      const rawSample = (document.getElementById("inSample")?.value || "").trim();
      if (rawSample) sample = JSON.parse(rawSample);
      payload.url = (document.getElementById("inUrl")?.value || "").trim();
      payload.source_id = (document.getElementById("inSourceId")?.value || "").trim();
      payload.goal_text = (document.getElementById("inGoal")?.value || "").trim();
      payload.structured_sample = sample;
      payload.enable_js_reverse = Boolean(document.getElementById("inEnableJsReverse")?.checked);
      payload.proxy_node_id = (document.getElementById("inProxyNode")?.value || "").trim() || null;
    } else if (activeTaskKind === "warn") {
      payload.source_id = document.getElementById("inWarnSource")?.value || "";
      const f = (document.getElementById("inWarnField")?.value || "").trim();
      const notes = (document.getElementById("inNotes")?.value || "").trim();
      payload.content = f ? `关注字段：${f}\n${notes}` : notes;
    } else {
      payload.content = (document.getElementById("inNotes")?.value || "").trim();
    }

    await api(`/api/agent/sessions/${encodeURIComponent(selectedSession)}/message`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    activeTaskKind = "follow";
    renderTaskFields();
    await refreshSessionsOnly();
    await openSession(selectedSession);
  } catch (err) {
    alert("提交失败：" + err.message);
  } finally {
    submitBtn.disabled = false;
  }
});

async function refreshSessionsOnly() {
  const data = await api("/api/agent/sessions");
  renderSessions(data.sessions || []);
}

function renderSessions(sessions) {
  const sel = document.getElementById("agentSessionSelect");
  if (!sel) return;
  sel.innerHTML = sessions.length
    ? sessions.map((s) => `<option value="${esc(s.session_id)}">${esc(s.title)} (${s.ticket_count || 0} 工单 · ${esc(s.status || "idle")})</option>`).join("")
    : '<option value="">暂无会话</option>';
  if (selectedSession && sessions.some((s) => s.session_id === selectedSession)) {
    sel.value = selectedSession;
  } else if (sessions.length && !selectedSession) {
    sel.value = sessions[0].session_id;
  }
}

function closeEventStream() {
  if (activeEventSource) {
    activeEventSource.close();
    activeEventSource = null;
  }
  if (sseRefreshTimer) {
    clearTimeout(sseRefreshTimer);
    sseRefreshTimer = null;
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
  const cdpInput = document.querySelector(`[data-local-cdp="${sid}"]`);
  const chk = document.querySelector(`[data-local-incog="${sid}"]`);
  const btn = document.querySelector(`[data-local-btn="${sid}"]`);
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

function buildLocalBrowserCardHtml(d, sid) {
  const cmds = d.commands || {};
  const winCmd = cmds.windows_powershell || "";
  const tunCmd = cmds.ssh_reverse_tunnel || "";
  return `<div class="local-browser-card">
    <h3>请求接入用户本地 Google Chrome（无痕模式 --incognito）${d.ticket_id ? ` <span class="ticket-code">${esc(d.ticket_id)}</span>` : ""}</h3>
    <div class="muted-sm"><strong>云端受阻原因：</strong>${esc(d.reason || "云端有头 CDP 无法访问目标页面")}</div>
    <div class="muted-xs">Step 1 · 本机以无痕模式启动真实 Google Chrome（Windows PowerShell）：</div>
    <div class="cmd-copy-row">
      <pre class="code-box">${esc(winCmd)}</pre>
      <button type="button" class="btn xs" onclick='copyText(${JSON.stringify(winCmd)}, this)'>复制</button>
    </div>
    <div class="muted-xs">Step 2 · 建立 SSH 反向隧道映射至云端：</div>
    <div class="cmd-copy-row">
      <pre class="code-box">${esc(tunCmd)}</pre>
      <button type="button" class="btn xs" onclick='copyText(${JSON.stringify(tunCmd)}, this)'>复制</button>
    </div>
    <div class="row-gap">
      <input data-local-cdp="${esc(sid)}" type="text" value="${esc(d.default_cdp_url || "http://127.0.0.1:19222")}" style="flex:1;min-width:190px;" />
      <label class="inline-check" style="font-size:12px;">
        <input data-local-incog="${esc(sid)}" type="checkbox" /> 已确认以无痕模式（--incognito）启动
      </label>
      <button type="button" data-local-btn="${esc(sid)}" class="btn primary sm" onclick="attachLocalBrowser('${esc(sid)}')">已启动本地无痕 Chrome，继续探测</button>
    </div>
  </div>`;
}

function focusTicket(ticketId) {
  selectedTicketId = ticketId;
  renderMainSessionPane();
  renderSubSessionPane();
}

function renderMainSessionPane() {
  const detail = currentSessionDetail;
  if (!detail) return;
  const s = detail.session || {};
  const events = detail.events || [];
  const subs = detail.subsessions || {};
  const feed = document.getElementById("mainChatFeed");
  const grid = document.getElementById("agentGrid");

  const isEmpty = events.length === 0;
  grid.classList.toggle("new-task", isEmpty);
  if (isEmpty) {
    feed.innerHTML = "";
    return;
  }

  const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 70;
  const parts = [];
  for (const ev of events) {
    const ts = esc((ev.timestamp || "").slice(11, 19));
    if (ev.type === "user_message") {
      const m = ev.data || {};
      parts.push(`<div class="msg-row user">
        <div class="msg-meta"><strong>你</strong><span class="pill">${esc(m.task_kind || "task")}</span><span>${ts}</span></div>
        <div class="msg-bubble">${esc(m.content || "")}</div>
      </div>`);
    } else if (ev.type === "dispatch") {
      const t = ev.data || {};
      const sub = subs[t.ticket_id] || {};
      const chosen = selectedTicketId === t.ticket_id ? "chosen" : "";
      const lastDec = (sub.decisions || [])[sub.decisions?.length - 1];
      const summary = lastDec ? (lastDec.body || {}).decision : t.purpose;
      parts.push(`<button type="button" class="handoff-card ${chosen}" onclick="focusTicket('${esc(t.ticket_id)}')">
        <span class="role-badge role-${esc(t.target_role)}">${esc(ROLE_SHORT[t.target_role] || t.target_role)}</span>
        <div class="handoff-body">
          <div class="row-gap">
            <strong>${esc(ROLE_NAMES[t.target_role] || t.target_role)}</strong>
            <span class="ticket-code">${esc(t.ticket_id)}</span>
            <span class="pill">prompt ${esc(t.prompt_version)}</span>
          </div>
          <div class="muted-sm">${esc(summary || "")}</div>
        </div>
        ${pillForSessionStatus(sub.status === "ok" ? "completed" : sub.status)}
      </button>`);
    } else if (ev.type === "decision" && ev.data?.role === "controller") {
      const dec = ev.data;
      const body = dec.body || {};
      const isBlocked = /阻断|暂不|未通过|等待用户接入/i.test(body.decision || "");
      const refs = (dec.artifact_refs || []).length
        ? `<div class="muted-xs" style="margin-top:4px;">产物：${dec.artifact_refs.map((r) => `<code>${esc(r.split(/[\\/]/).slice(-2).join("/"))}</code>`).join(" ")}</div>`
        : "";
      parts.push(`<div class="result-card decision ${isBlocked ? "blocked" : ""}">
        <div class="row-gap" style="justify-content:space-between;">
          <div class="row-gap"><strong>主控 controller</strong><span class="pill">prompt ${esc(dec.prompt_version)}</span></div>
          <span class="muted-xs">${ts}</span>
        </div>
        <div><strong>decision：</strong>${esc(body.decision)}</div>
        <div class="muted-sm"><strong>basis：</strong>${esc(body.basis)}</div>
        ${refs}
      </div>`);
    } else if (ev.type === "local_browser_request") {
      parts.push(buildLocalBrowserCardHtml(ev.data || {}, s.session_id));
    }
  }
  feed.innerHTML = parts.join("") || '<div class="empty-state">会话已启动，等待事件...</div>';
  if (atBottom) feed.scrollTop = feed.scrollHeight;
}

function renderSubSessionPane() {
  const detail = currentSessionDetail;
  if (!detail) return;
  const order = detail.subsession_order || [];
  const subs = detail.subsessions || {};
  const tabsEl = document.getElementById("subSessionTabs");
  const feedEl = document.getElementById("subChatFeed");
  const badgeEl = document.getElementById("subActiveBadge");

  if (!order.length) {
    renderExpectedFlow();
    return;
  }
  if (!selectedTicketId || !subs[selectedTicketId]) {
    selectedTicketId = order[order.length - 1];
  }

  tabsEl.innerHTML = order.map((tid) => {
    const sub = subs[tid];
    const active = tid === selectedTicketId;
    return `<button type="button" class="sub-tab ${active ? "active" : ""}" onclick="focusTicket('${esc(tid)}')">
      <span class="st-dot ${esc(sub.status || "running")}"></span>
      <span>${esc(ROLE_SHORT[sub.role] || sub.role)}</span>
      <code>${esc(tid)}</code>
    </button>`;
  }).join("");

  const cur = subs[selectedTicketId];
  badgeEl.className = "pill " + (cur.status === "ok" ? "pill-ok" : cur.status === "running" ? "pill-accent" : "pill-warn");
  badgeEl.textContent = `${cur.role} · ${cur.ticket_id}`;

  const inputsHtml = (cur.authorized_inputs || []).length
    ? `<div class="muted-xs" style="margin-top:4px;">授权输入：${cur.authorized_inputs.map((f) => `<code>${esc(f.split(/[\\/]/).slice(-2).join("/"))}</code>`).join(" ")}</div>`
    : "";

  const cards = [];
  cards.push(`<div class="row-gap" style="justify-content:space-between;padding:2px 0;">
    <div class="row-gap">
      <span class="role-badge role-${esc(cur.role)}">${esc(ROLE_SHORT[cur.role] || cur.role)}</span>
      <div>
        <div style="font-weight:600;">${esc(ROLE_NAMES[cur.role] || cur.role)}</div>
        <div class="row-gap"><span class="ticket-code">${esc(cur.ticket_id)}</span><span class="pill">prompt ${esc(cur.prompt_version)}</span></div>
      </div>
    </div>
    ${pillForSessionStatus(cur.status === "ok" ? "completed" : cur.status)}
  </div>`);

  cards.push(`<div class="msg-row user">
    <div class="msg-meta"><strong>主控下达工单</strong><span class="ticket-code">${esc(cur.ticket_id)}</span><span>${esc((cur.created_at || "").slice(11, 19))}</span></div>
    <div class="msg-bubble">${esc(cur.purpose || "")}${inputsHtml}</div>
  </div>`);

  for (const dec of cur.decisions || []) {
    const body = dec.body || {};
    const isBlocked = /阻断|暂不|未通过|失败|等待用户接入/i.test(body.decision || "");
    const refs = (dec.artifact_refs || []).length
      ? `<div class="muted-xs" style="margin-top:4px;">产出文件：${dec.artifact_refs.map((r) => `<code>${esc(r.split(/[\\/]/).slice(-2).join("/"))}</code>`).join(" ")}</div>`
      : "";
    cards.push(`<div class="result-card decision ${isBlocked ? "blocked" : ""}">
      <div class="row-gap" style="justify-content:space-between;">
        <div class="row-gap"><strong>回传主控 · decision / basis</strong><span class="ticket-code">${esc(dec.ticket_id || cur.ticket_id)}</span></div>
        <span class="muted-xs">${esc((dec.timestamp || "").slice(11, 19))}</span>
      </div>
      <div><strong>decision：</strong>${esc(body.decision)}</div>
      <div class="muted-sm"><strong>basis：</strong>${esc(body.basis)}</div>
      ${refs}
    </div>`);
  }

  for (const req of cur.local_browser_requests || []) {
    cards.push(buildLocalBrowserCardHtml(req, detail.session.session_id));
  }

  if (!cur.decisions?.length && cur.status === "running") {
    cards.push('<div class="result-card status"><span class="pill pill-accent"><span class="dot pulse"></span>专职 Agent 执行中...</span></div>');
  }

  feedEl.innerHTML = cards.join("");
}

function openHandoffFilesModal() {
  const detail = currentSessionDetail;
  const dlg = document.getElementById("handoffFilesDialog");
  const body = document.getElementById("handoffFilesBody");
  const subs = detail?.subsessions || {};
  const order = detail?.subsession_order || [];
  document.getElementById("handoffFilesTitle").textContent = `交接文件 · ${detail?.session?.source_id || detail?.session?.session_id || ""}`;

  const sections = order.map((tid) => {
    const sub = subs[tid];
    const items = [
      ...(sub.authorized_inputs || []).map((p) => ["授权输入", p]),
      ...(sub.artifacts || []).map((p) => ["工单产出", p]),
    ];
    if (!items.length) return "";
    return `<div>
      <div class="row-gap" style="margin-bottom:6px;">
        <strong>${esc(ROLE_NAMES[sub.role] || sub.role)}</strong>
        <span class="ticket-code">${esc(tid)}</span>
      </div>
      ${items.map(([tag, path]) => `
        <div class="list-item" style="cursor:default;margin-bottom:4px;">
          <div style="min-width:0;">
            <span class="pill">${esc(tag)}</span>
            <code style="font-size:11.5px;margin-left:6px;word-break:break-all;">${esc(path)}</code>
          </div>
          <button type="button" class="btn xs" onclick='copyText(${JSON.stringify(path)}, this)'>复制</button>
        </div>`).join("")}
    </div>`;
  }).filter(Boolean);

  body.innerHTML = sections.join("") || '<div class="empty-state">当前会话暂无交接文件。</div>';
  dlg.showModal();
}

function renderWorkbenchFromDetail(detail) {
  currentSessionDetail = detail;
  const s = detail.session || {};
  const isRunning = s.status === "running" || s.status === "active";

  document.getElementById("agentSessStatusPill").outerHTML = `<span id="agentSessStatusPill">${pillForSessionStatus(s.status, s.active_role)}</span>`;
  document.getElementById("deleteAgentSessBtn").disabled = isRunning;
  document.getElementById("stopAgentBtn").classList.toggle("hidden", !isRunning);
  document.getElementById("timelineProgress").textContent = s.progress_message || (detail.target && detail.target.url) || "";

  const tgtPill = document.getElementById("agentTargetPill");
  if (s.source_id) {
    tgtPill.classList.remove("hidden");
    tgtPill.textContent = `目标：${s.domain || "—"} / ${s.source_id}`;
  } else {
    tgtPill.classList.add("hidden");
  }
  const sidPill = document.getElementById("agentSessionIdPill");
  sidPill.classList.remove("hidden");
  sidPill.textContent = s.session_id;

  const blockEl = document.getElementById("agentBlock");
  if (s.status === "blocked" || s.status === "waiting_local_browser") {
    blockEl.classList.remove("hidden");
    blockEl.textContent = s.status === "waiting_local_browser"
      ? "云端有头 Chrome CDP 访问受阻：请在主会话或探测子会话中按指引启动本地无痕 Chrome (--incognito) 后继续。"
      : `会话已阻断：${s.summary?.reason || s.progress_message || "请查看主控与专职 decision / basis 证据。"}`;
  } else {
    blockEl.classList.add("hidden");
  }

  renderStageStrip(detail);

  const order = detail.subsession_order || [];
  if (order.length && (!selectedTicketId || !detail.subsessions[selectedTicketId])) {
    selectedTicketId = order[order.length - 1];
  }
  renderMainSessionPane();
  renderSubSessionPane();
}

async function openSession(sid, { keepStream = false } = {}) {
  if (!keepStream) closeEventStream();
  selectedSession = sid;
  const sel = document.getElementById("agentSessionSelect");
  if (sel) sel.value = sid;

  const detail = await api(`/api/agent/sessions/${encodeURIComponent(sid)}`);
  const s = detail.session || {};
  if (!detail.events?.length && activeTaskKind === "follow") {
    activeTaskKind = "onboard";
    renderTaskFields();
  }
  renderWorkbenchFromDetail(detail);
  await refreshSessionsOnly();

  if (!keepStream && (s.status === "running" || s.status === "active")) {
    const sseBadge = document.getElementById("sseStatusBadge");
    sseBadge.className = "pill pill-ok";
    sseBadge.innerHTML = '<span class="dot pulse"></span>实时流';
    const after = (detail.events || []).length;
    const es = new EventSource(`/api/agent/sessions/${encodeURIComponent(sid)}/stream?after=${after}`);
    activeEventSource = es;
    es.onmessage = (msg) => {
      const ev = JSON.parse(msg.data);
      if (ev.type === "done") {
        closeEventStream();
        openSession(sid, { keepStream: true }).then(() => refreshAll());
        return;
      }
      if (ev.type === "dispatch" && ev.data?.ticket_id) {
        selectedTicketId = ev.data.ticket_id;
      }
      if (!sseRefreshTimer) {
        sseRefreshTimer = setTimeout(() => {
          sseRefreshTimer = null;
          openSession(sid, { keepStream: true });
        }, 180);
      }
    };
    es.onerror = () => closeEventStream();
  }
}

renderTaskFields();

/* ---------------- Config, Prompts & Templates ---------------- */
function renderLlmConfig(llm) {
  llmCache = llm;
  const ctrlModel = llm?.roles?.controller?.model;
  const orchPill = document.getElementById("orchModelPill");
  if (orchPill) orchPill.textContent = ctrlModel ? `controller · ${ctrlModel}` : "controller";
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
        <span class="pill ${r.configured ? "pill-ok" : (r.optional ? "pill-warn" : "pill-fail")}">${r.configured ? "就绪" : (r.optional ? "可选·未配" : "缺项")}</span>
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
  const roles = ["probe", "js_reverse", "build", "schedule", "execute", "clean", "inspect"];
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
