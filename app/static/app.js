/* 微缩铁路展通行牌调度台前端（原生 JS，无构建步骤、无外部依赖）。 */
"use strict";

const $ = (id) => document.getElementById(id);

/* 线路几何（与后端 8 条轨道编码对应；连接线为纯装饰道岔）。viewBox 1000x380。 */
const GEO = {
  W1: { x1: 80, y1: 100, x2: 220, y2: 100, lx: 150, ly: 82 },
  W2: { x1: 80, y1: 260, x2: 220, y2: 260, lx: 150, ly: 286 },
  SW: { x1: 260, y1: 180, x2: 420, y2: 180, lx: 340, ly: 160 },
  M1: { x1: 460, y1: 120, x2: 620, y2: 120, lx: 540, ly: 102 },
  M2: { x1: 460, y1: 240, x2: 620, y2: 240, lx: 540, ly: 264 },
  SE: { x1: 660, y1: 180, x2: 800, y2: 180, lx: 730, ly: 160 },
  E1: { x1: 840, y1: 100, x2: 960, y2: 100, lx: 900, ly: 82 },
  E2: { x1: 840, y1: 260, x2: 960, y2: 260, lx: 900, ly: 286 },
};
const CONNECTORS = [
  [220, 100, 260, 180], [220, 260, 260, 180],
  [420, 180, 460, 120], [420, 180, 460, 240],
  [620, 120, 660, 180], [620, 240, 660, 180],
  [800, 180, 840, 100], [800, 180, 840, 260],
];
const JUNCTIONS = [[260, 180], [420, 180], [660, 180], [800, 180]];

const ACTION_LABELS = {
  seed: "初始化局面",
  reset: "重置演示局面",
  issue: "发牌",
  arrive: "确认整车到达",
  arrive_replay: "重复到达确认（幂等）",
  receipt_resubmit: "重交旧回执",
  receipt_resubmit_active: "重交在途牌（提示未到）",
};

let state = null;
let highlightToken = null;
let demoRunning = false;
let busy = false;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  let payload = null;
  try { payload = await res.json(); } catch { /* 非 JSON */ }
  if (!res.ok) {
    const err = new Error(payload?.message || `请求失败（HTTP ${res.status}）`);
    err.status = res.status;
    err.payload = payload;
    throw err;
  }
  return payload;
}

