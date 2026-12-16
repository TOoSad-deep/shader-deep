"use strict";

// 题单来自部署的数据集；执行状态和人工评分由服务端持久化。
window.SDBENCH = (() => {
  const cats = {C1:"弥散色场", C2:"轮廓与边线", C3:"程序噪点场", C4:"多层耦合", C5:"伪 3D 光照", C6:"时序动效", C7:"契约边界"};
  const modes = {appearance:"外观复现", mechanism:"机理变参", boundary:"契约边界"};
  const levels = {S1:"单一主体", S2:"多层结构", S3:"强耦合复合"};
  const statusText = {queued:"排队中", starting:"启动中", running:"运行中", settling:"等待原进程结束", gate_a:"待确认方案", completed:"已完成", blocked:"受阻", cancelled:"已停止", interrupted:"已中断", error:"执行错误", failed:"运行失败", archived:"已归档"};
  const activeStates = new Set(["queued", "starting", "running", "settling", "gate_a", "gate_b"]);
  const gates = new Set(["gate_a", "gate_b"]);
  const technicalFailures = new Set(["failed", "error", "interrupted", "attempt_limit", "model_limit"]);
  const live = () => window.SDLive;
  const root = "/api/bench";
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[c]));
  const path = id => encodeURIComponent(id);
  const pressed = value => String(Boolean(value));
  const disabled = value => value ? "disabled" : "";
  const gradeText = item => ({pass:"通过", fail:"未通过", stale:"原评分已失效"}[item?.grade_state ?? item?.grade] || "未评分");
  const safeUrl = (value, prefix) => {
    if (!value) return "";
    const url = new URL(value, location.href);
    return url.origin === location.origin && url.pathname.startsWith(prefix) ? esc(url.pathname) : "";
  };
  // 新开工作台保留本标签的历史选择，不跨服务端口共享。
  const storage = (key, value) => {
    try {
      if (value === undefined) return sessionStorage.getItem("SD.bench." + key);
      if (value === null) sessionStorage.removeItem("SD.bench." + key);
      else sessionStorage.setItem("SD.bench." + key, value);
    } catch { /* 隐私模式仍可在当前页面内使用。 */ }
    return "";
  };
  const tabs = {gallery:"题库画廊", progress:"批次进度", report:"能力矩阵与跨批次对比"};
  const budgetFields = [
    {key:"max_model_calls", label:"每题模型调用上限", placeholder:"默认 100", unit:"次调用"},
    {key:"max_output_tokens", label:"每题输出 token 上限", placeholder:"默认 256000", unit:"输出 token"}
  ];
  let budgetDraft = {};
  let tab = Object.hasOwn(tabs, storage("tab")) ? storage("tab") : "gallery";
  let catalog = null, batches = [], tasks = new Map();
  let selected = new Set(), preset = "", category = "", level = "", mode = "", paired = false, search = "";
  let currentId = storage("batch"), baselineId = "", reviewId = storage("queue"), drill = "";
  let container, body, dialog, readError = "", gradeOpenError = "", busy = false, fetching = false, lastRead = 0, generation = 0;
  let refreshingJobs = false, requestKey = "", requestId = "", latestBody = "";
  let comparisonResult, comparisonRequest = "";
  const selectedBatch = () => batches.find(b => b.id === currentId) || batches[0];
  const tasksFor = group => group?.task_ids || [];
  const title = id => tasks.get(id)?.title || id;
  const keyOf = id => tasks.get(id)?.primary_category + ":" + tasks.get(id)?.complexity;
  const sameVersion = (a, b) => a && b && a.dataset_id === b.dataset_id && a.version === b.version && a.fingerprint === b.fingerprint;
  const sameVersionBatches = batch => batches.filter(other => other !== batch && sameVersion(other,batch));
  const baselinesFor = batch => sameVersionBatches(batch).filter(other => other.media_bound === batch.media_bound);
  const comparisonKey = (batch, base) => JSON.stringify([batch,base].map(b => [b.id,b.items.map(row => [row.grade,row.grade_version])]));
  const mayRerun = row => row.grade === "fail" || technicalFailures.has(row.status);
  const selectable = rows => rows.filter(row => tasks.has(row.task_id));
  const rowsToIds = rows => selectable(rows).map(row => row.task_id);
  const visible = () => (catalog?.tasks || []).filter(t =>
    (!category || t.primary_category === category) && (!level || t.complexity === level) &&
    (!mode || t.eval_mode === mode) && (!paired || t.paired_with) &&
    (!search || [t.id, t.title, t.input.generation_prompt].join(" ").toLowerCase().includes(search.toLowerCase().trim()))
  );
  // 题单草稿只随当前标签页和题库版本恢复，不触发提交。
  function saveGallery() {
    if (catalog) storage("gallery", JSON.stringify({
      fingerprint:catalog.fingerprint, ids:[...selected], preset, category, level, mode, paired, search, limits:budgetDraft
    }));
  }
  function restoreGallery() {
    let draft;
    try { draft = JSON.parse(storage("gallery")); } catch { return; }
    if (!draft || draft.fingerprint !== catalog.fingerprint || !Array.isArray(draft.ids)) return;
    selected = new Set(draft.ids.filter(id => tasks.has(id)));
    preset = ["single",...catalog.suites.map(s=>s.id)].includes(draft.preset) ? draft.preset : "";
    category = Object.hasOwn(cats,draft.category) ? draft.category : "";
    level = Object.hasOwn(levels,draft.level) ? draft.level : "";
    mode = Object.hasOwn(modes,draft.mode) ? draft.mode : "";
    paired = draft.paired === true;
    search = typeof draft.search === "string" ? draft.search : "";
    for (const {key} of budgetFields) {
      if (typeof draft.limits?.[key] === "string") budgetDraft[key] = draft.limits[key];
    }
  }
  function option(value, label, selectedValue) {
    return `<option value="${esc(value)}" ${value === selectedValue ? "selected" : ""}>${esc(label)}</option>`;
  }
  function filters(entries, prompt, value) {
    return option("", prompt, value) + Object.entries(entries).map(([id,label]) => option(id, label, value)).join("");
  }
  function ref(t) {
    return safeUrl(t.input.reference_url, root + "/reference/") || root + "/reference/" + path(t.id);
  }
  function budgetControls() {
    return `<div class="filter-group bench-budget">${budgetFields.map(({key,label,placeholder}) => `<label>${label}
      <input id="bench-budget-${key}" name="${key}" data-bench-budget type="number" min="1" max="${Number.MAX_SAFE_INTEGER}" step="1"
        placeholder="${placeholder}" value="${esc(budgetDraft[key] || "")}" ${disabled(busy)}></label>`).join("")}</div>`;
  }
  function readBudget() {
    const limits = {};
    for (const input of body.querySelectorAll("[data-bench-budget]")) {
      if (!input.reportValidity()) return null;
      if (input.value) limits[input.name] = input.valueAsNumber;
    }
    return limits;
  }
  function renderCards() {
    return visible().map(t => {
      const input = t.input, picked = selected.has(t.id);
      const tags = [modes[t.eval_mode] || t.eval_mode, `${input.width} × ${input.height}`];
      if (input.eval_times?.length > 1) tags.push(input.eval_times.length + " 帧");
      if (input.uniform_specs?.length) tags.push(input.uniform_specs.length + " 个可调参数");
      if (t.paired_with) tags.push("↔ " + t.paired_with);
      return `<article class="task-card ${picked ? "selected" : ""}"><div class="task-thumb-box">
        <img src="${ref(t)}" alt="${esc(t.title)}参考图" loading="lazy">
        <label class="task-pick-overlay"><input type="checkbox" data-pick-task="${esc(t.id)}" ${picked ? "checked" : ""}> ${esc(t.id)}</label>
        <span class="task-cat-badge">${esc(t.primary_category)} · ${esc(t.complexity)}</span></div>
        <div class="task-card-body"><h3>${esc(t.title)}</h3><p class="task-card-prompt">${esc(input.generation_prompt)}</p>
        <div class="task-tags">${tags.map(s => `<span class="mini-tag">${esc(s)}</span>`).join("")}</div></div>
        <div class="task-card-foot"><button class="text-btn" data-inspect-task="${esc(t.id)}">查看题目</button>
        <button class="btn xs secondary" data-quick-single="${esc(t.id)}" ${disabled(busy)}>单跑此题</button></div></article>`;
    }).join("") || '<p class="tiny">没有匹配的题目。</p>';
  }
  function gallery() {
    if (!catalog) return '<p class="tiny">等待读取题库。</p>';
    const suiteList = [{id:"single", title:"先试一题", task_ids:catalog.tasks.slice(0,1).map(t => t.id)}, ...catalog.suites];
    return `<div class="preset-row">${suiteList.map(s => `<button class="preset-card" data-preset="${esc(s.id)}" aria-pressed="${pressed(s.id === preset)}">
      <strong>${esc(s.title)}<span class="pill tone-active no-dot">${tasksFor(s).length} 题</span></strong></button>`).join("")}</div>
      <div class="filter-bar"><div class="filter-group"><button class="chip-filter" data-category="" aria-pressed="${pressed(!category)}">全部类目</button>
      ${Object.entries(cats).map(([id,name]) => `<button class="chip-filter" data-category="${id}" aria-label="${id} ${name}" title="${name}" aria-pressed="${pressed(category === id)}">${id}</button>`).join("")}</div>
      <div class="filter-group"><select id="bench-comp-filter" aria-label="复杂度">${filters(levels,"全部复杂度",level)}</select>
      <select id="bench-mode-filter" aria-label="评测模式">${filters(modes,"全部模式",mode)}</select>
      <button class="chip-filter" data-toggle-paired aria-pressed="${pressed(paired)}">仅看对照组</button>
      <input type="search" id="bench-search" aria-label="搜索题库" placeholder="搜索题号、标题或要求" value="${esc(search)}"></div></div>
      ${budgetControls()}<div class="bench-tools"><span id="bench-count" class="tiny"></span><div class="filter-group">
      <button class="btn xs secondary" data-select-visible>全选当前结果</button><button class="btn xs secondary" data-clear-selected>清空</button>
      <button class="btn primary sm" data-start-batch ${disabled(busy || !selected.size)}>启动评测批次（${selected.size} 题）</button></div></div>
      <div class="gallery-grid">${renderCards()}</div>`;
  }
  function batchLabel(b) {
    const date = new Date(b.created_at);
    const time = Number.isNaN(date.valueOf()) ? String(b.created_at || "") : date.toLocaleString();
    const limits = budgetFields.filter(({key}) => b[key] != null).map(({key,unit}) => b[key].toLocaleString() + " " + unit);
    return [time, b.items.length + " 题", limits.length ? "每题 " + limits.join(" / ") : "", b.id].filter(Boolean).join(" · ");
  }
  function chooser(b) {
    return `<label>当前批次 <select id="bench-batch">${batches.map(e => option(e.id,batchLabel(e),b.id)).join("")}</select></label>`;
  }
  function rowStatus(item) {
    const label = item.status === "gate_b" ? "门禁 B · " + window.SDGates.gateBLabel(item.gate_b_status) : statusText[item.status] || item.status;
    return `<span class="pill tone-${activeStates.has(item.status) ? "wait" : item.status === "completed" ? "done" : "plain"}">${esc(label)}</span>`;
  }
  function progress(b) {
    const pending = b.items.filter(i => gates.has(i.status) && i.job_id && !i.cancel_pending);
    const validCatalog = sameVersion(b,catalog);
    return `<div class="bench-panel"><div class="bench-tools">${chooser(b)}
      <div class="filter-group"><button class="btn primary sm" data-enter-queue ${disabled(!pending.length)}>连续审阅（${pending.length}）</button>
      <button class="btn sm secondary" data-stop-batch ${disabled(busy || b.stopped || !b.items.some(i => activeStates.has(i.status)))}>停止批次</button></div></div>
      ${validCatalog ? "" : '<p class="tiny">当前题库与批次版本不匹配。请加载创建批次时使用的题库以复核评分。</p>'}
      <div class="bench-table-wrap"><table class="data-table"><thead><tr><th>题目</th><th>工作流</th><th>人工评分</th><th>操作</th></tr></thead>
      <tbody>${b.items.map(i => `<tr><td><strong>${esc(i.task_id)}</strong>${validCatalog ? " · " + esc(title(i.task_id)) : ""}</td>
      <td>${rowStatus(i)}${i.cancel_pending ? '<div class="tiny">正在停止</div>' : ""}${i.error ? `<div class="bench-error">${esc(i.error)}</div>` : ""}</td>
      <td>${gradeText(i)}${i.note ? `<p class="tiny">${esc(i.note)}</p>` : ""}</td><td><div class="filter-group">
      <button class="btn xs secondary" data-open-batch-run="${esc(i.job_id)}" ${disabled(!i.job_id)}>打开运行</button>
      <button class="btn xs secondary" data-grade="${esc(i.task_id)}" ${disabled(busy || !validCatalog || !i.can_grade)}>${i.grade ? "复核评分" : "人工评分"}</button>
      </div></td></tr>`).join("")}</tbody></table></div></div>`;
  }
  function heatCell(b, cat, comp) {
    const key = cat + ":" + comp, s = b.report.matrix[key];
    if (!s) return '<td class="heat-cell empty">—</td>';
    const tone = s.graded ? (s.passed === s.graded ? "high" : s.passed ? "mid" : "low") : "";
    return `<td><button class="heat-cell ${tone}" data-drill="${key}" aria-pressed="${pressed(drill === key)}">
      <b>${s.graded ? s.passed + " / " + s.graded : "待评分"}</b><small>${s.total} 题 · 未评 ${s.ungraded} · 已失效 ${s.stale}</small></button></td>`;
  }
  function drilldown(b, base, different) {
    if (!drill) return "";
    const rows = b.items.filter(row => keyOf(row.task_id) === drill);
    return `<section class="drilldown-panel"><div class="bench-tools"><h3>${esc(drill.replace(":"," × "))} 明细</h3>
      <button class="btn xs secondary" data-rerun-group ${disabled(!selectable(rows).length || busy)}>重跑本组（${rows.length}）</button></div>
      <div class="bench-table-wrap"><table class="data-table"><thead><tr><th>题号</th><th>基线评分</th><th>当前评分</th><th>运行</th></tr></thead>
      <tbody>${rows.map(row => `<tr><td>${esc(row.task_id)} · ${esc(title(row.task_id))}</td>
      <td>${different.includes(row.task_id) ? "素材不同" : base?.items.some(i => i.task_id === row.task_id) ? gradeText(base.items.find(i => i.task_id === row.task_id)) : "—"}</td><td>${gradeText(row)}</td>
      <td><button class="btn xs secondary" data-open-batch-run="${esc(row.job_id)}" ${disabled(!row.job_id)}>查看证据</button></td></tr>`).join("")}</tbody></table></div></section>`;
  }
  function pairedRows(b) {
    const pairs = b.items.flatMap(row => {
      const other = tasks.get(row.task_id)?.paired_with;
      if (!other) return [];
      const mate = b.items.find(r => r.task_id === other);
      if (mate && row.task_id > other) return [];
      return [`<tr><td>${esc(row.task_id)} · ${esc(title(row.task_id))}</td><td>${gradeText(row)}</td>
        <td>${esc(other)} · ${esc(title(other))}</td><td>${mate ? gradeText(mate) : "未纳入本批"}</td></tr>`];
    });
    return pairs.length ? `<section class="bench-panel"><h2>成对题目</h2><div class="bench-table-wrap"><table class="data-table"><thead>
      <tr><th>题目</th><th>人工评分</th><th>配对题</th><th>人工评分</th></tr></thead><tbody>${pairs.join("")}</tbody></table></div></section>` : "";
  }
  function report(b) {
    const baselines = baselinesFor(b);
    const base = baselines.find(e => e.id === baselineId);
    const stats = b.report.stats;
    const result = base && comparisonResult?.key === comparisonKey(b,base) ? comparisonResult : null;
    const delta = result?.value;
    const compared = delta ? "两批均有有效评分的 "+delta.total+" 题" : result?.error || (base ? "正在读取对比" : "选择同版本基线后显示");
    const different = delta?.different_media || [];
    const oldBatches = sameVersionBatches(b).length - baselines.length;
    const failed = selectable(b.items.filter(mayRerun));
    const metric = (label, value, detail) => `<div class="kpi-box"><small>${esc(label)}</small><strong>${esc(value)}</strong><span class="tiny">${esc(detail)}</span></div>`;
    return `<div class="bench-panel bench-tools">${chooser(b)}<label>同版本基线 <select id="bench-baseline">
      ${option("", "选择对比批次", base?.id || "")}${baselines.map(e => option(e.id,batchLabel(e),base?.id)).join("")}</select></label></div>
      ${oldBatches ? `<p class="tiny">有 ${oldBatches} 个同版批次无法作为基线。只有其中一批固定了素材字节。</p>` : ""}
      ${base && !b.media_bound ? '<p class="tiny">历史批次按题库指纹和工作流修订对比。记录中没有实际素材字节的摘要。</p>' : ""}
      ${different.length ? `<p class="tiny">${esc(different.join("、"))} 的素材不同，已排除出对比。</p>` : ""}
      <div class="kpi-strip">${metric("人工通过率",stats.graded ? Math.round(100*stats.passed/stats.graded)+"%" : "—",stats.passed+" 题通过 / "+stats.graded+" 题已评")}
      ${metric("未评分",stats.ungraded+" 题","另有 "+stats.stale+" 题原评分已失效")}
      ${metric("从未通过到通过",delta ? delta.improved+" 题" : "—",compared)}
      ${metric("从通过到未通过",delta ? delta.regressed+" 题" : "—",compared)}</div>
      ${!sameVersion(b,catalog) ? '<p class="tiny">当前题库与批次版本不匹配。分类矩阵和重跑需要此批次使用的题库。</p>' : `<section class="bench-panel"><div class="bench-tools"><h2>视觉能力 × 结构复杂度</h2>
      <button class="btn sm primary" data-rerun-failed ${disabled(!failed.length || busy)}>重跑未通过或执行失败题（${failed.length}）</button></div>
      ${budgetControls()}
      <div class="bench-table-wrap"><table class="heatmap-table"><thead><tr><th>能力</th>
      ${Object.entries(levels).map(([k,v]) => `<th>${k} · ${v}</th>`).join("")}</tr></thead><tbody>
      ${Object.entries(cats).map(([k,v]) => `<tr><th>${k} · ${v}</th>${Object.keys(levels).map(s => heatCell(b,k,s)).join("")}</tr>`).join("")}</tbody></table></div>
      ${drilldown(b,base,different)}</section>${pairedRows(b)}`}`;
  }
  function draw() {
    if (!container) return;
    const batch = selectedBatch();
    const msg = container.querySelector("[data-bench-message]");
    const error = gradeOpenError || readError;
    msg.hidden = !error;
    msg.querySelector("span").textContent = error;
    container.querySelector("[data-bench-description]").textContent = catalog ?
      `${catalog.dataset_id} · ${catalog.version} · ${catalog.tasks.length} 题` : "";
    container.querySelectorAll("[data-bench-tab]").forEach(button => {
      button.setAttribute("aria-pressed", pressed(tab === button.dataset.benchTab));
    });
    let html;
    if (tab === "gallery") html = gallery();
    else if (!batch) html = '<section class="bench-panel"><h2>暂无评测批次</h2><p>在题库勾选题目即可发起评测。</p><button class="btn sm primary" data-bench-tab="gallery">打开题库</button></section>';
    else html = tab === "progress" ? progress(batch) : report(batch);
    if (html !== latestBody) {
      const active = document.activeElement;
      const focusId = body.contains(active) ? active.id : "";
      const checkedTask = body.contains(active) ? active.dataset.pickTask : "";
      const pos = focusId === "bench-search" ? [active.selectionStart,active.selectionEnd] : null;
      body.innerHTML = html;
      latestBody = html;
      const focus = focusId ? document.getElementById(focusId) : checkedTask ? [...body.querySelectorAll("[data-pick-task]")].find(e => e.dataset.pickTask === checkedTask) : null;
      if (focus) { focus.focus({preventScroll:true}); if (pos) focus.setSelectionRange(...pos); }
    }
    const count = body.querySelector("#bench-count");
    if (count) count.textContent = `显示 ${visible().length} 题 · 已选 ${selected.size} 题 · 启动后使用当前配置的模型`;
  }
  async function readComparison() {
    const batch = selectedBatch();
    if (tab !== "report" || !batch) return;
    const base = baselinesFor(batch).find(b => b.id === baselineId);
    if (!base) return;
    const key = comparisonKey(batch,base);
    if (comparisonRequest === key || (comparisonResult?.key === key && comparisonResult.value)) return;
    comparisonRequest = key;
    try {
      const value = await live().get(root+"/batches/"+path(batch.id)+"/compare/"+path(base.id));
      if (comparisonRequest === key) comparisonResult = {key,value};
    } catch (error) {
      if (comparisonRequest === key) comparisonResult = {key,error:error.message};
    } finally {
      if (comparisonRequest === key) { comparisonRequest = ""; draw(); }
    }
  }
  async function read(force = false) {
    if (fetching || busy || (!force && Date.now()-lastRead < 2500)) return;
    const epoch = generation;
    fetching = true; lastRead = Date.now();
    try {
      const [c,b] = await Promise.allSettled([catalog || live().get(root+"/catalog"), live().get(root+"/batches")]);
      if (epoch !== generation) return;
      const errors = [];
      if (c.status === "fulfilled" && !catalog) {
        catalog = c.value;
        tasks = new Map(catalog.tasks.map(t => [t.id,t]));
        restoreGallery();
      } else if (c.status === "rejected") errors.push("题库读取失败：" + c.reason.message);
      if (b.status === "fulfilled") {
        batches = b.value;
        if (reviewId && !batches.some(batch => batch.id === reviewId)) { reviewId = ""; storage("queue",null); }
      }
      else errors.push("批次记录读取失败：" + b.reason.message);
      readError = errors.join("。");
      draw(); syncQueue(); void readComparison();
    } finally { fetching = false; }
  }
  function render() {
    if (!container) return;
    if (catalog && tab === "gallery" && !reviewId && !readError) return;
    if (!container.hidden || reviewId) void read();
  }
  function useTab(next) { tab = next; gradeOpenError = ""; storage("tab",tab); draw(); void read(true); void readComparison(); }
  function useBatch(next) { currentId = next; drill = ""; gradeOpenError = ""; storage("batch",next); draw(); void readComparison(); }
  function saveBatch(batch) {
    batches = [batch,...batches.filter(b => b.id !== batch.id)];
    if (tab !== "progress") useTab("progress");
    useBatch(batch.id);
  }
  async function write(action) {
    if (busy) return;
    busy = true; generation++;
    draw();
    try { await action(); }
    catch (error) {
      live().toast(error.message || "请求失败");
      const errorBox = dialog?.querySelector("[data-grade-error]");
      if (errorBox) errorBox.textContent = error.message;
    } finally {
      busy = false; draw(); await read(true);
    }
  }
  async function start(ids) {
    if (!ids.length) return;
    const limits = readBudget();
    if (!limits) return;
    await write(async () => {
      const key = JSON.stringify([catalog.dataset_id,catalog.version,catalog.fingerprint,ids,limits]);
      if (requestKey !== key) {
        requestKey = key;
        requestId = storage("requestKey") === key ? storage("requestId") : "";
        requestId ||= crypto.randomUUID();
        storage("requestKey",key); storage("requestId",requestId);
      }
      const batch = await live().post(root+"/batches", {task_ids:ids,request_id:requestId,...limits});
      requestKey = ""; storage("requestKey",null); storage("requestId",null);
      budgetDraft = {}; saveGallery();
      saveBatch(batch); live().toast(`批次已创建，共 ${batch.items.length} 题`);
    });
  }
  const gradeTarget = item => ({
    task_id:item.task_id, expected_revision:item.revision, expected_status:item.status, expected_grade_version:item.grade_version
  });
  function beginGrade(batch, item) {
    if (!item?.can_grade || busy) return;
    gradeOpenError = "";
    const sameView = () => !container.hidden && tab === "progress" && selectedBatch()?.id === batch.id;
    void write(async () => {
      try {
        await live().post(root+"/batches/"+path(batch.id)+"/grade/check",gradeTarget(item));
        if (sameView()) openDetails(tasks.get(item.task_id),item);
      } catch (error) {
        if (sameView()) gradeOpenError = error.message || "无法验证本题评分证据";
      }
    });
  }
  function openDetails(task, item) {
    const batch = selectedBatch();
    const batchMedia = item && batch?.media_bound ? root+"/batches/"+path(batch.id)+"/reference/" : "";
    const batchRef = batchMedia ? batchMedia+path(item.task_id) : "";
    const href = (url, label) => {
      const safe = safeUrl(url,batchMedia || root+"/reference/");
      return safe ? `<a class="text-btn" href="${safe}" rel="noopener" target="_blank">${esc(label)} ↗</a>` : "";
    };
    const input = task?.input || {};
    const frames = (input.keyframe_urls || []).map((url,n) => href(batchRef ? batchRef+"/"+n : url, "关键帧 " + (input.keyframe_times?.[n] ?? n) + (input.keyframe_times?.[n] != null ? "s" : "")));
    const samples = (task?.variant_probes || []).map((p,n) => `<details><summary>${esc(p.label)}</summary>
      ${href(batchRef ? batchRef+"/probe/"+n : p.reference_url,"变参参考图")}<p>${esc(p.expected_effect)}</p>
      <pre>${esc(JSON.stringify({base_uniforms:p.base_uniforms,alternate_uniforms:p.alternate_uniforms},null,2))}</pre></details>`).join("");
    const accept = task?.acceptance;
    const run = item?.job_id && live().jobs.find(job => job.id === item.job_id);
    const delivery = run?.files.find(file => /(?:^|\/)delivery\/preview\.png$/.test(file.name));
    const candidate = run?.details?.current_candidate;
    const preview = delivery || (candidate?.preview_path && window.SDGates?.workflowFile(run,candidate.preview_path));
    const previewUrl = safeUrl(preview?.url,"/files/");
    const media = task || previewUrl ? `<div class="bench-evidence">${task ? `<figure><img src="${batchRef ? esc(batchRef) : ref(task)}" alt="题目参考图"><figcaption>题目参考</figcaption></figure>` : ""}
      ${previewUrl ? `<figure><img src="${previewUrl}" alt="所选候选实际渲染"><figcaption>${delivery ? "交付预览" : "当前候选"}</figcaption></figure>` : ""}</div>` : "";
    dialog.innerHTML = `<article class="bench-dialog-inner"><header class="bench-tools"><h2>${esc(task?.id || item.task_id)} · ${esc(task?.title || "人工评分")}</h2>
      <button data-close-dialog class="btn xs secondary" autofocus>关闭</button></header>${media}
      ${task ? `<p>${esc(input.generation_prompt)}</p><div class="filter-group">${frames.join("")}</div>${samples}
      <details><summary>任务输入 JSON</summary><pre>${esc(JSON.stringify(input,null,2))}</pre></details>` : ""}
      ${accept ? `<details ${item ? "open" : ""}><summary>人工评分标准</summary><p>${esc(accept.focus)}</p><ul>
      ${(accept.must_have_checks || []).map(s => `<li>${esc(s)}</li>`).join("")}</ul>
      ${accept.excluded_checks?.length ? `<p>排除项 · ${esc(accept.excluded_checks.join("；"))}</p>` : ""}
      ${accept.boundary ? `<pre>${esc(JSON.stringify(accept.boundary,null,2))}</pre>` : ""}</details>` : ""}
      ${item ? `<button class="btn xs secondary" data-open-batch-run="${esc(item.job_id)}" ${disabled(!item.job_id)}>在工作台查看运行证据</button>
      <form data-grade-form><label>人工判定 <select name="verdict" required>
      ${option("","请选择",item.grade)}${option("pass","通过",item.grade)}${option("fail","未通过",item.grade)}</select></label>
      <label>判定依据<textarea name="note" rows="3" maxlength="2000" placeholder="说明参考图、候选或受阻记录中的具体证据" required>${esc(item.note || "")}</textarea></label>
      <div class="bench-tools"><span role="alert" data-grade-error class="bench-error"></span><button type="submit" class="btn sm primary">保存人工评分</button></div></form>` : ""}</article>`;
    const form = dialog.querySelector("form");
    if (form) form.onsubmit = e => {
      e.preventDefault();
      if (!form.reportValidity() || busy) return;
      void write(async () => {
        const data = new FormData(form);
        const result = await live().post(root+"/batches/"+path(batch.id)+"/grade",{
          ...gradeTarget(item), verdict:data.get("verdict"), note:data.get("note").trim()
        });
        dialog.close(); saveBatch(result); live().toast("评分已保存");
      });
    };
    if (!dialog.open) dialog.showModal();
  }
  async function openRun(id, inQueue) {
    if (!id || refreshingJobs) return;
    refreshingJobs = true;
    try {
      if (!live().jobs.some(job => job.id === id)) await live().refresh();
      if (!live().jobs.some(job => job.id === id)) throw new Error("工作台未找到该运行，请刷新批次后重试");
      if (dialog?.open) dialog.close();
      if (inQueue) { reviewId = batches.find(b => b.items.some(row => row.job_id === id))?.id; storage("queue",reviewId); }
      else { reviewId = ""; storage("queue",null); }
      live().select(id); live().navigate("studio"); syncQueue();
    } catch (error) { live().toast(error.message); }
    finally { refreshingJobs = false; }
  }
  function queueState() {
    const batch = batches.find(b => b.id === reviewId);
    const rows = (batch?.items || []).filter(row => row.job_id && !row.cancel_pending && gates.has(live().jobs.find(j => j.id === row.job_id)?.status || row.status));
    return {batch,rows};
  }
  function leaveQueue() {
    const id = reviewId;
    reviewId = ""; storage("queue",null); useBatch(id); useTab("progress");
    live().navigate("bench"); syncQueue();
  }
  function shiftQueue(delta) {
    const {rows} = queueState();
    if (!rows.length) return;
    let index = rows.findIndex(row => row.job_id === live().selectedId);
    if (index < 0) index = delta > 0 ? -1 : 0;
    void openRun(rows[(index+delta+rows.length)%rows.length].job_id,true);
  }
  function mountQueue(el) {
    if (!el) return;
    // 刷新后直接回到 Studio 时, 评测面板尚未挂载, 仍要恢复该批次的导航。
    if (reviewId && !container) void read();
    const {batch,rows} = queueState();
    const current = batch?.items.find(row => row.job_id === live().selectedId);
    el.hidden = !current;
    if (!current) { el.replaceChildren(); return; }
    const html = `<div class="bench-queue-tools"><span>连续审阅 · ${esc(current.task_id)} · 待审 ${rows.length} 题</span>
      <button class="btn xs secondary" data-queue-prev ${disabled(!rows.length)}>上一题 K</button>
      <button class="btn xs secondary" data-queue-next ${disabled(!rows.length)}>下一题 J</button>
      <button class="text-btn" data-queue-exit>返回批次</button></div>`;
    if (el.dataset.queueMarkup === html && el.childElementCount) return;
    el.dataset.queueMarkup = html; el.innerHTML = html;
    el.querySelector("[data-queue-prev]").onclick = () => shiftQueue(-1);
    el.querySelector("[data-queue-next]").onclick = () => shiftQueue(1);
    el.querySelector("[data-queue-exit]").onclick = leaveQueue;
  }
  function syncQueue() { mountQueue(document.querySelector("[data-bench-queue]")); }
  function handleClick(event) {
    const btn = event.target.closest("button");
    if (!btn || btn.disabled) return;
    const d = btn.dataset, batch = selectedBatch();
    if (d.benchTab) { useTab(d.benchTab); return; }
    if ("retryBench" in d) { gradeOpenError = ""; draw(); void read(true); return; }
    if ("closeDialog" in d) { dialog.close(); return; }
    if (d.inspectTask) { openDetails(tasks.get(d.inspectTask)); return; }
    if (d.grade) { beginGrade(batch,batch?.items.find(i => i.task_id === d.grade)); return; }
    if ("openBatchRun" in d) { void openRun(d.openBatchRun,false); return; }
    if ("enterQueue" in d) { const row = batch.items.find(i => gates.has(i.status) && i.job_id && !i.cancel_pending); if (row) void openRun(row.job_id,true); return; }
    if ("stopBatch" in d) { void write(async () => saveBatch(await live().post(root+"/batches/"+path(batch.id)+"/stop",{}))); return; }
    if ("startBatch" in d) { void start([...selected]); return; }
    if (d.quickSingle) { void start([d.quickSingle]); return; }
    if ("rerunFailed" in d) { void start(rowsToIds(batch.items.filter(mayRerun))); return; }
    if ("rerunGroup" in d) { void start(rowsToIds(batch.items.filter(row => keyOf(row.task_id) === drill))); return; }
    if (d.drill) drill = d.drill === drill ? "" : d.drill;
    if ("category" in d) category = d.category;
    if ("togglePaired" in d) paired = !paired;
    if ("selectVisible" in d) { for (const t of visible()) selected.add(t.id); preset = ""; }
    if ("clearSelected" in d) { selected.clear(); preset = ""; }
    if (d.preset) {
      preset = d.preset;
      selected = new Set(preset === "single" ? catalog.tasks.slice(0,1).map(t => t.id) : tasksFor(catalog.suites.find(s => s.id === preset)));
    }
    if (tab === "gallery") saveGallery();
    draw();
  }
  function init(el) {
    if (el === container) return;
    container = el;
    container.innerHTML = `<div class="bench-wrap"><div class="bench-inner"><header class="bench-header"><div>
      <small class="tiny mono" data-bench-description></small><h1>评测中心</h1></div><nav class="seg" aria-label="评测中心">
      ${Object.entries(tabs).map(([key,t]) => `<button data-bench-tab="${key}">${t}</button>`).join("")}</nav></header>
      <div data-bench-message role="alert" class="bench-tools bench-error" hidden><span></span><button class="btn xs secondary" data-retry-bench>重新加载</button></div>
      <div class="bench-content"></div></div></div><dialog class="bench-dialog" aria-label="题目与人工评分"></dialog>`;
    body = el.querySelector(".bench-content"); dialog = el.querySelector("dialog");
    container.addEventListener("click",handleClick);
    container.addEventListener("input",e => {
      if (e.target.matches("[data-bench-budget]")) {
        budgetDraft[e.target.name] = e.target.value;
        saveGallery();
        return;
      }
      if (e.target.id !== "bench-search" || e.isComposing) return;
      search = e.target.value;
      saveGallery();
      body.querySelector(".gallery-grid").innerHTML = renderCards();
      body.querySelector("#bench-count").textContent = `显示 ${visible().length} 题 · 已选 ${selected.size} 题 · 启动后使用当前配置的模型`;
    });
    container.addEventListener("change",e => {
      const input = e.target;
      if (input.dataset.pickTask) { const id=input.dataset.pickTask; if (input.checked) selected.add(id); else selected.delete(id); preset = ""; }
      else if (input.id === "bench-comp-filter") level = input.value;
      else if (input.id === "bench-mode-filter") mode = input.value;
      else if (input.id === "bench-batch") { useBatch(input.value); return; }
      else if (input.id === "bench-baseline") baselineId = input.value;
      else return;
      if (tab === "gallery") saveGallery();
      draw();
      if (input.id === "bench-baseline") void readComparison();
    });
    draw(); render();
    // 工作台也需看到在后台到达门禁的下一题。
    window.setInterval(() => { if (!document.hidden && (reviewId || (!container.hidden && tab !== "gallery"))) void read(); },3000);
  }
  document.addEventListener("keydown", e => {
      const el = document.querySelector("[data-bench-queue]");
      if (!el?.getClientRects().length || !reviewId || document.querySelector("dialog[open]") || e.defaultPrevented ||
          e.altKey || e.ctrlKey || e.metaKey || e.isComposing || e.target.closest("input,select,textarea,[contenteditable]")) return;
      const k = e.key.toLowerCase();
      if (k === "j" || k === "k") { e.preventDefault(); shiftQueue(k === "j" ? 1 : -1); }
    });
  return {init,render,mountQueue};
})();
