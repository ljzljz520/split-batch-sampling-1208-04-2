const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const state = {
  batches: [],
  latest: null,
  defaultTape: null,
  selectedBatchId: "PB-A",
  draftBatchId: null,
  draftCounts: [],
  recordFilters: {
    group: "split",
    batch_id: "",
    package_id: "",
    q: "",
  },
  recordPage: { offset: 0, limit: 100, total: 0 },
  acceptance: null,
  memory: null,
  benchmark: null,
  recordRequestId: 0,
};

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await response.json().catch(() => ({ error: "服务器返回了无法解析的响应" }));
  if (!response.ok) {
    throw new Error(data.error || `请求失败（HTTP ${response.status}）`);
  }
  return data;
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[char]));
}

function toast(message, type = "info", duration = 3600) {
  const el = $("#toast");
  el.textContent = message;
  el.className = `toast ${type}`;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => el.classList.add("hidden"), duration);
}

function percent(value, digits = 3) {
  return `${(Number(value || 0) * 100).toFixed(digits)}%`;
}

function integer(value) {
  return Number(value || 0).toLocaleString("zh-CN");
}

function hexWord(value) {
  try {
    return BigInt(String(value)).toString(16).padStart(16, "0").toUpperCase();
  } catch {
    return String(value);
  }
}

function currentBatch() {
  return state.batches.find((batch) => batch.batch_id === state.selectedBatchId) || state.batches[0];
}