function toast(message, kind = "") {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast ${kind}`;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, 3600);
}

function showAlert(kind, title, message, blockers) {
  const box = $("alertBox");
  box.hidden = false;
  box.className = `alert-box ${kind}`;
  box.innerHTML =
    `<h3>${esc(title)}</h3><div>${esc(message)}</div>` +
    (blockers && blockers.length
      ? `<ul class="blocker-list">${blockers.map((b) => `
          <li><b>${esc(b.name)}</b>（${esc(b.code)}）：${esc(b.holder_label || "占用中")}
          ${b.token_no ? `<span class="receipt-tag">${esc(b.token_no)}</span>` : ""}</li>`).join("")}</ul>`
      : "");
}
function clearAlert() {
  const box = $("alertBox");
  box.hidden = true;
  box.innerHTML = "";
}

function setBusy(v) {
  busy = v;
  $("issueBtn").disabled = v;
  document.querySelectorAll(".btn-demo").forEach((b) => { b.disabled = v || demoRunning; });
}

/* ------------------------------------------------------------------ 占用图 */

function shortTrainName(name, code) {
  const m = String(name || "").match(/·\s*([^（(]+)[（(]/);
  return m ? m[1] : code;
}

function chipWidth(label) {
  return Math.max(78, [...label].reduce((w, ch) => w + (ch.charCodeAt(0) > 255 ? 12 : 7), 20));
}

function renderBoard() {
  if (!state) return;
  const shortByCode = {};
  state.trains.forEach((t) => { shortByCode[t.code] = shortTrainName(t.name, t.code); });
  const occByCode = {};
  state.tracks.forEach((t) => { occByCode[t.code] = t.occupant; });

  const hlToken = highlightToken ? state.tokens.find((t) => t.token_no === highlightToken) : null;
  const hlCodes = hlToken ? hlToken.route : [];

  let svg = `
    <defs>
      <pattern id="lockStripe" width="10" height="10" patternTransform="rotate(45)" patternUnits="userSpaceOnUse">
        <rect width="10" height="10" fill="rgba(217,119,6,.18)"/>
        <rect width="4" height="10" fill="rgba(217,119,6,.55)"/>
      </pattern>
    </defs>
    <text class="area-label" x="150" y="30">西端停车场</text>
    <text class="area-label" x="900" y="30">东端停车场</text>
    <rect class="station-rect" x="470" y="146" width="140" height="76" rx="12"/>
    <text class="station-text" x="540" y="183">会 让 站</text>
    <text class="station-text" x="540" y="203" style="font-size:11px;font-weight:600;fill:#6366f1">两股会让轨 M1 / M2</text>`;

  CONNECTORS.forEach(([x1, y1, x2, y2]) => {
    svg += `<line class="rail-connector" x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}"/>`;
  });
  JUNCTIONS.forEach(([x, y]) => {
    svg += `<circle cx="${x}" cy="${y}" r="4.5" fill="#64748b" stroke="#fff" stroke-width="1.5"/>`;
  });

  // 基础钢轨
  state.tracks.forEach((t) => {
    const g = GEO[t.code];
    svg += `<line class="rail-base" x1="${g.x1}" y1="${g.y1}" x2="${g.x2}" y2="${g.y2}"/>`;
  });

  // 选中牌径路高亮
  hlCodes.forEach((code) => {
    const g = GEO[code];
    svg += `<line class="rail-highlight" x1="${g.x1}" y1="${g.y1}" x2="${g.x2}" y2="${g.y2}"/>`;
  });

  // 占用状态色 + 锁定斜纹
  state.tracks.forEach((t) => {
    const g = GEO[t.code];
    const occ = t.occupant;
    const cls = !occ ? "free" : occ.holder_type === "token" ? "token" : "train";
    svg += `<line class="rail-status ${cls}" x1="${g.x1}" y1="${g.y1}" x2="${g.x2}" y2="${g.y2}"/>`;
    if (occ && occ.holder_type === "token") {
      svg += `<line x1="${g.x1}" y1="${g.y1}" x2="${g.x2}" y2="${g.y2}" stroke="url(#lockStripe)" stroke-width="11" stroke-linecap="round"/>`;
    }
  });

  // 轨道名称与编码
  state.tracks.forEach((t) => {
    const g = GEO[t.code];
    svg += `<text class="track-code" x="${g.lx}" y="${g.ly - 13}">${esc(t.code)}</text>`;
    svg += `<text class="track-label" x="${g.lx}" y="${g.ly}">${esc(t.name)}</text>`;
  });

  // 列车 / 在途牌标记牌
  state.tracks.forEach((t) => {
    const occ = t.occupant;
    if (!occ) return;
    const g = GEO[t.code];
    const mx = (g.x1 + g.x2) / 2;
    const my = (g.y1 + g.y2) / 2;
    const short = shortByCode[occ.train_code] || occ.train_code || "";
    const label = occ.holder_type === "token"
      ? `${short}·牌${(occ.token_no || "").slice(-4)}`
      : `${short} 在位`;
    const w = chipWidth(label);
    const cls = occ.holder_type === "token" ? "token" : "train";
    svg += `
      <g>
        <rect class="chip-rect ${cls}" x="${mx - w / 2}" y="${my - 13}" width="${w}" height="26" rx="9"/>
        <text class="chip-text" x="${mx}" y="${my + 0.5}">${esc(label)}</text>
      </g>`;
  });

  $("board").innerHTML = svg;
}

/* ------------------------------------------------------------------ 表单 */

