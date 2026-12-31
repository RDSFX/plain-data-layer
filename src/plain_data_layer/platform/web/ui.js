// Never reuse credentials persisted by an older console.
try { localStorage.removeItem("pdl-api-token"); } catch {}
let apiToken = "";

/* Shared UI helper object adapted from docs/example/data-flow/web/shared/base.js */
const df = {
  el: (id) => document.getElementById(id),
  esc: (x) =>
    String(x ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])),
  icon: (name, small = false) =>
    `<svg class="ico${small ? " mini" : ""}" aria-hidden="true"><use href="#df-${df.esc(name)}"/></svg>`,
  num: (n) => (n == null || Number.isNaN(Number(n)) ? "—" : Number(n).toLocaleString("en-US")),
  duration: (ms) => {
    if (ms == null) return "—";
    if (ms < 60000) return (ms / 1000).toFixed(1) + " 秒";
    return Math.floor(ms / 60000) + " 分 " + Math.floor((ms / 1000) % 60) + " 秒";
  },
  time: (iso, compact = false) => {
    if (!iso) return "—";
    const s = String(iso).replace("T", " ").replace("Z", "");
    return compact ? s.slice(5, 16) : s.slice(0, 19);
  },
  status: (text, tone = "") => `<span class="df-status ${df.esc(tone)}">${df.esc(text)}</span>`,
  tag: (text, tone = "", iconName = "") =>
    `<span class="df-tag ${df.esc(tone)}">${iconName ? df.icon(iconName, true) : ""}${df.esc(text)}</span>`,
  metrics: (items) =>
    items
      .map(([label, value, iconName, tone = "", note = "", attrs = ""]) => {
        const tag = attrs ? "button" : "div";
        return `<${tag} class="df-metric" ${attrs}><span>${df.icon(iconName)}${df.esc(label)}</span><strong class="${df.esc(tone)}">${df.esc(value ?? "—")}${note ? `<em>${df.esc(note)}</em>` : ""}</strong></${tag}>`;
      })
      .join(""),
  empty: (title = "暂无数据", hint = "", iconName = "layers", action = "") =>
    `<div class="df-empty"><span class="df-empty-icon">${df.icon(iconName)}</span><div class="df-empty-copy"><b>${df.esc(title)}</b>${hint ? `<p>${df.esc(hint)}</p>` : ""}</div>${action}</div>`,

  args(...values) {
    return 'data-args="' + df.esc(JSON.stringify(values)) + '"';
  },

  pager(total, page, size, onPage, unit = "条", compact = false, ...args) {
    const cls = compact ? "df-pager compact" : "df-pager";
    if (!total) return `<div class="${cls}"><span class="df-range">共 0 ${unit}</span></div>`;
    const last = Math.max(1, Math.ceil(total / size));
    const cur = Math.max(1, Math.min(page, last));
    const from = (cur - 1) * size + 1;
    const to = Math.min(total, cur * size);
    const range = compact
      ? `<span class="df-range">${df.num(from)}–${df.num(to)} / ${df.num(total)} ${unit}</span>`
      : `<span class="df-range">显示 ${df.num(from)}–${df.num(to)}，共 ${df.num(total)} ${unit}</span>`;
    if (last === 1) return `<div class="${cls}">${range}<span class="df-page-meta">${compact ? "1 / 1" : "第 1 / 1 页"}</span></div>`;
    const btn = (n, label, aria, active = false) =>
      active
        ? `<span aria-current="page" aria-label="${aria}">${label}</span>`
        : `<button type="button" aria-label="${aria}" ${n < 1 || n > last ? "disabled" : ""} data-click="${df.esc(onPage)}" ${df.args(...args, n)}>${label}</button>`;
    const start = last <= 7 || cur <= 4 ? 1 : Math.min(cur - 1, last - 4);
    const end = last <= 7 || cur >= last - 3 ? last : Math.max(5, cur + 1);
    const gap = '<span class="df-gap" aria-hidden="true">…</span>';
    let pages = start > 1 ? btn(1, "1", "第 1 页") + gap : "";
    for (let n = start; n <= end; n++) pages += btn(n, String(n), `第 ${n} 页`, n === cur);
    if (end < last) pages += gap + btn(last, String(last), `第 ${last} 页`);
    return `<div class="${cls}">${range}<nav class="df-pages" aria-label="分页">
      ${btn(cur - 1, df.icon("left", true), "上一页")}
      <div class="df-page-list">${pages}</div>
      <span class="df-page-short" aria-current="page">${cur} / ${last}</span>
      ${btn(cur + 1, df.icon("right", true), "下一页")}
    </nav></div>`;
  },

  toast(msg, isError = false) {
    const el = df.el("toast");
    if (!el) return;
    el.classList.toggle("error", Boolean(isError));
    el.querySelector(".df-symbol").innerHTML = df.icon(isError ? "warn" : "info");
    el.querySelector("[role=status]").textContent = String(msg ?? "");
    try {
      if (!el.matches(":popover-open")) el.showPopover();
    } catch {
      el.classList.add("fallback-open");
    }
    clearTimeout(df.toast._t);
    const dismiss = () => {
      if (el.matches(":hover,:focus-within")) {
        df.toast._t = setTimeout(dismiss, 1000);
        return;
      }
      try { el.hidePopover(); } catch { el.classList.remove("fallback-open"); }
    };
    df.toast._t = setTimeout(dismiss, isError ? 5500 : 3200);
  },

  confirm(title, message, action = "确定", danger = true) {
    const box = document.createElement("dialog");
    box.className = "df-confirm";
    box.innerHTML = `<form method="dialog">
      <header><span class="df-symbol ${danger ? "red" : "blue"}">${df.icon(danger ? "warn" : "info")}</span>
      <h2>${df.esc(title)}</h2></header>
      <p>${df.esc(message)}</p>
      <footer><button class="btn sm" value="cancel" autofocus>取消</button>
      <button class="btn sm ${danger ? "danger" : "primary"}" value="accept">${df.esc(action)}</button></footer></form>`;
    document.body.append(box);
    return new Promise((resolve) => {
      box.onclose = () => { box.remove(); resolve(box.returnValue === "accept"); };
      box.showModal();
    });
  },

  drawer(id, title, bodyHtml, width = "var(--df-size-drawer)") {
    let box = df.el(id);
    if (!box) {
      box = document.createElement("dialog");
      box.id = id;
      box.className = "df-sheet";
      box.addEventListener("click", (e) => {
        if (e.target === box && e.clientX < box.getBoundingClientRect().left) box.close();
      });
      document.body.append(box);
    }
    box.style.width = width;
    box.innerHTML = `<div class="df-sheet-head"><h3 title="${df.esc(title)}">${df.esc(title)}</h3>
      <button type="button" class="df-close" aria-label="关闭" data-click="closeDrawer">${df.icon("close")}</button></div>
      <div class="df-sheet-body">${bodyHtml}</div>`;
    if (!box.open) box.showModal();
    return box;
  },

  async copy(text, btn) {
    try {
      await navigator.clipboard.writeText(text);
      if (btn) {
        const prev = btn.textContent;
        btn.textContent = "已复制";
        setTimeout(() => { btn.textContent = prev; }, 1200);
      }
      df.toast("已复制到剪贴板");
    } catch {
      df.toast("复制失败，请手动选中复制", true);
    }
  },

  getApiToken() { return apiToken; },
  setApiToken(tok) { apiToken = String(tok ?? "").trim(); },

  request(path, opts) {
    const url = new URL(path, location.origin);
    if (url.origin !== location.origin || !url.pathname.startsWith("/api/") || url.username || url.password) {
      throw new Error("无效的 API 地址");
    }
    return fetch(url, { ...opts, redirect: "error", mode: "same-origin" });
  },

  authHeaders(extra = {}) {
    const headers = { ...extra };
    const hasAuth = Object.keys(headers).some((k) => k.toLowerCase() === "authorization");
    if (!hasAuth) {
      const token = df.getApiToken();
      if (token) headers.Authorization = `Bearer ${token}`;
    }
    return headers;
  },

  async download(url, fallbackName = "export.zip", _retried = false) {
    const res = await df.request(url, { headers: df.authHeaders() });
    if (res.status === 401 && !_retried) {
      const entered = await df.promptApiToken();
      if (entered) return df.download(url, fallbackName, true);
    }
    if (!res.ok) {
      const msg = await res.text().catch(() => "");
      throw new Error(msg || `下载失败 (HTTP ${res.status})`);
    }
    const cd = res.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename="?([^";]+)"?/i);
    const utf8 = cd.match(/filename\*=UTF-8''([^;]+)/i);
    let filename = m ? m[1] : fallbackName;
    if (utf8) {
      try { filename = decodeURIComponent(utf8[1]); } catch {}
    }
    const blob = await res.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
  },

  openEventStream(url, { onMessage, onError } = {}) {
    const ctrl = new AbortController();
    let closed = false;

    const run = async (retried = false) => {
      try {
        const res = await df.request(url, {
          headers: df.authHeaders({ Accept: "text/event-stream" }),
          signal: ctrl.signal,
        });
        if (res.status === 401 && !retried) {
          const entered = await df.promptApiToken();
          if (entered && !closed) return run(true);
        }
        if (!res.ok || !res.body) {
          if (!closed && onError) onError(new Error(`SSE HTTP ${res.status}`));
          return;
        }
        const reader = res.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buf = "";
        while (!closed) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          const frames = buf.split("\n\n");
          buf = frames.pop() || "";
          for (const frame of frames) {
            const dataLines = frame
              .split("\n")
              .filter((ln) => ln.startsWith("data:"))
              .map((ln) => ln.slice(5).trim());
            if (!dataLines.length) continue;
            try {
              const ev = JSON.parse(dataLines.join("\n"));
              if (onMessage) onMessage(ev);
            } catch {}
          }
        }
      } catch (err) {
        if (!closed && err?.name !== "AbortError" && onError) onError(err);
      }
    };

    run(false);
    return {
      close() {
        closed = true;
        ctrl.abort();
      },
    };
  },

  promptApiToken() {
    if (df._tokenPromptPromise) return df._tokenPromptPromise;
    df._tokenPromptPromise = new Promise((resolve) => {
      const box = document.createElement("dialog");
      box.className = "df-confirm";
      box.innerHTML = `<form method="dialog">
        <header><span class="df-symbol blue">${df.icon("info")}</span>
        <h2>需要 API 访问令牌</h2></header>
        <p>当前服务已启用 API Token 鉴权，请输入令牌以继续访问控制台。</p>
        <div style="margin:10px 0;"><input type="password" name="api_token" class="df-input" placeholder="输入 PDL_API_TOKEN" autocomplete="off" style="width:100%;" autofocus></div>
        <footer><button class="btn sm" value="cancel">取消</button>
        <button class="btn sm primary" value="accept">重试（仅本页有效）</button></footer></form>`;
      document.body.append(box);
      const inp = box.querySelector('input[name="api_token"]');
      if (inp) inp.value = df.getApiToken();
      box.onclose = () => {
        const entered = box.returnValue === "accept" ? (inp?.value || "").trim() : "";
        box.remove();
        df._tokenPromptPromise = null;
        if (entered) {
          df.setApiToken(entered);
          resolve(true);
        } else {
          resolve(false);
        }
      };
      box.showModal();
    });
    return df._tokenPromptPromise;
  },

  async api(path, opts = {}) {
    const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    const hasAuth = Object.keys(headers).some((k) => k.toLowerCase() === "authorization");
    if (!hasAuth) {
      const token = df.getApiToken();
      if (token) headers.Authorization = `Bearer ${token}`;
    }
    const { _retriedAuth, ...fetchOpts } = opts;
    const res = await df.request(path, {
      ...fetchOpts,
      headers,
    });
    if (res.status === 401 && !_retriedAuth) {
      const entered = await df.promptApiToken();
      if (entered) return df.api(path, { ...opts, _retriedAuth: true });
    }
    const text = await res.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch { data = { message: text }; }
    if (!res.ok) throw new Error(data.message || data.error || `HTTP ${res.status}`);
    return data;
  },

  paginationReasons: {
    predicted_gain: "预计节省的时间达到并发门槛",
    insufficient_gain: "预计节省的时间未达到并发门槛",
    parallel: "缺少可比历史，页数达到并发门槛（冷启动并发）",
    below_threshold: "页数低于并发门槛，保持串行",
    short_range: "可独立请求的页数不足，保持串行",
    single_page: "仅一页，无需并发",
    single_route: "当前仅使用单一出口节点，保持串行",
    serial_only: "当前采集策略仅支持串行分页",
    dependent: "分页依赖前序游标 / CSRF 会话，强制串行",
    unknown_range: "尚未确定末页范围，保持串行",
    observe_only: "仅记录分页情况",
  },

  renderPaginationCard(pd) {
    if (!pd || typeof pd !== "object") {
      return df.empty("暂无分页决策记录", "运行批次后将自动记录每个渠道的分页决策与实际并发峰值。", "pulse");
    }
    const fmtMs = (ms) => (ms < 1000 ? `${Math.round(ms)} 毫秒` : `${(ms / 1000).toFixed(2)} 秒`);
    const pct = (v) => `${(Math.abs(v) * 100).toFixed(1)}%`;

    let runHtml = "";
    if (["success", "failed"].includes(pd.collection_status)) {
      const ok = pd.collection_status === "success";
      const meta = [];
      if (Number.isFinite(pd.collection_ms)) meta.push(`整轮采集 ${fmtMs(pd.collection_ms)}`);
      if (Number.isInteger(pd.record_count)) meta.push(`${pd.record_count} 条记录`);
      if (Number.isInteger(pd.details)) meta.push(`详情请求 ${pd.details} 次`);
      runHtml = `<div class="pagination-run">
        <div class="pagination-line">${df.status(ok ? "采集成功" : "采集失败", ok ? "green" : "red")}
          ${pd.run_id ? `<code class="df-id">批次 ${df.esc(pd.run_id)}</code>` : ""}
        </div>
        ${meta.length ? `<div class="muted-xs" style="margin-top:3px;">${meta.join(" · ")}</div>` : ""}
      </div>`;
    }

    const decisions = Array.isArray(pd.decisions) ? pd.decisions : [];
    const listHtml = decisions.length
      ? `<ul class="pagination-decisions" aria-label="各渠道分页决策">${decisions
          .map((d) => {
            const isPar = d.mode === "parallel";
            const limit = isPar && Number.isInteger(d.window_size) ? ` · 每批最多 ${d.window_size} 页` : "";
            const reason = Object.hasOwn(df.paginationReasons, d.reason) ? df.paginationReasons[d.reason] : d.reason;
            const est = d.estimate || {};
            const ev = [];
            if (Number.isInteger(est.history_runs)) ev.push(`历史 ${est.history_runs} 批`);
            if (Number.isInteger(est.page_count)) ev.push(`${est.page_count} 页`);
            if (["below_threshold", "parallel"].includes(d.reason) && Number.isInteger(d.min_parallel_pages)) {
              ev.push(`页数门槛 ${d.min_parallel_pages} 页`);
            }
            if (Number.isFinite(est.response_bytes) && est.response_bytes > 0) {
              ev.push(`响应 ${Math.round(est.response_bytes / 1024)} KiB`);
            }
            if (Number.isFinite(est.detail_share) && est.detail_share > 0) {
              ev.push(`详情占比 ${pct(est.detail_share)}`);
            }
            const cmp = [];
            if (Number.isFinite(est.predicted_gain)) {
              cmp.push(`预计并发${est.predicted_gain < 0 ? "增加耗时" : "节省耗时"} ${pct(est.predicted_gain)}`);
            }
            if (Number.isFinite(est.required_gain)) {
              cmp.push(`节时门槛 ${pct(est.required_gain)}`);
            }

            let actualHtml = "";
            if (d.actual) {
              const a = d.actual;
              const aMode = a.mode === "parallel" ? "实际并发" : a.mode === "serial" ? "实际串行" : "实际方式未知";
              const timing = [];
              if (Number.isInteger(a.peak_concurrency)) timing.push(`在途峰值 ${a.peak_concurrency}`);
              if (Number.isFinite(a.duration_ms)) timing.push(`列表耗时 ${fmtMs(a.duration_ms)}`);
              const cov = [];
              if (Number.isInteger(a.pages)) cov.push(`首遍 ${a.pages} 页`);
              if (Number.isInteger(a.unique_count)) cov.push(`唯一 ID ${a.unique_count}`);
              if (Number.isInteger(a.expected_total)) cov.push(`总数 ${a.expected_total}`);
              if (Number.isInteger(a.remaining_gap) && a.remaining_gap > 0) cov.push(`缺口 ${a.remaining_gap}`);
              const exits = Object.entries(a.tasks_by_node || {}).filter(([, c]) => Number.isInteger(c));
              actualHtml = `<div class="pagination-actual">
                <div class="pagination-line"><strong>${aMode}</strong><span class="muted-xs">${timing.join(" · ")}</span></div>
                ${cov.length ? `<div class="muted-xs" style="margin-top:2px;">${cov.join(" · ")}</div>` : ""}
                ${exits.length ? `<div class="pagination-exits"><span>出口分布：</span>${exits.map(([id, c]) => `<span><code>${df.esc(id)}</code> × ${c}</span>`).join("")}</div>` : ""}
              </div>`;
            }

            return `<li>
              <div class="pagination-line">
                <strong>${df.esc(d.channel || "默认渠道")}</strong>
                ${df.status(`决策 ${isPar ? "并发" : "串行"}${limit}`, isPar ? "blue" : "")}
              </div>
              <div style="margin-top:4px;">${df.esc(reason || "未提供决策依据")}</div>
              ${ev.length ? `<small>${ev.join(" · ")}</small>` : ""}
              ${cmp.length ? `<small>${cmp.join(" · ")}</small>` : ""}
              ${actualHtml}
            </li>`;
          })
          .join("")}</ul>`
      : "";

    return `${pd.summary ? `<div class="muted-xs" style="font-weight:600;margin-bottom:4px;">${df.esc(pd.summary)}</div>` : ""}${runHtml}${listHtml}`;
  },

  initTheme() {
    const apply = (mode) => {
      document.documentElement.dataset.theme = mode;
      const lbl = df.el("themeLabel");
      if (lbl) lbl.textContent = mode === "dark" ? "浅色模式" : "深色模式";
      const iconUse = df.el("themeIconUse");
      if (iconUse) iconUse.setAttribute("href", mode === "dark" ? "#df-sun" : "#df-moon");
    };
    let mode = "light";
    try {
      const saved = localStorage.getItem("pdl-theme");
      if (saved === "dark" || saved === "light") mode = saved;
    } catch {}
    apply(mode);
    df.el("themeToggle")?.addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      document.documentElement.dataset.switchingTheme = "1";
      apply(next);
      try { localStorage.setItem("pdl-theme", next); } catch {}
      requestAnimationFrame(() => delete document.documentElement.dataset.switchingTheme);
    });
  },
};