function switchTab(name) {
  $$(".tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.tab === name));
  $$(".tab-panel").forEach((panel) => panel.classList.toggle("active", panel.dataset.panel === name));
  if (name === "records") loadRecords();
  if (name === "audit") renderAudit();
}

function setJobStatus(kind, html) {
  const el = $("#job-status");
  el.className = `job-status ${kind}`;
  el.innerHTML = html;
}

async function loadState() {
  const data = await api("/api/state");
  state.batches = data.batches || [];
  state.latest = data.latest || null;
  state.defaultTape = data.default_tape || null;
  if (!state.batches.some((batch) => batch.batch_id === state.selectedBatchId)) {
    state.selectedBatchId = state.batches[0]?.batch_id || null;
  }
  renderBatchList();
  renderSplit();
  renderSummary();
  renderMetricStrip();
  renderTapeCard();
  populateRecordBatchOptions();
  syncPackageOptions();
}

function renderMetricStrip() {
  const latest = state.latest;
  const comparison = latest?.comparison || [];
  const maxDiff = comparison.reduce((max, item) => Math.max(max, Number(item.rate_diff_pp || 0)), 0);
  const allPass = comparison.length > 0 && comparison.every((item) => item.within_tolerance);
  const emptyCheck = latest?.empty_box_zero_wins || latest?.empty_box_check || state.acceptance?.empty_box_check;
  const emptyCount = emptyCheck?.empty_box_count || 0;
  const emptyViolations = emptyCheck?.violations?.length ?? (emptyCheck?.ok === false ? 1 : 0);
  const rps = latest?.rounds_per_second || state.acceptance?.throughput?.engine_rounds_per_second;
  const rpsOk = Number(rps || 0) >= 15000;

  $("#metric-strip").innerHTML = `
    <article class="metric ${comparison.length ? (maxDiff <= 0.4 ? "good" : "bad") : ""}">
      <div class="label"><span class="dot ${comparison.length ? (maxDiff <= 0.4 ? "good" : "bad") : ""}"></span>分装前后最大率差</div>
      <div class="value">${comparison.length ? `${maxDiff.toFixed(4)} <span style="font-size:14px">pp</span>` : "--"}</div>
      <div class="sub">阈值 0.4000 个百分点 · 按原批汇总</div>
    </article>
    <article class="metric ${comparison.length ? (allPass ? "good" : "bad") : ""}">
      <div class="label"><span class="dot ${comparison.length ? (allPass ? "good" : "bad") : ""}"></span>容差结论</div>
      <div class="value">${comparison.length ? (allPass ? "通过" : "未通过") : "待回放"}</div>
      <div class="sub">${integer(latest?.rounds_per_batch || 50000)} 轮/批 · 同一随机带配对</div>
    </article>
    <article class="metric ${emptyCheck ? (emptyCheck.ok ? "good" : "bad") : ""}">
      <div class="label"><span class="dot ${emptyCheck ? (emptyCheck.ok ? "good" : "bad") : ""}"></span>空小箱中签</div>
      <div class="value">${emptyViolations} <span style="font-size:14px">次违规</span></div>
      <div class="sub">${emptyCount} 个空小箱保留 · 中签次数必须为 0</div>
    </article>
    <article class="metric ${rps ? (rpsOk ? "good" : "bad") : ""}">
      <div class="label"><span class="dot ${rps ? (rpsOk ? "good" : "bad") : ""}"></span>回放吞吐</div>
      <div class="value">${rps ? `${Math.round(Number(rps)).toLocaleString("zh-CN")}` : "--"} <span style="font-size:14px">轮/秒</span></div>
      <div class="sub">目标 ≥ 15,000 轮/秒 · 双核亲和基准</div>
    </article>
  `;
}

function renderBatchList() {
  const list = $("#batch-list");
  list.innerHTML = state.batches.map((batch) => {
    const emptyCount = batch.empty_box_ids?.length || 0;
    const exact = batch.partition?.exact_partition;
    return `
      <button class="batch-item ${batch.batch_id === state.selectedBatchId ? "active" : ""}" data-batch-id="${esc(batch.batch_id)}">
        <div class="batch-name">${esc(batch.name)}</div>
        <div class="batch-meta">
          <span>${integer(batch.item_count)} 件实物</span>
          <span class="badge ${emptyCount ? "amber" : exact ? "green" : "red"}">
            ${emptyCount ? `含 ${emptyCount} 空箱` : exact ? "号段完整" : "拆分异常"}
          </span>
        </div>
      </button>
    `;
  }).join("");
}

function renderTapeCard() {
  const tape = state.latest?.tape || state.defaultTape;
  const run = state.latest?.run;
  $("#tape-card").innerHTML = `
    <div class="card-title">同一随机带</div>
    <div class="kv">
      <dt>种子</dt><dd class="mono">${esc(tape?.seed ?? run?.seed ?? 20261209)}</dd>
      <dt>轮数</dt><dd>${integer(tape?.rounds ?? run?.rounds ?? 50000)}</dd>
      <dt>生成器</dt><dd>${esc(tape?.generator || "splitmix64")}</dd>
      <dt>指纹</dt><dd class="mono">${esc((tape?.fingerprint || run?.tape_fingerprint || "--").slice(0, 24))}</dd>
    </div>
    <div class="word-chips">
      ${(tape?.first_words || run?.tape_first_words || []).slice(0, 6)
        .map((word) => `<span class="word-chip" title="${esc(word)}">${esc(hexWord(word).slice(0, 12))}…</span>`)
        .join("")}
    </div>
    <p class="muted" style="margin-top:9px">三个原批按相同轮次位置取带；原包装与分装后记录成对生成。</p>
  `;
}

function renderSplit() {
  const batch = currentBatch();
  if (!batch) return;
  $("#split-title").textContent = batch.name;
  $("#split-meta").textContent = `${batch.category} · ${batch.specification} · 原箱 ${batch.original_package.package_id} · 共 ${batch.item_count} 件实物`;

  if (state.draftBatchId !== batch.batch_id) {
    state.draftBatchId = batch.batch_id;
    state.draftCounts = [...batch.split_counts];
  }
  renderCountGrid();
  updateSplitValidation();
  renderPartitionSummary();
  renderBoxTable();
}

function renderCountGrid() {
  const grid = $("#count-grid");
  grid.innerHTML = state.draftCounts.map((count, index) => `
    <div class="count-field ${Number(count) === 0 ? "empty" : ""}">
      <label for="count-${index}">小箱 ${String(index + 1).padStart(2, "0")}</label>
      <input id="count-${index}" data-index="${index}" type="number" min="0" step="1" value="${esc(count)}" inputmode="numeric">
    </div>
  `).join("");
}

function updateDraftFromInputs() {
  $$("#count-grid input").forEach((input) => {
    const index = Number(input.dataset.index);
    state.draftCounts[index] = input.value === "" ? 0 : Number(input.value);
    input.closest(".count-field").classList.toggle("empty", Number(state.draftCounts[index]) === 0);
  });
  updateSplitValidation();
  renderPartitionSummary();
}

function updateSplitValidation() {
  const batch = currentBatch();
  const sum = state.draftCounts.reduce((a, b) => a + Number(b || 0), 0);
  const invalidNumber = state.draftCounts.some((value) => !Number.isInteger(Number(value)) || Number(value) < 0);
  const el = $("#split-validation");
  if (!batch) return;
  if (invalidNumber) {
    el.className = "validation error";
    el.textContent = "每个小箱数量必须是非负整数；0 表示空箱。";
  } else if (sum !== batch.item_count) {
    el.className = "validation error";
    el.textContent = `草稿合计 ${sum} 件，与原批实物数 ${batch.item_count} 件相差 ${sum - batch.item_count} 件；八箱之和必须严格等于原批件数。`;
  } else {
    const empty = state.draftCounts.filter((value) => Number(value) === 0).length;
    el.className = "validation ok";
    el.textContent = `校验通过：8 个小箱合计 ${sum} 件，实物号将按原顺序连续分配；当前草稿含 ${empty} 个空箱。`;
  }
}

function renderPartitionSummary() {
  const batch = currentBatch();
  if (!batch) return;
  const saved = batch.partition;
  const draftSum = state.draftCounts.reduce((a, b) => a + Number(b || 0), 0);
  const draftEmpty = state.draftCounts.filter((value) => Number(value) === 0).length;
  $("#partition-summary").innerHTML = `
    <div class="partition-stat"><div class="k">原批实物号</div><div class="v">${saved.original_item_count}</div></div>
    <div class="partition-stat"><div class="k">已保存八箱分配</div><div class="v">${saved.assigned_item_count}</div></div>
    <div class="partition-stat"><div class="k">唯一实物 / 完全划分</div><div class="v">${saved.unique_assigned_item_count} / ${saved.exact_partition ? "是" : "否"}</div></div>
    <div class="partition-stat"><div class="k">草稿合计 / 空箱</div><div class="v">${draftSum} / ${draftEmpty}</div></div>
  `;
}

function renderBoxTable() {
  const batch = currentBatch();
  const tbody = $("#box-table tbody");
  if (!batch) {
    tbody.innerHTML = `<tr><td colspan="6" class="muted">暂无原批</td></tr>`;
    return;
  }
  tbody.innerHTML = batch.split_packages.map((box) => {
    const first = box.physical_numbers[0];
    const last = box.physical_numbers[box.physical_numbers.length - 1];
    const range = box.is_empty ? "无实物号（空箱）" : `${esc(first)} → ${esc(last)}`;
    return `
      <tr class="${box.is_empty ? "row-empty" : ""}">
        <td><strong>${esc(box.package_code)}</strong></td>
        <td class="mono">${esc(box.package_id)}</td>
        <td>${box.item_count}</td>
        <td>${box.is_empty ? '<span class="badge red">空箱</span>' : '<span class="badge green">已装实物</span>'}</td>
        <td class="mono">${range}</td>
        <td><button data-view-package="${esc(box.package_id)}" data-batch="${esc(batch.batch_id)}">查该箱记录</button></td>
      </tr>
    `;
  }).join("");
}

function balancedCounts(count, boxCount = 8) {
  const base = Math.floor(count / boxCount);
  const remainder = count % boxCount;
  return Array.from({ length: boxCount }, (_, index) => base + (index < remainder ? 1 : 0));
}

function emptyLastCounts(count, boxCount = 8) {
  const filled = boxCount - 1;
  const base = Math.floor(count / filled);
  const remainder = count % filled;
  return [
    ...Array.from({ length: filled }, (_, index) => base + (index < remainder ? 1 : 0)),
    0,
  ];
}

async function applySplit() {
  const batch = currentBatch();
  updateDraftFromInputs();
  const counts = state.draftCounts.map(Number);
  try {
    const data = await api("/api/split", {
      method: "POST",
      body: JSON.stringify({ batch_id: batch.batch_id, counts }),
    });
    const index = state.batches.findIndex((item) => item.batch_id === batch.batch_id);
    state.batches[index] = data.batch;
    state.draftCounts = [...data.batch.split_counts];
    state.draftBatchId = batch.batch_id;
    renderBatchList();
    renderSplit();
    populateRecordBatchOptions();
    syncPackageOptions();
    toast("八箱拆分已保存，每件实物号均保留；开始重新同带回放。", "success");
    switchTab("summary");
    await startReplay();
  } catch (error) {
    toast(error.message, "error", 5200);
    updateSplitValidation();
  }
}

async function resetDemo() {
  try {
    const data = await api("/api/reset-demo", { method: "POST" });
    state.batches = data.batches;
    state.latest = null;
    state.selectedBatchId = "PB-A";
    state.draftBatchId = null;
    state.recordFilters = { group: "split", batch_id: "", package_id: "", q: "" };
    renderBatchList();
    renderSplit();
    renderSummary();
    renderMetricStrip();
    renderTapeCard();
    populateRecordBatchOptions();
    syncPackageOptions();
    toast("已恢复三类示例原批和默认八箱方案。", "success");
    switchTab("summary");
    await startReplay();
  } catch (error) {
    toast(error.message, "error");
  }
}

async function startReplay() {
  const rounds = Number($("#run-rounds").value || 50000);
  const hitRate = Number($("#run-hit-rate").value || 0.25);
  const seed = Number($("#run-seed").value || 20261209);
  if (!Number.isFinite(rounds) || rounds < 1) {
    toast("回放轮数必须是正整数", "error");
    return;
  }
  setJobStatus("running", `<span class="spinner"></span>正在提交 ${integer(rounds)} 轮 × 3 类原批的成对回放…`);
  try {
    const data = await api("/api/replay", {
      method: "POST",
      body: JSON.stringify({ rounds, seed, hit_rate: hitRate, async: true }),
    });
    const job = await pollJob(data.job.id);
    state.latest = job.result;
    renderSummary();
    renderMetricStrip();
    renderTapeCard();
    if ($(".tab-panel.active")?.dataset.panel === "records") {
      loadRecords();
    }
    setJobStatus(
      "success",
      `回放完成：${job.result.run_id}，处理 ${integer(job.result.replayed_batch_rounds)} 个原批轮次，端到端 ${Math.round(job.result.rounds_per_second).toLocaleString("zh-CN")} 轮/秒；最大率差 ${job.result.comparison.reduce((m, x) => Math.max(m, x.rate_diff_pp), 0).toFixed(4)} pp。`
    );
    toast("回放完成，两组中签记录已可查询。", "success");
  } catch (error) {
    setJobStatus("failed", `回放失败：${esc(error.message)}`);
    toast(error.message, "error", 6000);
  }
}

async function pollJob(jobId) {
  while (true) {
    const job = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
    if (job.status === "completed") return job;
    if (job.status === "failed") throw new Error(job.error || "回放任务失败");
    await wait(450);
  }
}

function renderSummary() {
  const latest = state.latest;
  $("#summary-run-id").textContent = latest?.run_id ? `运行 ${latest.run_id}` : "无运行";
  const body = $("#comparison-body");
  if (!latest || !latest.comparison?.length) {
    body.innerHTML = `<tr><td colspan="7" class="muted" style="text-align:center;padding:28px">请点击“运行 50,000 轮回放”，生成原包装与分装后的对比。</td></tr>`;
  } else {
    body.innerHTML = latest.comparison.map((item) => {
      const pass = item.within_tolerance;
      return `
        <tr>
          <td><strong>${esc(item.batch_name)}</strong><br><span class="mono muted">${esc(item.batch_id)} · ${item.item_count} 件</span></td>
          <td>${integer(item.item_count)}</td>
          <td>
            <strong>${percent(item.original.selection_rate, 4)}</strong>
            <div class="muted">中签 ${integer(item.original.hit_rounds)} / ${integer(item.rounds)} 轮</div>
          </td>
          <td>
            <strong>${percent(item.split.selection_rate, 4)}</strong>
            <div class="muted">中签 ${integer(item.split.hit_rounds)} / ${integer(item.rounds)} 轮</div>
          </td>
          <td class="mono"><strong>${item.rate_diff_pp.toFixed(4)}</strong></td>
          <td>≤ 0.4000</td>
          <td>${pass ? '<span class="badge green">通过</span>' : '<span class="badge red">超差</span>'}</td>
        </tr>
      `;
    }).join("");
  }

  const boxBody = $("#box-metrics-body");
  const boxes = latest?.boxes || [];
  if (!boxes.length) {
    boxBody.innerHTML = `<tr><td colspan="7" class="muted" style="text-align:center;padding:24px">暂无容器统计</td></tr>`;
    return;
  }
  boxBody.innerHTML = boxes.map((box) => `
    <tr class="${box.is_empty ? "row-empty" : ""}">
      <td class="mono">${esc(box.batch_id)}</td>
      <td><strong>${esc(box.package_code)}</strong><br><span class="mono muted">${esc(box.package_id)}</span></td>
      <td>${box.kind === "original" ? '<span class="badge blue">原包装</span>' : '<span class="badge gray">分装小箱</span>'}</td>
      <td>${integer(box.item_count)}</td>
      <td><strong class="${box.is_empty && box.win_count === 0 ? "" : ""}">${integer(box.win_count)}</strong></td>
      <td class="mono">${percent(box.win_rate, 3)}</td>
      <td>${box.is_empty ? (box.win_count === 0 ? '<span class="badge green">空箱 0 中签</span>' : '<span class="badge red">空箱异常</span>') : '<span class="badge gray">非空</span>'}</td>
    </tr>
  `).join("");
}

function populateRecordBatchOptions() {
  const select = $("#record-batch");
  const current = state.recordFilters.batch_id;
  select.innerHTML = `<option value="">全部原批</option>` + state.batches.map((batch) =>
    `<option value="${esc(batch.batch_id)}">${esc(batch.batch_id)}｜${esc(batch.name)}</option>`
  ).join("");
  select.value = current;
}

function syncPackageOptions() {
  const select = $("#record-package");
  const batchId = state.recordFilters.batch_id;
  let packages = [];
  if (batchId) {
    const batch = state.batches.find((item) => item.batch_id === batchId);
    if (batch) packages = [batch.original_package, ...batch.split_packages];
  } else {
    state.batches.forEach((batch) => packages.push(batch.original_package, ...batch.split_packages));
  }
  select.innerHTML = `<option value="">全部容器</option>` + packages.map((pkg) =>
    `<option value="${esc(pkg.package_id)}">${esc(pkg.batch_id)} ${esc(pkg.package_code)}（${pkg.item_count}件）</option>`
  ).join("");
  select.value = state.recordFilters.package_id;
}

function syncRecordFilterControls() {
  $("#record-group").value = state.recordFilters.group;
  $("#record-batch").value = state.recordFilters.batch_id;
  syncPackageOptions();
  $("#record-package").value = state.recordFilters.package_id;
  $("#record-q").value = state.recordFilters.q;
  $("#record-limit").value = String(state.recordPage.limit);
}

function resetRecordPage() {
  state.recordPage.offset = 0;
  state.recordPage.total = 0;
}

async function loadRecords() {
  const requestId = ++state.recordRequestId;
  const filters = state.recordFilters;
  const params = new URLSearchParams();
  params.set("group", filters.group);
  params.set("limit", String(state.recordPage.limit));
  params.set("offset", String(state.recordPage.offset));
  if (filters.batch_id) params.set("batch_id", filters.batch_id);
  if (filters.package_id) params.set("package_id", filters.package_id);
  if (filters.q) params.set("q", filters.q);

  $("#record-meta").textContent = "正在查询 SQLite 中的可查记录…";
  try {
    const page = await api(`/api/records?${params.toString()}`);
    if (requestId !== state.recordRequestId) return;
    state.recordPage.total = page.total;
    state.recordPage.limit = page.limit;
    renderRecords(page);
  } catch (error) {
    $("#record-meta").textContent = `查询失败：${error.message}`;
    $("#records-body").innerHTML = "";
  }
}

function renderRecords(page) {
  const body = $("#records-body");
  if (!page.items?.length) {
    body.innerHTML = `<tr><td colspan="8" class="muted" style="text-align:center;padding:26px">没有符合条件的中签记录。请先运行回放，或调整筛选条件。</td></tr>`;
  } else {
    body.innerHTML = page.items.map((record) => `
      <tr>
        <td class="mono">${record.round_no}</td>
        <td class="mono">${esc(record.batch_id)}</td>
        <td>${record.group_name === "original" ? '<span class="badge blue">原包装</span>' : '<span class="badge green">分装后</span>'}</td>
        <td>${esc(record.package_code)}<br><span class="mono muted">${esc(record.package_id)}</span></td>
        <td class="physical mono">${esc(record.physical_no)}</td>
        <td class="mono muted">${esc(record.item_id)}</td>
        <td class="mono" title="${esc(record.gate_word)}">${hexWord(record.gate_word).slice(0, 10)}…</td>
        <td class="mono" title="${esc(record.pick_word)}">${hexWord(record.pick_word).slice(0, 10)}…</td>
      </tr>
    `).join("");
  }
  const pageNumber = Math.floor(page.offset / page.limit) + 1;
  const totalPages = Math.max(1, Math.ceil(page.total / page.limit));
  $("#page-info").textContent = `第 ${pageNumber} / ${totalPages} 页 · 共 ${integer(page.total)} 条`;
  $("#btn-prev-page").disabled = page.offset === 0;
  $("#btn-next-page").disabled = page.offset + page.limit >= page.total;
  $("#record-meta").textContent = `运行 ${page.run_id || "--"} · 当前显示 ${page.offset + 1}-${Math.min(page.offset + page.limit, page.total)} 条`;
}

function renderAudit() {
  renderTapeCard();
  const tape = state.latest?.tape || state.defaultTape;
  $("#audit-tape").innerHTML = `
    <div class="audit-box">
      <h3>随机带参数</h3>
      <dl class="kv">
        <dt>种子</dt><dd class="mono">${esc(tape?.seed ?? 20261209)}</dd>
        <dt>回放轮数</dt><dd>${integer(tape?.rounds ?? 50000)}</dd>
        <dt>每轮字数</dt><dd>${esc(tape?.words_per_round ?? 2)}</dd>
        <dt>带长</dt><dd>${integer(tape?.word_count ?? 100000)} 个 uint64</dd>
        <dt>SHA-256</dt><dd class="mono">${esc(tape?.fingerprint ?? "运行后生成")}</dd>
      </dl>
    </div>
    <div class="audit-box">
      <h3>最近回放性能</h3>
      <dl class="kv">
        <dt>运行 ID</dt><dd class="mono">${esc(state.latest?.run_id || "无")}</dd>
        <dt>处理轮次</dt><dd>${integer(state.latest?.replayed_batch_rounds || 0)} 个原批轮次</dd>
        <dt>耗时</dt><dd>${state.latest?.elapsed_seconds ? `${Number(state.latest.elapsed_seconds).toFixed(3)} 秒` : "--"}</dd>
        <dt>端到端速度</dt><dd>${state.latest?.rounds_per_second ? `${Math.round(state.latest.rounds_per_second).toLocaleString("zh-CN")} 轮/秒` : "--"}</dd>
        <dt>记录组数</dt><dd>原包装 ${integer(state.latest?.group_counts?.original || 0)} · 分装 ${integer(state.latest?.group_counts?.split || 0)}</dd>
      </dl>
    </div>
  `;
  if (state.memory) renderMemory(state.memory);
  if (state.benchmark) renderBenchmark(state.benchmark);
  if (state.acceptance) renderAcceptance(state.acceptance);
}

function renderMemory(memory) {
  state.memory = memory;
  const ok = memory.ok;
  $("#memory-panel").innerHTML = `
    <div class="audit-box">
      <h3>两组记录常驻内存</h3>
      <div class="memory-value ${ok ? "" : ""}" style="color:${ok ? "var(--green)" : "var(--red)"}">${memory.rss_mib} <span style="font-size:14px">MiB RSS</span></div>
      <div class="muted">峰值 ${memory.peak_rss_mib} MiB · 上限 ${memory.limit_mib} MiB · 已分页查询 original/split 两组记录</div>
    </div>
  `;
}

function renderBenchmark(benchmark) {
  state.benchmark = benchmark;
  $("#benchmark-panel").innerHTML = `
    <div class="audit-box" style="margin-bottom:12px">
      <h3>双核亲和吞吐基准</h3>
      <div class="memory-value" style="color:${benchmark.ok ? "var(--green)" : "var(--red)"}">${Math.round(benchmark.rounds_per_second).toLocaleString("zh-CN")} <span style="font-size:14px">轮/秒</span></div>
      <div class="muted">固定 ${benchmark.affinity_cores} 个 CPU 核 · ${integer(benchmark.rounds)} 轮 · 耗时 ${Number(benchmark.elapsed_seconds).toFixed(3)} 秒 · 目标 ${integer(benchmark.required_rounds_per_second)} 轮/秒</div>
    </div>
  `;
}

function renderAcceptance(report) {
  state.acceptance = report;
  const checks = Object.entries(report.checks || {});
  const checkHtml = `
    <div class="check-list">
      ${checks.map(([name, ok]) => `
        <div class="check-item">
          <span class="check-icon ${ok ? "pass" : "fail"}">${ok ? "✓" : "×"}</span>
          <div><strong>${esc(checkLabel(name))}</strong><small>${ok ? "满足" : "未满足"}</small></div>
        </div>
      `).join("")}
    </div>
    <pre class="report">${esc(JSON.stringify(report, null, 2))}</pre>
  `;
  $("#acceptance-panel").innerHTML = checkHtml;
  renderMetricStrip();
}

function checkLabel(key) {
  const labels = {
    three_demo_batches: "三类示例原批",
    eight_boxes_per_batch: "每批恰好八个小箱",
    physical_partition_exact: "每件实物号唯一且完整划分",
    each_batch_50k_rounds: "每批各回放 50,000 轮",
    rate_difference_within_0_4pp: "分装前后入选率差 ≤ 0.4 pp",
    empty_box_wins_zero: "空小箱中签次数为零",
    same_tape_values: "三个原批使用同一随机带",
    throughput_dual_core: "双核吞吐 ≥ 15,000 轮/秒",
    memory_within_120mib: "两组记录额外内存 ≤ 120 MiB",
  };
  return labels[key] || key;
}

async function runAcceptance() {
  switchTab("audit");
  const panel = $("#acceptance-panel");
  panel.innerHTML = `<div class="job-status running"><span class="spinner dark"></span>正在执行完整验收：回放、容差、空箱、双核基准和独立内存检查…</div>`;
  $("#btn-acceptance").disabled = true;
  $("#btn-acceptance-2").disabled = true;
  try {
    const rounds = Number($("#run-rounds").value || 50000);
    const report = await api("/api/acceptance", {
      method: "POST",
      body: JSON.stringify({ rounds }),
    });
    renderAcceptance(report);
    toast(report.ok ? "验收自检全部通过" : "验收存在未通过项，请查看报告", report.ok ? "success" : "error", 6000);
  } catch (error) {
    panel.innerHTML = `<div class="validation error">验收请求失败：${esc(error.message)}</div>`;
    toast(error.message, "error");
  } finally {
    $("#btn-acceptance").disabled = false;
    $("#btn-acceptance-2").disabled = false;
  }
}

function bindEvents() {
  $$(".tab").forEach((tab) => tab.addEventListener("click", () => switchTab(tab.dataset.tab)));

  $("#batch-list").addEventListener("click", (event) => {
    const item = event.target.closest("[data-batch-id]");
    if (!item) return;
    state.selectedBatchId = item.dataset.batchId;
    state.recordFilters.batch_id = state.selectedBatchId;
    state.recordFilters.package_id = "";
    renderBatchList();
    renderSplit();
    populateRecordBatchOptions();
    syncPackageOptions();
  });

  $("#count-grid").addEventListener("input", updateDraftFromInputs);
  $("#btn-balanced").addEventListener("click", () => {
    state.draftCounts = balancedCounts(currentBatch().item_count);
    renderCountGrid();
    updateSplitValidation();
    renderPartitionSummary();
  });
  $("#btn-empty").addEventListener("click", () => {
    state.draftCounts = emptyLastCounts(currentBatch().item_count);
    renderCountGrid();
    updateSplitValidation();
    renderPartitionSummary();
  });
  $("#btn-apply-split").addEventListener("click", applySplit);
  $("#box-table tbody").addEventListener("click", (event) => {
    const button = event.target.closest("[data-view-package]");
    if (!button) return;
    state.recordFilters.group = "split";
    state.recordFilters.batch_id = button.dataset.batch;
    state.recordFilters.package_id = button.dataset.viewPackage;
    syncRecordFilterControls();
    resetRecordPage();
    switchTab("records");
  });

  $("#btn-run").addEventListener("click", () => {
    switchTab("summary");
    startReplay();
  });
  $("#btn-run-summary").addEventListener("click", startReplay);
  $("#btn-reset").addEventListener("click", resetDemo);
  $("#btn-acceptance").addEventListener("click", runAcceptance);
  $("#btn-acceptance-2").addEventListener("click", runAcceptance);

  $("#record-group").addEventListener("change", (event) => {
    state.recordFilters.group = event.target.value;
    resetRecordPage();
    loadRecords();
  });
  $("#record-batch").addEventListener("change", (event) => {
    state.recordFilters.batch_id = event.target.value;
    state.recordFilters.package_id = "";
    syncPackageOptions();
    resetRecordPage();
    loadRecords();
  });
  $("#record-package").addEventListener("change", (event) => {
    state.recordFilters.package_id = event.target.value;
    resetRecordPage();
    loadRecords();
  });
  $("#record-limit").addEventListener("change", (event) => {
    state.recordPage.limit = Number(event.target.value);
    resetRecordPage();
    loadRecords();
  });
  $("#record-q").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      state.recordFilters.q = event.target.value;
      resetRecordPage();
      loadRecords();
    }
  });
  $("#btn-record-query").addEventListener("click", () => {
    state.recordFilters.q = $("#record-q").value;
    resetRecordPage();
    loadRecords();
  });
  $("#btn-record-reset").addEventListener("click", () => {
    state.recordFilters = { group: "split", batch_id: "", package_id: "", q: "" };
    syncRecordFilterControls();
    resetRecordPage();
    loadRecords();
  });
  $("#btn-prev-page").addEventListener("click", () => {
    state.recordPage.offset = Math.max(0, state.recordPage.offset - state.recordPage.limit);
    loadRecords();
  });
  $("#btn-next-page").addEventListener("click", () => {
    if (state.recordPage.offset + state.recordPage.limit < state.recordPage.total) {
      state.recordPage.offset += state.recordPage.limit;
      loadRecords();
    }
  });

  $("#btn-refresh-memory").addEventListener("click", async () => {
    try {
      renderMemory(await api("/api/memory"));
      toast("已刷新服务进程常驻内存指标。", "success");
    } catch (error) {
      toast(error.message, "error");
    }
  });
  $("#btn-benchmark").addEventListener("click", async () => {
    const panel = $("#benchmark-panel");
    panel.innerHTML = `<div class="job-status running"><span class="spinner dark"></span>正在两个 CPU 亲和核上运行 50,000 轮基准…</div>`;
    try {
      renderBenchmark(await api("/api/benchmark?rounds=50000"));
    } catch (error) {
      panel.innerHTML = `<div class="validation error">${esc(error.message)}</div>`;
    }
  });
}

async function init() {
  bindEvents();
  try {
    await loadState();
    syncRecordFilterControls();
    loadRecords();
    api("/api/memory").then(renderMemory).catch(() => {});
  } catch (error) {
    toast(`初始化失败：${error.message}`, "error", 8000);
  }
}

document.addEventListener("DOMContentLoaded", init);