function setSelectHtml(sel, html, preferredValue) {
  // 选项签名未变则不重建 DOM，避免轮询刷新打断已展开的下拉
  if (sel.dataset.sig !== html) {
    sel.innerHTML = html;
    sel.dataset.sig = html;
  }
  const value = preferredValue ?? sel.value;
  if (value && Array.from(sel.options).some((o) => o.value === value)) sel.value = value;
}

function renderTrainOptions() {
  const sel = $("trainSelect");
  const prev = sel.value;
  const html = state.trains.map((t) =>
    `<option value="${esc(t.code)}">${esc(t.code)} · ${esc(t.name)}　｜　当前车位：${esc(t.position_name)}</option>`
  ).join("");
  setSelectHtml(sel, html, prev || state.trains[0]?.code);
}

function currentChoice() {
  const code = $("trainSelect").value;
  const dest = $("destSelect").value;
  return (state.choices[code] || []).find((c) => c.destination_code === dest) || null;
}

function renderDestOptions() {
  const code = $("trainSelect").value;
  const choices = state.choices[code] || [];
  const sel = $("destSelect");
  const prev = sel.value;
  const opt = (c) =>
    `<option value="${esc(c.destination_code)}">${esc(c.destination_name)}｜${esc(c.mode_label)}${c.available ? "" : "｜⚠ 当前有冲突"}</option>`;
  const legs = choices.filter((c) => c.mode === "leg");
  const directs = choices.filter((c) => c.mode === "direct");
  const html =
    `<optgroup label="会让站换领段（先到 M1/M2，到达后在会让站换领下一程）">${legs.map(opt).join("")}</optgroup>` +
    `<optgroup label="直达牌（一次贯通两端，系统核对并分配会让股）">${directs.map(opt).join("")}</optgroup>`;
  setSelectHtml(sel, html, prev);
  updateRoutePreview();
}

function updateRoutePreview() {
  const box = $("routePreview");
  const c = currentChoice();
  if (!c) { box.innerHTML = "请先选择列车与终点。"; return; }
  box.innerHTML =
    `<div class="rp-title">${esc(c.mode_label)} · 径路（走哪条轨）</div>` +
    `<div>${esc(c.route_text)}</div>` +
    (c.available
      ? `<div class="rp-ok">✓ 当前径路资源空闲，可领牌（发牌时仍会在事务内再次核对占用）。</div>`
      : `<div class="rp-conflict">⚠ 当前已有占用冲突：${c.blockers.map((b) => esc(b.name)).join("、")}；` +
        `强行领牌将提示等待，不会发牌。</div>`);
}

function plateCardHtml(t) {
  return `
    <div class="mini-plate" data-plate-no="${esc(t.token_no)}">
      <div class="mp-no">${esc(t.token_no)}</div>
      <div class="mp-row">${esc(t.train_code)} · ${esc(t.train_name)}　|　${esc(t.mode_label)}</div>
      <div class="mp-route">${esc(t.route_text)}</div>
      <div class="mp-stop">停靠股：${esc(t.destination_name)}（${esc(t.destination_code)}）</div>
      <div class="mp-row">发牌 ${esc(t.issued_at)}　·　回执号 ${esc(t.receipt_no)}</div>
      <div class="mp-actions">
        ${t.status === "active"
          ? `<button class="btn btn-arrive" type="button" data-plate-arrive="${esc(t.token_no)}">凭此牌确认整车到达</button>`
          : `<span class="receipt-tag">已到达 · ${esc(t.arrived_at || "")}</span>`}
        <a class="btn-link" href="/plate/${encodeURIComponent(t.token_no)}" target="_blank" rel="noopener">打开牌面 / 打印 ↗</a>
      </div>
    </div>`;
}

function tokenItemHtml(t) {
  return `
      <div class="token-item ${t.status} ${highlightToken === t.token_no ? "highlight" : ""}" data-token-no="${esc(t.token_no)}">
        <div class="token-top">
          <span class="token-no">${esc(t.token_no)}</span>
          <span class="badge ${t.status}">${esc(t.status_label)}</span>
        </div>
        <div class="token-train">${esc(t.train_code)} · ${esc(t.train_name)}
          <span style="color:var(--muted);font-weight:400">${esc(t.mode_label)}</span></div>
        <div class="token-route">${esc(t.route_text)}</div>
        <div class="token-meta">
          <span>发牌 ${esc(t.issued_at)}${t.arrived_at ? `　·　到达确认 ${esc(t.arrived_at)}` : ""}</span>
          <span>回执号 ${esc(t.receipt_no)}</span>
        </div>
        <div class="token-actions">
          ${t.status === "active"
            ? `<button class="btn btn-arrive" type="button" data-arrive="${esc(t.token_no)}">凭牌确认整车到达</button>`
            : `<span class="receipt-tag">旧回执 ${esc(t.receipt_no)}</span>`}
          <a class="btn-link" href="/plate/${encodeURIComponent(t.token_no)}" target="_blank" rel="noopener">牌面 / 打印 ↗</a>
        </div>
      </div>`;
}

function renderTokens() {
  const list = $("tokenList");
  const active = state.tokens.filter((t) => t.status === "active");
  const archived = state.tokens.filter((t) => t.status === "arrived");
  const counts = state.token_counts || {};

  let html = "";
  if (!state.tokens.length) {
    html = `<div class="empty-hint">暂无通行牌。在左上选择列车与终点，领取第一张牌。</div>`;
  } else {
    if (active.length) {
      html += `<div class="token-group">
        <div class="token-group-head">在途牌 <span>${active.length} 张 · 凭牌确认整车到达后转入归档</span></div>
        <div class="token-list-inner">${active.map(tokenItemHtml).join("")}</div>
      </div>`;
    } else {
      html += `<div class="token-group"><div class="token-group-head">在途牌 <span>0 张</span></div>
        <div class="empty-hint small">当前没有在途牌。</div></div>`;
    }
    html += `<div class="token-group">
      <div class="token-group-head">已到达归档 <span>只显示最近确认的 ${esc(counts.arrived_limit ?? 100)} 张，
        最新确认在前（同一秒也按确认先后）· 当前列出 ${esc(archived.length)} 张</span></div>
      ${archived.length
        ? `<div class="token-list-inner">${archived.map(tokenItemHtml).join("")}</div>`
        : `<div class="empty-hint small">暂无已到达的牌。</div>`}
    </div>`;
  }
  list.innerHTML = html;

  const limit = counts.arrived_limit ?? 100;
  $("tokenCount").textContent =
    `牌簿 ${counts.listed ?? state.tokens.length} 张 · 在途 ${counts.active ?? active.length} 张` +
    ` · 归档 ${counts.arrived_listed ?? archived.length}/${limit} 张`;
}

function renderEvents() {
  const list = $("eventList");
  if (!state.events.length) {
    list.innerHTML = `<div class="empty-hint">暂无事件。</div>`;
    return;
  }
  list.innerHTML = state.events.map((ev) => {
    const label = ACTION_LABELS[ev.action] || ev.action;
    let detail = "";
    if (ev.token_no) detail += `牌 ${esc(ev.token_no)} `;
    if (ev.train_code) detail += `列车 ${esc(ev.train_code)} `;
    if (ev.detail?.route) detail += `径路 ${ev.detail.route.map(esc).join("→")} `;
    if (ev.detail?.new_position) detail += `→ 新车位 ${esc(ev.detail.new_position)}`;
    if (ev.detail?.note) detail += esc(ev.detail.note);
    if (ev.detail?.key) detail += `（回执键 ${esc(ev.detail.key)}）`;
    const warn = ["arrive_replay", "receipt_resubmit_active"].includes(ev.action) ? "warn" : "";
    return `<div class="event-row">
      <span class="ev-ts">${esc(ev.ts)}</span>
      <span class="ev-action ${warn}">${esc(label)}</span>
      <span class="ev-detail">${detail}</span>
    </div>`;
  }).join("");
}

function renderAll() {
  renderTrainOptions();
  renderDestOptions();
  renderBoard();
  renderTokens();
  renderEvents();
}

async function refresh() {
  try {
    state = await api("/api/state");
    renderAll();
    $("clock").textContent = state.now.slice(11);
  } catch (e) {
    toast(`局面刷新失败：${e.message}`, "err");
  }
}

/* ------------------------------------------------------------------ 动作 */

function handleApiError(err) {
  const blockers = err.payload?.blockers || [];
  if (err.status === 409) {
    showAlert("conflict", "冲突提示：请等待", err.message, blockers);
    $("formMsg").className = "form-msg err";
    $("formMsg").textContent = "未发牌：存在占用冲突，见上方冲突清单（车位与占用未改变）。";
  } else {
    showAlert("conflict", "操作失败", err.message, blockers);
    $("formMsg").className = "form-msg err";
    $("formMsg").textContent = err.message;
  }
  toast(err.message, "err");
}

async function doArrive(tokenNo) {
  clearAlert();
  try {
    const r = await api(`/api/tokens/${encodeURIComponent(tokenNo)}/arrive`, { method: "POST" });
    if (r.changed) {
      showAlert("ok", "整车到达已确认", r.message);
      toast("到达已确认，起点与沿途已腾出", "ok");
    } else {
      showAlert("info", "旧牌重复提交 · 幂等", r.message);
      toast("该牌已到达，占用照旧");
    }
    await refresh();
    return r;
  } catch (err) {
    handleApiError(err);
    return null;
  }
}

/* 领牌表单 */
$("issueForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (busy) return;
  const train_code = $("trainSelect").value;
  const destination_code = $("destSelect").value;
  setBusy(true);
  clearAlert();
  $("formMsg").className = "form-msg";
  $("formMsg").textContent = "正在事务内核对同车在途牌与全部轨道占用…";
  try {
    const r = await api("/api/tokens", {
      method: "POST",
      body: JSON.stringify({ train_code, destination_code }),
    });
    $("formMsg").className = "form-msg ok";
    $("formMsg").textContent = r.message;
    $("plateResult").innerHTML = plateCardHtml(r.token);
    highlightToken = r.token.token_no;
    showAlert("ok", "通行牌已发出", r.message);
    toast(`已发牌 ${r.token.token_no}`, "ok");
    await refresh();
  } catch (err) {
    $("plateResult").innerHTML = "";
    handleApiError(err);
  } finally {
    setBusy(false);
  }
});

$("trainSelect").addEventListener("change", renderDestOptions);
$("destSelect").addEventListener("change", updateRoutePreview);

/* 牌簿 / 牌面结果中的到达按钮（事件委托） */
$("tokenList").addEventListener("click", async (e) => {
  const arriveBtn = e.target.closest("[data-arrive]");
  if (arriveBtn) {
    await doArrive(arriveBtn.dataset.arrive);
    return;
  }
  if (e.target.closest("a")) return;
  const item = e.target.closest(".token-item");
  if (item) {
    highlightToken = highlightToken === item.dataset.tokenNo ? null : item.dataset.tokenNo;
    renderBoard();
    renderTokens();
  }
});
$("plateResult").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-plate-arrive]");
  if (btn) await doArrive(btn.dataset.plateArrive);
});

/* 旧回执重交 */
$("receiptForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const key = $("receiptKey").value.trim();
  if (!key) return;
  try {
    const r = await api("/api/receipts/resubmit", { method: "POST", body: JSON.stringify({ key }) });
    await refresh();
    const trainName = {};
    state.trains.forEach((t) => { trainName[t.code] = t.name; });
    const trackName = {};
    state.tracks.forEach((t) => { trackName[t.code] = t.name; });
    const rows = state.trains.map((t) =>
      `<tr><td>${esc(t.code)} ${esc(shortTrainName(t.name, t.code))}</td><td>${esc(t.position_name)}</td></tr>`
    ).join("");
    $("receiptResult").innerHTML =
      `<div class="rr-msg ${r.state === "active" ? "warn" : ""}">${esc(r.message)}</div>` +
      `<table><thead><tr><th>列车</th><th>重交后当前车位（照旧）</th></tr></thead><tbody>${rows}</tbody></table>`;
    toast(r.unchanged ? "旧回执核对完成，车位占用未变" : "已核对", r.unchanged ? "ok" : "");
  } catch (err) {
    $("receiptResult").innerHTML = `<div class="rr-msg warn">${esc(err.message)}</div>`;
  }
});

/* 重置 */
$("btnReset").addEventListener("click", async () => {
  if (!window.confirm("将清空全部通行牌与事件，并把列车恢复到标准初始车位（T01@W1、T02@W2、T03@E1）。确定重置？")) return;
  try {
    await api("/api/admin/reset", { method: "POST" });
    highlightToken = null;
    $("plateResult").innerHTML = "";
    $("receiptResult").innerHTML = "";
    $("demoLog").innerHTML = "";
    clearAlert();
    await refresh();
    toast("演示局面已重置", "ok");
  } catch (err) { toast(`重置失败：${err.message}`, "err"); }
});
$("btnRefresh").addEventListener("click", refresh);

/* ------------------------------------------------------------------ 演示编排 */

function dlog(text, cls = "dl-step") {
  const box = $("demoLog");
  const div = document.createElement("div");
  div.className = cls;
  div.textContent = text;
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
}

async function demoReset() {
  dlog("⟳ 重置为标准局面：T01 甲@W1、T02 乙@W2、T03 丙@E1（E2 空）", "dl-info");
  await api("/api/admin/reset", { method: "POST" });
  highlightToken = null;
  await refresh();
  await sleep(450);
}

async function demoIssue(train, dest, label) {
  dlog(`… ${label}`, "dl-step");
  try {
    const r = await api("/api/tokens", {
      method: "POST", body: JSON.stringify({ train_code: train, destination_code: dest }),
    });
    dlog(`　✓ 发牌 ${r.token.token_no}：${r.token.route_text}`, "dl-ok");
    highlightToken = r.token.token_no;
    await refresh();
    await sleep(620);
    return r.token;
  } catch (err) {
    dlog(`　✗ 未发牌（HTTP ${err.status}）：${err.message}`, "dl-warn");
    if (err.payload?.blockers?.length) {
      showAlert("conflict", "演示：冲突提示等待", err.message, err.payload.blockers);
    }
    await refresh();
    await sleep(620);
    return null;
  }
}

async function demoArrive(no, label) {
  dlog(`… ${label}`, "dl-step");
  const r = await doArrive(no);
  if (r) {
    dlog(`　✓ 回执 ${r.receipt.receipt_no}；${r.changed ? "起点与沿途已腾出，停靠位成为下一程起点" : "重复提交，状态不变"}`,
      r.changed ? "dl-ok" : "dl-warn");
    await sleep(620);
  }
  return r;
}

async function demoReceipt(key, label) {
  dlog(`… ${label}`, "dl-step");
  try {
    const r = await api("/api/receipts/resubmit", { method: "POST", body: JSON.stringify({ key }) });
    dlog(`　✓ ${r.message}`, "dl-ok");
  } catch (err) {
    dlog(`　✗ ${err.message}`, "dl-warn");
  }
  await sleep(500);
}

async function runOpposing() {
  await demoReset();
  const a = await demoIssue("T01", "M1", "① 西端 T01 领牌 W1 → 西单线 → 会让一股 M1");
  const b = await demoIssue("T03", "M2", "② 东端 T03 领牌 E1 → 东单线 → 会让二股 M2（两端同时核对占用）");
  if (a) await demoArrive(a.token_no, "③ T01 凭牌确认整车到达 M1（腾出 W1、西单线 SW）");
  if (b) await demoArrive(b.token_no, "④ T03 凭牌确认整车到达 M2（腾出 E1、东单线 SE）——两车分占 M1/M2 会让");
  const a2 = await demoIssue("T01", "E2", "⑤ T01 在 M1 换领新牌：M1 → 东单线 SE → 东端二股 E2");
  const b2 = await demoIssue("T03", "W1", "⑥ T03 在 M2 换领新牌：M2 → 西单线 SW → 西端一股 W1");
  if (a2) await demoArrive(a2.token_no, "⑦ T01 确认整车到达 E2");
  if (b2) await demoArrive(b2.token_no, "⑧ T03 确认整车到达 W1");
  dlog("🎉 对开演示完成：T01 换端到 E2、T03 换端到 W1；全程冲突核对与换领流程均由真实接口完成。", "dl-ok");
  showAlert("ok", "对开演示完成", "两车经会让站两股完成对开换端：T01→E2，T03→W1。牌簿与占用图为最终真实状态。");
}

async function runContention() {
  await demoReset();
  const first = await demoIssue("T01", "M1", "① T01（W1）领牌 W1→M1，锁定 W1 / 西单线 SW / M1");
  await demoIssue("T02", "M2", "② T02（W2）领牌 W2→M2：与①争用西单线 SW，应被拒绝并提示等待");
  await demoIssue("T03", "M1", "③ T03（E1）领牌 E1→M1：与①争用会让一股 M1，应被拒绝并提示等待");
  if (first) {
    await demoArrive(first.token_no, "④ T01 确认到达 M1，西单线与 W1 腾出");
    await demoIssue("T02", "M2", "⑤ 单线腾空后 T02 重新领牌 W2→M2，应成功");
  }
  dlog("⚠ 争用演示完成：冲突请求均未发牌、未改动占用；腾轨后重试成功。", "dl-warn");
}

async function runReceipt() {
  await demoReset();
  const t = await demoIssue("T01", "M1", "① T01 领牌 W1→M1");
  if (!t) return;
  const arrived = await demoArrive(t.token_no, "② 凭当前牌确认整车到达 M1，生成到达回执");
  if (!arrived) return;
  const rc = arrived.receipt.receipt_no;
  await demoReceipt(rc, `③ 重交旧回执 ${rc}（第 1 次）`);
  await demoReceipt(rc, `④ 重交旧回执 ${rc}（第 2 次）`);
  await demoReceipt(t.token_no, `⑤ 用旧通行牌号 ${t.token_no} 重交核对`);
  await demoArrive(t.token_no, "⑥ 对同一牌再次提交到达确认（服务端幂等）");
  dlog("✅ 旧回执演示完成：多次重交后列车车位与资源占用快照保持不变。", "dl-ok");
  $("receiptKey").value = rc;
  $("receiptForm").requestSubmit();
}

document.querySelectorAll(".btn-demo").forEach((btn) => {
  btn.addEventListener("click", async () => {
    if (demoRunning) return;
    demoRunning = true;
    setBusy(true);
    try {
      const kind = btn.dataset.demo;
      if (kind === "opposing") await runOpposing();
      else if (kind === "contention") await runContention();
      else if (kind === "receipt") await runReceipt();
    } catch (err) {
      dlog(`演示异常：${err.message}`, "dl-warn");
    } finally {
      demoRunning = false;
      setBusy(false);
      await refresh();
    }
  });
});

/* ------------------------------------------------------------------ 启动 */
refresh();
setInterval(() => { if (!demoRunning) refresh(); }, 3000);
setInterval(() => {
  if (state) $("clock").textContent = state.now.slice(11);
  else $("clock").textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
}, 1000);
