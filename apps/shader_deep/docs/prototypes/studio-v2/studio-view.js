"use strict";

// 核心一级工作区：Studio 工作台（完整集成第二轮审阅全部优化项）
// 涵盖：局部探针双串联与片段晋升、控制面连败升级护栏、历史候选防误操作锁与回滚选择器、
// 终态与回放节点状态分离、抽屉三档高度伸缩、驾驶舱折叠、手风琴开合状态保持、Studio↔Lab 双向回流。
window.SDSTUDIO = (function () {
  const {
    esc, fmt, fmtTime, state, records, currentRun, pendingRuns, isPendingRun,
    selectRun, getArtifact, getPoint, openArtifactModal, emit, toast,
    DIM_LABELS, VERDICT_LABELS, ROUTE_SPECS, TARGETS, PARAMETERIZED_SPHERE_GLSL,
  } = window.SD;

  let container = null;
  let savedInspector = null;

  const accOpen = (id) => (state.openAccordions.has(id) ? "open" : "");

  function highlightGlsl(line) {
    let s = esc(line);
    const cmtIdx = s.indexOf("//");
    let code = s, cmt = "";
    if (cmtIdx >= 0) { code = s.slice(0, cmtIdx); cmt = `<span class="glsl-cmt">${s.slice(cmtIdx)}</span>`; }
    code = code
      .replace(/\b(uniform|const|void|in|out|inout|return|if|else|for|while|struct)\b/g, '<span class="glsl-kw">$1</span>')
      .replace(/\b(float|int|bool|vec2|vec3|vec4|mat2|mat3|mat4)\b/g, '<span class="glsl-type">$1</span>')
      .replace(/\b(\d+\.\d+|\d+)\b/g, '<span class="glsl-num">$1</span>');
    return code + cmt;
  }

  function simpleLineDiff(oldText, newText) {
    const a = oldText.split(/\r?\n/);
    const b = newText.split(/\r?\n/);
    const setA = new Set(a.map((l) => l.trim()));
    const setB = new Set(b.map((l) => l.trim()));
    const rows = [];
    let ln = 1;
    for (const line of b) {
      const added = line.trim() && !setA.has(line.trim());
      rows.push({ kind: added ? "add" : "same", ln: ln++, text: line });
    }
    const removed = a.filter((l) => l.trim() && !setB.has(l.trim())).slice(0, 12);
    if (removed.length) {
      rows.unshift(...removed.map((text) => ({ kind: "del", ln: "−", text })));
    }
    return rows;
  }

  function toneForRun(r) {
    if (r.phase === "gate_a" || r.phase === "gate_b") return "wait";
    if (r.phase === "blocked") return "error";
    if (r.phase === "delivered" || r.phase === "completed") return "done";
    return "plain";
  }

  function renderSidebar() {
    const all = [...records.values()];
    const q = state.runSearch.trim().toLowerCase();
    const match = (r) => !q || `${r.title} ${r.run} ${r.outcome}`.toLowerCase().includes(q);
    const pending = all.filter((r) => isPendingRun(r) && match(r));
    const workflows = all.filter((r) => !isPendingRun(r) && (r.kind === "workflow" || r.kind === "live") && match(r));
    const drafts = all.filter((r) => !isPendingRun(r) && (r.kind === "draft" || r.kind === "batch") && match(r)).reverse();

    const itemHtml = (r) => {
      const children = all.filter((c) => c.parent === r.run);
      const active = state.activeRunId === r.run;
      return `
        <div>
          <button type="button" class="run-item" data-pick-run="${esc(r.run)}" aria-current="${active}" title="${esc(r.title)} · ${esc(r.outcome)}">
            <div class="run-item-top">
              <span class="run-item-title">${esc(r.title)}</span>
              <span class="pill tone-${toneForRun(r)}">${esc(r.outcome)}</span>
            </div>
            <div class="run-item-meta">
              <span class="run-item-tag">${esc(r.run)}</span>
              <span>${esc(TARGETS[r.target]?.label || r.target)}</span>
            </div>
          </button>
          ${children.length ? `<div class="run-child-list">${children.map((c) => `
            <button type="button" class="run-child-btn" data-pick-run="${esc(c.run)}" aria-current="${state.activeRunId === c.run}" title="${esc(c.title)}">
              <span>↳ ${esc(TARGETS[c.target]?.label || c.target)}</span>
              <span class="tiny mono">${esc(c.run.slice(-6))}</span>
            </button>`).join("")}</div>` : ""}
        </div>`;
    };

    const showPending = state.runFilter === "all" || state.runFilter === "pending";
    const showWorkflow = state.runFilter === "all" || state.runFilter === "workflow";
    const showDraft = state.runFilter === "all" || state.runFilter === "draft";

    return `
      <aside class="studio-sidebar" aria-label="运行与待处理列表">
        <div class="sidebar-head">
          <div class="sidebar-title-row">
            <h2>运行列表</h2>
            <button type="button" class="text-btn" data-open-new>＋ 新建</button>
          </div>
          <input type="search" class="sidebar-search" id="studio-run-search" value="${esc(state.runSearch)}" placeholder="搜索标题、状态或 run-id">
          <div class="sidebar-filters">
            ${[["all", "全部"], ["pending", `待处理 (${pendingRuns().length})`], ["workflow", "工作流"], ["draft", "新建/批次"]]
              .map(([k, lbl]) => `<button type="button" class="chip-filter" data-run-filter="${k}" aria-pressed="${state.runFilter === k}">${lbl}</button>`)
              .join("")}
          </div>
        </div>
        <div class="sidebar-list">
          ${showPending && pending.length ? `<div><div class="run-group-head urgent"><span>等待人工处理</span><span class="mono">${pending.length}</span></div>${pending.map(itemHtml).join("")}</div>` : ""}
          ${showWorkflow && workflows.length ? `<div><div class="run-group-head"><span>工作流记录</span><span class="mono">${workflows.length}</span></div>${workflows.map(itemHtml).join("")}</div>` : ""}
          ${showDraft && drafts.length ? `<div><div class="run-group-head"><span>本地任务 / 测试批次</span><span class="mono">${drafts.length}</span></div>${drafts.map(itemHtml).join("")}</div>` : ""}
          ${!pending.length && !workflows.length && !drafts.length ? `<p class="tiny" style="padding:12px">没有匹配的运行记录。</p>` : ""}
        </div>
      </aside>
    `;
  }

  function renderQueueBanner() {
    const q = state.reviewQueue;
    if (!q || !q.runIds.length) return "";
    const curIdx = q.runIds.indexOf(state.activeRunId);
    if (curIdx < 0) return "";
    const total = q.runIds.length;
    const pos = curIdx + 1;
    return `
      <div class="queue-banner">
        <div class="queue-banner-left">
          <span class="pill tone-active">连续审阅队列</span>
          <strong>批次 ${esc(q.batchId)} · 第 ${pos} / ${total} 题</strong>
          <span class="tiny">快捷键 <kbd>J</kbd> / <kbd>K</kbd> 切题，完成门禁决策后自动唤醒并跳至下一待审题</span>
        </div>
        <div class="queue-banner-actions">
          <button type="button" class="btn xs secondary" data-queue-step="-1" ${pos <= 1 ? "disabled" : ""}>‹ 上一题</button>
          <button type="button" class="btn xs secondary" data-queue-step="1" ${pos >= total ? "disabled" : ""}>下一题 ›</button>
          <button type="button" class="btn xs secondary" data-exit-queue>返回评测中心 ↗</button>
          <button type="button" class="btn xs secondary" data-dismiss-queue title="退出连续审阅队列">退出队列 ×</button>
        </div>
      </div>
    `;
  }

  // Item 3: 已晋升局部片段状态条
  function renderSnippetsBar(run) {
    const snippets = run.promotedSnippets || [];
    if (!snippets.length && run.currentScope !== "local") return "";
    return `
      <div class="snippets-bar">
        <span class="tiny" style="color:var(--mint);font-weight:600">局部隔离验证（verified_probes）：</span>
        ${snippets.map((s) => `<span class="snippet-chip">✓ ${esc(s.target)} · ${esc(s.digest)}</span>`).join("")}
        ${run.currentScope === "local" && run.activeProbe ? `<span class="pill tone-wait">正在验证局部探针：${esc(run.activeProbe.label)}${run.queuedProbes?.length ? `（后续排队 ${run.queuedProbes.length} 项）` : ""}</span>` : `<span class="tiny">已晋升片段将在整图生成中受依赖哈希核对并自动回流</span>`}
      </div>
    `;
  }

  // Item 7: 明确分离「运行终态」与「回放节点状态」
  function renderPipelineBar(run, point) {
    const row = run.events[state.cursor] || run.events.at(-1) || {};
    const endIdx = Math.max(0, run.events.length - 1);
    const isAtLatest = state.cursor === endIdx;
    const isReadonly = !run.interactive || !isAtLatest;
    const round = row.round ?? run.round ?? 0;
    const maxR = run.maxRounds || 4;
    const calls = row.remaining_model_calls ?? run.remainingCalls;
    const tokens = row.remaining_output_tokens ?? run.remainingTokens;
    const tokenLow = typeof tokens === "number" && tokens < 15000;

    const nearest = (run.stages || []).filter((s) => s.index <= state.cursor).at(-1);
    const stepsHtml = (run.stages || []).map((s, idx) => `
      ${idx > 0 ? '<span class="step-arrow" aria-hidden="true">›</span>' : ""}
      <button type="button" class="step-node ${s.tone || ""} ${s.micro ? "micro" : ""}" data-jump-point="${s.index}" aria-current="${s === nearest ? "step" : "false"}" title="${esc(s.title)} · ${esc(s.status)}">
        <span class="s-dot" aria-hidden="true"></span>
        <span>${esc(s.title)}</span>
      </button>
    `).join("");

    return `
      <header class="pipeline-bar">
        <div class="pipeline-top">
          <div class="pipeline-ident">
            <button type="button" class="icon-btn" data-toggle-sidebar title="${state.navCollapsed ? "展开运行列表" : "收起运行列表"}" aria-label="切换运行列表">${state.navCollapsed ? "☰" : "◧"}</button>
            <h1 title="${esc(run.title)}">${esc(run.title)}</h1>
            <span class="pill tone-${toneForRun(run)}" title="本运行整体状态">${run.interactive ? esc(run.outcome) : `终态：${esc(run.outcome)}`}</span>
            <div class="pipeline-meta">
              <span class="mono">${esc(run.run)}</span>
              ${run.width && run.height ? `<span class="sep">·</span><span class="mono">${run.width}×${run.height}</span>` : ""}
              ${run.frame != null ? `<span class="sep">·</span><span class="mono">t=${run.frame}s</span>` : ""}
              ${run.parent ? `<button type="button" class="text-btn" data-pick-run="${esc(run.parent)}">父工作流 ↗</button>` : ""}
            </div>
          </div>
          <div class="budget-cluster">
            ${calls != null ? `<span class="budget-chip">轮次 <b>${round}/${maxR}</b></span><span class="budget-chip">调用剩 <b>${calls}</b></span><span class="budget-chip ${tokenLow ? "low" : ""}">Token <b>${fmt(tokens)}</b></span>` : ""}
            ${run.phase === "delivered" && isAtLatest ? `<button type="button" class="btn xs success" data-export-delivery>导出交付包</button>` : ""}
            <button type="button" class="btn xs secondary" data-toggle-cockpit title="${state.cockpitCollapsed ? "展开右侧门禁驾驶舱" : "收起右侧驾驶舱以全宽看图"}">${state.cockpitCollapsed ? "◂ 展开驾驶舱" : "收起驾驶舱 ▸"}</button>
          </div>
        </div>

        <div class="pipeline-track-row">
          <nav class="pipeline-steps" id="pipeline-steps" aria-label="阶段流转">${stepsHtml}</nav>
          <button type="button" class="btn xs secondary" data-toggle-play ${(run.stages || []).length < 2 ? "disabled" : ""}>${state.playing ? "Ⅱ 暂停" : "▷ 回放"}</button>
        </div>

        ${isReadonly ? `
          <div class="replay-banner">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <span>${run.interactive ? "时间旅行回放（历史节点只读）" : "历史运行回放（只读）"} · REV ${row.revision ?? state.cursor + 1} · ${fmtTime(row.time)}</span>
              <span class="pill tone-${point.tone || "plain"}">此节点状态：${esc(point.status)}</span>
            </div>
            ${!isAtLatest ? `<button type="button" class="text-btn" data-jump-point="${endIdx}">${run.interactive ? "回到当前活跃门禁 →" : "跳到最终交付节点 →"}</button>` : `<span class="tiny">当前位于最终快照</span>`}
          </div>
        ` : ""}
      </header>
    `;
  }

  function collectOverlays(run) {
    const row = run.events[state.cursor] || {};
    const list = [];
    if (row.observation && run.anchors) {
      for (const a of run.anchors) {
        if (a.region) list.push({ label: a.question, rect: a.region, kind: "参考锚点" });
      }
    }
    const rev = getArtifact(run, state.cursor, "review")?.body;
    for (const s of rev?.evidence?.samples || []) {
      if (s.reference?.region && s.rendered?.region) {
        list.push({
          label: s.label,
          rect: s.reference.region,
          other: s.rendered.region,
          kind: "成对采样",
          deltaL: (s.rendered.mean_luma - s.reference.mean_luma).toFixed(2),
          deltaRgb: s.rendered.mean_rgb.map((v, i) => (v - s.reference.mean_rgb[i]).toFixed(1)).join(", "),
        });
      }
    }
    const diag = getArtifact(run, state.cursor, "diagnosis")?.body;
    for (const p of diag?.protected_regions || []) {
      if (p.region) list.push({ label: `容差 ${p.tolerance}`, rect: p.region, kind: "保护区" });
    }
    return list;
  }

  function imageSources(run) {
    const out = [];
    const row = run.events[state.cursor] || {};
    const baseCand = state.baselineCandidateId && run.candidates?.[state.baselineCandidateId];
    const refDoc = baseCand ? run.documents[baseCand.prefix + "preview"] : getArtifact(run, state.cursor, "reference");
    if (refDoc?.body) out.push({ src: refDoc.body, label: baseCand ? `基线 R${baseCand.round}·${baseCand.native}` : "固定参考图" });

    const curCand = row.candidate && run.candidates?.[row.candidate];
    if (curCand) {
      const p = run.documents?.[curCand.prefix + "preview"];
      if (p?.body) out.push({ src: p.body, label: `${run.currentScope === "local" ? "局部候选" : "当前"} R${curCand.round}·${curCand.native}` });
    } else if (run.documents?.renderedInput?.body) {
      out.push({ src: run.documents.renderedInput.body, label: "待评审渲染图" });
    }
    return out;
  }

  function renderVisualStage(run) {
    if (run.phase === "gate_a" && run.comparisonItems && state.cursor === run.events.length - 1) {
      const refSrc = run.documents?.reference?.body || "";
      return `
        <section class="card visual-card">
          <div class="card-head">
            <h2>双方案并行对照（同一冻结标准）</h2>
            <button type="button" class="btn xs secondary" data-clear-compare>返回单图检视</button>
          </div>
          <div class="compare-trio">
            <article class="compare-card">
              <img src="${refSrc}" alt="固定参考图">
              <div class="compare-card-body">
                <h4>固定参考图</h4>
                <p class="tiny">${run.width} × ${run.height} px · 基准原图</p>
              </div>
            </article>
            ${run.comparisonItems.map((it) => `
              <article class="compare-card ${it.major === 0 ? "winner" : ""}">
                <img src="${it.preview}" alt="${esc(it.label)}">
                <div class="compare-card-body">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
                    <h4>${esc(it.label)}</h4>
                    <span class="pill tone-${it.major === 0 ? "done" : "wait"}">${it.major} 重大 · ${it.minor} 轻微</span>
                  </div>
                  <p class="tiny">${esc(it.summary)}</p>
                  <button type="button" class="btn sm ${it.major === 0 ? "success" : "primary"}" data-select-comparison="${esc(it.id)}">采用此候选进入门禁 B →</button>
                </div>
              </article>
            `).join("")}
          </div>
        </section>
      `;
    }

    const row = run.events[state.cursor] || {};
    const curCand = row.candidate && run.candidates?.[row.candidate];
    const priorIds = [...new Set(run.events.slice(0, state.cursor + 1).map((e) => e.candidate).filter((id) => id && id !== row.candidate && run.candidates?.[id]))];
    const baselineSelect = priorIds.length && curCand ? `
      <label class="tiny" style="display:inline-flex;align-items:center;gap:6px">
        左侧基线
        <select id="studio-baseline-select">
          <option value="">固定参考图</option>
          ${priorIds.map((id) => {
            const c = run.candidates[id];
            return `<option value="${esc(id)}" ${state.baselineCandidateId === id ? "selected" : ""}>R${c.round}·${c.native}${row.best === id ? "（最佳）" : ""}</option>`;
          }).join("")}
        </select>
      </label>` : "";

    const latestIdx = run.events.length - 1;
    const seen = new Set();
    const films = (run.films || []).map((idx) => {
      const cid = run.events[idx]?.candidate;
      const c = cid && run.candidates?.[cid];
      if (!c || seen.has(`${idx}-${cid}`)) return "";
      seen.add(`${idx}-${cid}`);
      const thumb = run.documents?.[c.prefix + "preview"]?.body || "";
      const tagClass = c.regressions ? "has-reg" : c.major === 0 ? "ok" : "";
      const isHist = run.interactive && idx < latestIdx;
      const tagText = c.regressions ? `${c.regressions} 回归` : c.major === 0 ? "0 重大 ✓" : `${c.major} 重大`;
      return `
        <button type="button" class="film-btn" data-jump-point="${idx}" aria-pressed="${state.cursor === idx}">
          <img src="${thumb}" alt="R${c.round} ${c.native}">
          <div class="film-meta">
            <b>${isHist ? "历史 " : ""}R${c.round} · ${c.native}</b>
            <small class="${tagClass}">${tagText}</small>
          </div>
        </button>`;
    }).join("");

    const sources = imageSources(run);
    const hasCode = Boolean(getArtifact(run, state.cursor, "code") || run.documents?.finalCode);

    return `
      <section class="card visual-card">
        <div class="card-head">
          <h2>视觉检验台 ${run.currentScope === "local" ? `<span class="pill tone-active">局部隔离视图</span>` : ""}</h2>
          <div class="inspector-toolbar-group">
            ${baselineSelect}
            ${hasCode ? `<button type="button" class="btn xs secondary" data-open-in-lab>在 GLSL 沙盒中调参并回流 →</button>` : ""}
          </div>
        </div>
        ${sources.length ? `<shader-inspector-v2 id="studio-inspector"></shader-inspector-v2>` : `<p class="tiny" style="padding:18px">当前节点尚无可展示的图像制品。</p>`}
        ${films ? `<div class="filmstrip"><span class="tiny">候选胶片带（点击历史版本可测试回滚护栏）</span>${films}</div>` : ""}
      </section>
    `;
  }

  function renderStructuredArtifacts(run) {
    const els = getArtifact(run, state.cursor, "elements")?.body || [];
    const feats = getArtifact(run, state.cursor, "features")?.body || [];
    const rels = getArtifact(run, state.cursor, "relations")?.body || [];
    const mechs = getArtifact(run, state.cursor, "mechanisms")?.body || [];
    const sketches = getArtifact(run, state.cursor, "sketches")?.body || [];
    const rev = getArtifact(run, state.cursor, "review")?.body;
    const featMap = new Map(feats.map((f) => [f.id, f]));

    let body = "";
    if (state.artifactSubTab === "efr") {
      if (!els.length) body = `<p class="tiny">当前节点尚未发布观察包（E/F/R）。</p>`;
      else {
        body = `
          <div class="efr-grid">
            ${els.map((e) => `
              <article class="efr-card">
                <div class="efr-card-head"><span class="efr-id">${esc(e.id)}</span><strong>${esc(e.name)}</strong><span class="tiny">${esc(e.region)}</span></div>
                ${(e.feature_ids || []).map((fid) => `<div class="efr-feature"><b>${esc(fid)}</b>${esc(featMap.get(fid)?.description || "")}</div>`).join("")}
              </article>
            `).join("")}
          </div>
          ${rels.length ? `<div class="rel-list">${rels.map((r) => `<div class="rel-row"><span class="efr-id">${esc(r.id)}</span><span class="mono tiny">[${(r.participants || []).join(", ")}]</span><span>${esc(r.description)}</span></div>`).join("")}</div>` : ""}
        `;
      }
    } else if (state.artifactSubTab === "ms") {
      if (!sketches.length && !mechs.length) body = `<p class="tiny">当前节点尚未发布规划包（M/S）。</p>`;
      else {
        body = `
          <div class="efr-grid">
            ${sketches.map((s) => `
              <article class="efr-card">
                <div class="efr-card-head"><span class="efr-id">${esc(s.id)}</span><strong>${esc(s.name)}</strong></div>
                <p class="tiny">${esc(s.composition || "整图组合方案")}</p>
                ${s.alternatives?.length ? `<p class="tiny" style="color:var(--violet)">含 ${s.alternatives.length} 项局部备选：${esc(s.alternatives[0].reason)}</p>` : ""}
              </article>
            `).join("")}
            ${mechs.slice(0, 6).map((m) => `
              <article class="efr-card">
                <div class="efr-card-head"><span class="efr-id">${esc(m.id)}</span><strong>${esc(m.name)}</strong></div>
                <p class="tiny">${esc(m.method || m.description || "")}</p>
              </article>
            `).join("")}
          </div>
        `;
      }
    } else {
      const samples = rev?.evidence?.samples || [];
      if (!rev) body = `<p class="tiny">当前节点尚无独立视觉评审报告。</p>`;
      else {
        body = `
          <p style="font-size:12.5px;margin-bottom:10px;color:var(--ink-2)">${esc(rev.submission?.summary || "")}</p>
          ${samples.length ? `
            <table class="data-table">
              <thead><tr><th>成对像素样区</th><th>参考亮度</th><th>候选亮度</th><th>ΔLuma</th><th>ΔRGB</th></tr></thead>
              <tbody>
                ${samples.map((s) => {
                  const dL = (s.rendered.mean_luma - s.reference.mean_luma).toFixed(1);
                  const dRgb = s.rendered.mean_rgb.map((v, i) => (v - s.reference.mean_rgb[i]).toFixed(1)).join(", ");
                  return `<tr><td>${esc(s.label)}</td><td class="mono">${s.reference.mean_luma.toFixed(1)}</td><td class="mono">${s.rendered.mean_luma.toFixed(1)}</td><td class="mono" style="color:${Math.abs(Number(dL)) > 8 ? "var(--amber)" : "var(--mint)"}">${dL}</td><td class="mono">${dRgb}</td></tr>`;
                }).join("")}
              </tbody>
            </table>` : `<p class="tiny">本次评审未附带像素样区数据。</p>`}
        `;
      }
    }

    return `
      <div class="code-toolbar">
        <div class="seg">
          <button type="button" data-art-sub="efr" aria-pressed="${state.artifactSubTab === "efr"}">观察 E/F/R 树 (${els.length}/${feats.length}/${rels.length})</button>
          <button type="button" data-art-sub="ms" aria-pressed="${state.artifactSubTab === "ms"}">规划 M/S 方案 (${mechs.length}/${sketches.length})</button>
          <button type="button" data-art-sub="review" aria-pressed="${state.artifactSubTab === "review"}">评审像素测量</button>
        </div>
        <button type="button" class="text-btn" data-view-raw-art>查看原始 JSON ↗</button>
      </div>
      ${body}
    `;
  }

  function renderCodeTab(run) {
    const doc = getArtifact(run, state.cursor, "code") || run.documents?.shaderSource;
    if (!doc?.body) return `<p class="tiny">当前节点尚无候选 GLSL 源码。</p>`;
    const prevDoc = run.documents?.["candidate1-code"] && run.documents["candidate1-code"].body !== doc.body ? run.documents["candidate1-code"] : null;
    const rows = state.codeDiffMode && prevDoc
      ? simpleLineDiff(prevDoc.body, doc.body)
      : doc.body.split(/\r?\n/).map((text, i) => ({ kind: "same", ln: i + 1, text }));

    return `
      <div class="code-toolbar">
        <div class="inspector-toolbar-group">
          <span class="mono tiny">${esc(doc.path || "candidate.glsl")}</span>
          ${prevDoc ? `<button type="button" class="btn xs secondary" data-toggle-diff aria-pressed="${state.codeDiffMode}">${state.codeDiffMode ? "✓ 显示与 R1 差异" : "对比 R1 差异 Diff"}</button>` : ""}
        </div>
        <div class="inspector-toolbar-group">
          <button type="button" class="btn xs secondary" data-copy-glsl>复制 GLSL</button>
          <button type="button" class="btn xs primary" data-open-in-lab>在 GLSL 沙盒中打开 →</button>
        </div>
      </div>
      <div class="code-box">
        ${rows.map((r) => `<div class="code-line ${r.kind === "add" ? "diff-add" : r.kind === "del" ? "diff-del" : ""}"><span class="code-ln">${r.ln}</span><span class="code-src">${highlightGlsl(r.text)}</span></div>`).join("")}
      </div>
    `;
  }

  function renderIoTab(run, point) {
    const col = (label, keys) => {
      const docs = (keys || []).map((k) => [k, getArtifact(run, state.cursor, k)]).filter(([, d]) => d);
      return `
        <div class="io-col">
          <h3><span>${label}</span><span class="mono">${docs.length}</span></h3>
          ${docs.length ? docs.map(([k, d]) => `
            <button type="button" class="file-row" data-open-file="${esc(k)}">
              <span class="file-badge">${esc(d.kind)}</span>
              <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(d.title)}</span>
              <span class="tiny" style="margin-left:auto">↗</span>
            </button>`).join("") : `<p class="tiny">暂无文件</p>`}
        </div>`;
    };

    const row = run.events[state.cursor] || {};
    const handoffs = [];
    if (row.observation) handoffs.push({ target: "planning", label: "用此观察包进入规划 →" });
    if (row.planning) handoffs.push({ target: "generation", label: "用此规划包进入生成 →" });
    if (row.candidate) handoffs.push({ target: "review", label: "用此候选发起独立评审 →" });

    return `
      <div class="io-grid">${col("阶段输入", point.inputs)}${col("阶段输出", point.outputs)}</div>
      ${handoffs.length ? `
        <div class="handoff-strip">
          <span class="tiny">内联任务衔接（在抽屉中配置，不丢失当前画面）</span>
          <div class="inspector-toolbar-group">
            ${handoffs.map((h) => `<button type="button" class="btn xs secondary" data-handoff-target="${h.target}">${h.label}</button>`).join("")}
          </div>
        </div>` : ""}
    `;
  }

  function renderEventsTab(run) {
    const inF = (e) => {
      if (state.logFilter === "stages") return String(e.event).startsWith("stage_");
      if (state.logFilter === "gates") return e.event === "gate_submitted";
      if (state.logFilter === "errors") return e.event === "stage_error" || e.phase === "blocked";
      return true;
    };
    const filtered = run.events.map((e, i) => [e, i]).filter(([e]) => inF(e));
    return `
      <div class="code-toolbar">
        <div class="seg">
          ${[["all", "全部"], ["stages", "阶段"], ["gates", "人工门禁"], ["errors", "异常"]].map(([k, lbl]) => `
            <button type="button" data-log-filter="${k}" aria-pressed="${state.logFilter === k}">${lbl}</button>
          `).join("")}
        </div>
        <span class="tiny mono">显示 ${filtered.length} / ${run.events.length} 条</span>
      </div>
      <table class="data-table">
        <thead><tr><th>时间</th><th>事件</th><th>阶段状态</th><th>版本</th></tr></thead>
        <tbody>
          ${filtered.map(([e, i]) => `
            <tr class="${i === state.cursor ? "selected" : ""}">
              <td class="mono">${fmtTime(e.time)}</td>
              <td><button type="button" class="text-btn" data-jump-point="${i}" style="color:${e.event === "stage_error" ? "var(--red)" : "var(--ink)"}">${esc(e.label || e.stage || e.event)}</button></td>
              <td class="mono tiny">${esc(e.phase || "—")}</td>
              <td class="mono tiny">r${e.revision ?? i + 1}</td>
            </tr>`).join("")}
        </tbody>
      </table>
    `;
  }

  // Item 6: 底部抽屉三档高度控制
  function renderDrawer(run, point) {
    const tabs = [
      ["artifacts", "结构化制品"],
      ["code", "GLSL & Diff"],
      ["io", "输入 / 输出与衔接"],
      ["events", `事件追踪 (${run.events.length})`],
    ];
    let body = "";
    if (state.drawerTab === "artifacts") body = renderStructuredArtifacts(run);
    else if (state.drawerTab === "code") body = renderCodeTab(run);
    else if (state.drawerTab === "io") body = renderIoTab(run, point);
    else body = renderEventsTab(run);

    return `
      <section class="card drawer-card">
        <div class="drawer-header">
          <div class="seg" role="tablist">
            ${tabs.map(([k, lbl]) => `<button type="button" data-drawer-tab="${k}" aria-pressed="${state.drawerTab === k}">${lbl}</button>`).join("")}
          </div>
          <div class="inspector-toolbar-group">
            <span class="tiny mono">高度 (D)：</span>
            <div class="seg" role="group" aria-label="抽屉高度切换">
              <button type="button" data-drawer-size="collapsed" aria-pressed="${state.drawerSize === "collapsed"}">收起 ▾</button>
              <button type="button" data-drawer-size="normal" aria-pressed="${state.drawerSize === "normal"}">标准</button>
              <button type="button" data-drawer-size="expanded" aria-pressed="${state.drawerSize === "expanded"}">高视图 ▴</button>
            </div>
          </div>
        </div>
        <div class="drawer-body">${body}</div>
      </section>
    `;
  }

  // Item 3: 门禁 A 支持双局部探针串联 (probes max_length=2) 与隔离上下文配置
  function renderGateACockpit(run, overlays) {
    const isLive = run.interactive && state.cursor === run.events.length - 1;
    const sketches = getArtifact(run, state.cursor, "sketches")?.body || [];
    const s0 = sketches[0] || { id: "S1", name: "整图方案 S1", alternatives: [], risk_probes: [] };
    const probesList = s0.risk_probes || [{ probe_id: 0, target_ids: ["F5"], reason: "高光贴缘验证" }];
    const criteria = run.criteriaDraft || getArtifact(run, state.cursor, "draft")?.body || { dimensions: [] };
    const calls = run.events[state.cursor]?.remaining_model_calls ?? run.remainingCalls ?? 0;
    const canCompare = calls >= 6;
    const reg = run.probeRegion || { left: 78, top: 44, right: 245, bottom: 180 };

    return `
      <div class="cockpit-scroll">
        <div class="verdict-banner warn">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <strong>确认路线并冻结 V2 评审标准</strong>
            <span class="pill tone-wait">门禁 A</span>
          </div>
          <p class="tiny">核对观察缺口后，选择整图生成、1～2 项高风险局部隔离试验，或并行对照两套路线。</p>
        </div>

        <details class="accordion" data-acc-id="gatea-route" ${accOpen("gatea-route")}>
          <summary><span>1. 路线与方案选择</span><span class="tiny mono">${esc(s0.id)}</span></summary>
          <div class="accordion-body">
            <div class="seg" style="width:100%">
              <button type="button" style="flex:1" data-gate-a-tab="generate_scene" aria-pressed="${state.gateATab === "generate_scene"}">整图生成</button>
              <button type="button" style="flex:1" data-gate-a-tab="run_probe" aria-pressed="${state.gateATab === "run_probe"}">局部试验</button>
              <button type="button" style="flex:1" data-gate-a-tab="compare_plans" aria-pressed="${state.gateATab === "compare_plans"}">双方案对照</button>
            </div>

            <div class="sketch-preview-card">
              <strong>${esc(s0.id)} · ${esc(s0.name)}</strong>
              <p class="tiny">${esc(s0.composition || "单 Pass 整图组合方案")}</p>
              ${s0.gaps?.length ? `<p class="tiny" style="color:var(--amber)">方案缺口：${esc(s0.gaps[0].description)}</p>` : ""}
            </div>

            ${state.gateATab === "run_probe" ? `
              <div class="field">
                <label for="gate-a-probe-1">第 1 项高风险探针（必选）</label>
                <select id="gate-a-probe-1">
                  ${probesList.map((p) => `<option value="${p.probe_id}" ${Number(state.probeFirstId) === p.probe_id ? "selected" : ""}>#${p.probe_id} · ${esc(p.target_ids.join("、"))} · ${esc(p.reason)}</option>`).join("")}
                </select>
              </div>
              ${probesList.length > 1 ? `
                <div class="field">
                  <label for="gate-a-probe-2">第 2 项串联探针（可选 · 首项晋升后自动进入）</label>
                  <select id="gate-a-probe-2">
                    <option value="">只验证第 1 项</option>
                    ${probesList.filter((p) => p.probe_id !== Number(state.probeFirstId)).map((p) => `<option value="${p.probe_id}" ${String(p.probe_id) === String(state.probeSecondId) ? "selected" : ""}>#${p.probe_id} · ${esc(p.target_ids.join("、"))} · ${esc(p.reason)}</option>`).join("")}
                  </select>
                </div>` : ""}
              <div class="field">
                <label for="gate-a-probe-ctx">局部隔离上下文（_ProbeDecision）</label>
                <select id="gate-a-probe-ctx">
                  <option value="crop" ${state.probeContextMode === "crop" ? "selected" : ""}>原图同坐标窗口裁剪对照</option>
                  <option value="solid" ${state.probeContextMode === "solid" ? "selected" : ""}>纯色隔离底板（solid_rgba）</option>
                  <option value="proxy" ${state.probeContextMode === "proxy" ? "selected" : ""}>代理上下文说明（proxy_context）</option>
                </select>
              </div>
              ${state.probeContextMode === "solid" ? `
                <div class="field" style="grid-template-columns:auto 1fr;align-items:center;gap:8px">
                  <input type="color" id="gate-a-solid-col" value="${esc(state.probeSolidColor)}" aria-label="纯色隔离底色">
                  <span class="tiny mono">solid_rgba 隔离底色：${esc(state.probeSolidColor)} (alpha=1.0)</span>
                </div>` : ""}
              ${state.probeContextMode === "proxy" ? `
                <input type="text" id="gate-a-proxy-txt" value="${esc(state.probeProxyText)}" placeholder="填写局部代理上下文描述…">` : ""}
              <div class="sketch-preview-card">
                <div style="display:flex;justify-content:space-between;align-items:center">
                  <span class="tiny">试验目标框 target_region</span>
                  <button type="button" class="btn xs secondary" data-start-canvas-box>在左图框选区域</button>
                </div>
                <code class="tiny" style="color:var(--amber)">{"left":${reg.left},"top":${reg.top},"right":${reg.right},"bottom":${reg.bottom}}</code>
              </div>
            ` : ""}

            ${state.gateATab === "compare_plans" ? `
              <div class="sketch-preview-card">
                <div><strong>路线 A</strong>：<span class="tiny">${esc(s0.id)} · 默认组合</span></div>
                <div><strong>路线 B</strong>：<span class="tiny">${esc(s0.id)} · 备选 1（解析距离场月牙高光）</span></div>
                <p class="tiny" style="color:${canCompare ? "var(--mint)" : "var(--red)"}">${canCompare ? `剩余调用 ${calls} ≥ 6，满足并行生成与独立评审门槛。` : "剩余调用不足 6 次，无法启动双方案对照。"}</p>
              </div>
            ` : ""}
          </div>
        </details>

        <details class="accordion" data-acc-id="gatea-criteria" ${accOpen("gatea-criteria")}>
          <summary><span>2. V2 六维评审标准（冻结前可微调）</span><span class="tiny">防冲突校验</span></summary>
          <div class="accordion-body">
            ${(criteria.dimensions || []).map((dim) => {
              if (!dim._items) {
                dim._items = (dim.required_checks || []).map((text) => ({ text, enabled: true }));
              }
              return `
              <div class="criteria-dim">
                <div class="criteria-dim-head">
                  <span>${esc(DIM_LABELS[dim.id] || dim.id)}</span>
                  <span class="tiny mono">必查 ${(dim.required_checks || []).length} · 排除 ${(dim.excluded_checks || []).length}</span>
                </div>
                ${dim._items.map((it, ci) => `
                  <label class="criteria-check-row ${it.enabled ? "" : "is-disabled"}">
                    <input type="checkbox" ${it.enabled ? "checked" : ""} ${isLive ? "" : "disabled"} data-criteria-toggle="${dim.id}:${ci}">
                    <span>${esc(it.text)}</span>
                  </label>`).join("")}
                ${(dim.excluded_checks || []).map((c) => `<div class="tiny">排除：${esc(c)}</div>`).join("")}
                ${isLive ? `<div class="criteria-add-row"><input type="text" placeholder="追加必查项（回车提交）…" aria-label="向 ${esc(DIM_LABELS[dim.id] || dim.id)} 追加必查项" data-criteria-input="${dim.id}"><button type="button" class="btn xs secondary" data-criteria-add="${dim.id}">追加</button></div>` : ""}
              </div>
            `;
            }).join("")}
            ${isLive ? `
              <div class="criteria-add-row" style="margin-top:4px">
                <input type="text" id="gate-a-redraft-reason" aria-label="重新草拟评审标准原因" placeholder="如需重拟标准，请填写原因（回车提交）…">
                <button type="button" class="btn xs secondary" data-action-retry-criteria>重拟标准</button>
              </div>` : ""}
          </div>
        </details>

        ${overlays.length ? `
          <details class="accordion" data-acc-id="gatea-anchors" ${accOpen("gatea-anchors")}>
            <summary><span>3. 观察测量锚点（点击定位左图）</span><span class="tiny mono">${overlays.length}</span></summary>
            <div class="accordion-body">
              ${overlays.slice(0, 8).map((o, i) => `
                <button type="button" class="anchor-item" data-locate-overlay="${i}">
                  <span>${esc(o.kind)} · ${esc(o.label)}</span>
                  <span class="tiny mono">定位 ↗</span>
                </button>`).join("")}
            </div>
          </details>` : ""}
      </div>

      <div class="cockpit-footer">
        ${isLive ? `
          <button type="button" class="btn primary" style="flex:1" data-submit-gate-a ${state.gateATab === "compare_plans" && !canCompare ? "disabled" : ""}>
            ${state.gateATab === "compare_plans" ? "并行对照两套路线 →" : state.gateATab === "run_probe" ? `冻结并启动局部试验${state.probeSecondId !== "" ? "（2 项串联）" : ""} →` : "冻结标准并生成整图 →"}
          </button>
          <button type="button" class="btn secondary sm" data-archive-run>归档</button>
        ` : `<span class="tiny">历史门禁只读视图</span>`}
      </div>
    `;
  }

  // Items 3 & 4: 门禁 B 支持局部片段晋升、连败升级护栏、历史候选防误操作锁与显式回滚选择器
  function renderGateBCockpit(run, overlays) {
    const row = run.events[state.cursor] || {};
    const latestIdx = run.events.length - 1;
    const isAtLatest = state.cursor === latestIdx;
    const isViewingHistoricalOnLive = run.interactive && !isAtLatest;
    const isLive = run.interactive && isAtLatest;
    const isLocalScope = run.currentScope === "local";

    const c = row.candidate && run.candidates?.[row.candidate];
    const rev = getArtifact(run, state.cursor, "review")?.body;
    const diag = getArtifact(run, state.cursor, "diagnosis")?.body;
    const issues = rev?.submission?.issues || [];
    const majors = issues.filter((x) => x.severity === "major");
    const minors = issues.filter((x) => x.severity === "minor");
    const unassessed = rev?.submission?.unassessed || [];
    const verdictTone = !c ? "warn" : c.major === 0 ? "ok" : "warn";

    const findOverlayForIssue = (iss) => {
      const m = String(iss.region || "").match(/[（(]\s*(\d+)\s*[,，]\s*(\d+)\s*[)）]/);
      if (!m) return -1;
      const x = Number(m[1]), y = Number(m[2]);
      return overlays.findIndex((o) => o.kind === "成对采样" && o.rect.left <= x && x < o.rect.right && o.rect.top <= y && y < o.rect.bottom);
    };

    const uniformsList = run.declaredUniforms || ["uRadius", "uTopDepth", "uSpecPower", "uRimStrength", "uShadowAlpha"];
    const escalations = isLive ? (run.escalations || []) : [];

    // 收集可回滚的历史已评审候选
    const rollbackCandidates = [...new Set(run.events.slice(0, latestIdx).map((e) => e.candidate).filter((id) => id && id !== row.candidate && run.candidates?.[id]))]
      .map((id) => ({ id, ...run.candidates[id] }));

    return `
      <div class="cockpit-scroll">
        <div class="verdict-banner ${verdictTone}">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
            <strong>${isLocalScope ? `局部探针评审 · ${esc(run.activeProbe?.label || "")}` : esc(VERDICT_LABELS[rev?.verdict] || "候选审核中")}</strong>
            <span class="pill tone-${c?.major === 0 ? "done" : "wait"}">${c ? `R${c.round} · ${c.native}` : "门禁 B"}</span>
          </div>
          ${c ? `
            <div class="verdict-counts">
              <span><b>${c.major}</b> 重大</span>
              <span><b>${c.minor}</b> 轻微</span>
              <span style="color:${c.regressions ? "var(--red)" : "inherit"}"><b>${c.regressions}</b> 回归</span>
              <span><b>${unassessed.length}</b> 待补证</span>
            </div>` : ""}
        </div>

        ${c?.regressionKeys?.length ? `<div class="reg-alert">⚠ 已匹配项出现回归：${c.regressionKeys.map(esc).join("、")}（建议优先回滚或保护该区）</div>` : ""}

        ${escalations.map((escItem) => `
          <div class="escalation-banner">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
              <strong>⚡ 控制面连败升级保护（escalation_routes）</strong>
              <span class="pill tone-wait no-dot">${esc(escItem.from)} → ${esc(escItem.to)}</span>
            </div>
            <span>${esc(escItem.reason)}</span>
            <div><button type="button" class="btn xs primary" data-apply-escalation="${esc(escItem.to)}">切换为升级路线：${esc(ROUTE_SPECS.find((r) => r.id === escItem.to)?.label || escItem.to)}</button></div>
          </div>
        `).join("")}

        ${majors.length ? `
          <details class="accordion" data-acc-id="gateb-major" ${accOpen("gateb-major")}>
            <summary><span>重大问题（点击定位画布样区）</span><span class="pill tone-wait no-dot">${majors.length}</span></summary>
            <div class="accordion-body">
              ${majors.map((x) => {
                const ovIdx = findOverlayForIssue(x);
                return `
                  <article class="issue-card major">
                    <div class="issue-card-top">
                      <strong>${esc(x.source_ref || x.dimension)} · ${esc(x.region || x.check)}</strong>
                      ${ovIdx >= 0 ? `<button type="button" class="text-btn" data-locate-overlay="${ovIdx}">定位 ↗</button>` : ""}
                    </div>
                    <dl class="issue-diff-dl">
                      <dt>参考</dt><dd>${esc(x.reference_observation)}</dd>
                      <dt>候选</dt><dd>${esc(x.rendered_observation)}</dd>
                    </dl>
                  </article>`;
              }).join("")}
            </div>
          </details>` : ""}

        ${minors.length ? `
          <details class="accordion" data-acc-id="gateb-minor" ${accOpen("gateb-minor")}>
            <summary><span>轻微差异</span><span class="pill tone-blue no-dot">${minors.length}</span></summary>
            <div class="accordion-body">
              ${minors.map((x) => `<article class="issue-card minor"><strong>${esc(x.source_ref || x.dimension)} · ${esc(x.region || x.check)}</strong><p class="tiny">${esc(x.impact)}</p></article>`).join("")}
            </div>
          </details>` : ""}

        ${diag?.items?.length ? `
          <details class="accordion" data-acc-id="gateb-diag" ${accOpen("gateb-diag")}>
            <summary><span>诊断 Agent 归因建议卡</span><span class="pill tone-active no-dot">${diag.items.length} 条</span></summary>
            <div class="accordion-body">
              ${diag.items.map((it) => `
                <article class="issue-card">
                  <div class="issue-card-top">
                    <span class="efr-id">${esc(it.source_ref)}</span>
                    <span class="pill tone-active no-dot">${esc(ROUTE_SPECS.find((r) => r.id === it.route)?.label || it.route)}</span>
                  </div>
                  <p class="tiny">${esc(it.target)}</p>
                </article>`).join("")}
            </div>
          </details>` : ""}

        ${overlays.length ? `
          <details class="accordion" data-acc-id="gateb-overlays" ${accOpen("gateb-overlays")}>
            <summary><span>画布测量与保护区定位</span><span class="tiny mono">${overlays.length} 处</span></summary>
            <div class="accordion-body">
              ${overlays.slice(0, 10).map((o, i) => `
                <button type="button" class="anchor-item" data-locate-overlay="${i}">
                  <span>${esc(o.kind)} · ${esc(o.label)}</span>
                  <span class="tiny mono">${o.deltaL !== undefined ? `ΔL ${o.deltaL}` : "定位"} ↗</span>
                </button>`).join("")}
            </div>
          </details>` : ""}

        ${isLive ? `
          <details class="accordion" data-acc-id="gateb-reroute" ${accOpen("gateb-reroute") || state.gateBMode === "reroute" ? "open" : ""}>
            <summary><span>人工改派路线（5 路可选）</span><span class="tiny">覆盖诊断建议</span></summary>
            <div class="accordion-body">
              <div class="route-cards">
                ${ROUTE_SPECS.map((r) => `
                  <label class="route-radio">
                    <input type="radio" name="reroute" value="${r.id}" ${state.selectedReroute === r.id ? "checked" : ""}>
                    <div><strong>${r.label}</strong><small>${r.desc}</small></div>
                  </label>`).join("")}
              </div>
              ${state.selectedReroute === "numeric_tuning" ? `
                <div class="field">
                  <label>选择允许调优的外置 uniforms <button type="button" class="text-btn" data-open-in-lab>去沙盒试调并回流 →</button></label>
                  <div class="uniform-chips">
                    ${uniformsList.map((u) => `<button type="button" class="chip-toggle" data-toggle-uniform="${esc(u)}" aria-pressed="${state.selectedUniforms.has(u)}">${esc(u)}</button>`).join("")}
                  </div>
                </div>` : ""}
              ${state.selectedReroute === "observation_error" ? `
                <div class="field">
                  <label>选择待复核的观察条目 ID</label>
                  <div class="uniform-chips">
                    ${["E2", "F3", "F5", "F6", "F7", "R1", "R2"].map((id) => `<button type="button" class="chip-toggle" data-toggle-dispute="${id}" aria-pressed="${state.selectedDisputedIds.has(id)}">${id}</button>`).join("")}
                  </div>
                </div>` : ""}
              ${state.selectedReroute === "evidence_gap" ? `
                <div class="field"><label for="reroute-time">重新渲染时刻 t（秒）</label><input id="reroute-time" type="number" step="0.1" value="0.0"></div>` : ""}
              <input type="text" id="reroute-reason" aria-label="人工改派说明" value="${esc(state.rerouteReasonDraft)}" placeholder="填写改派说明（必填，回车可直接提交）…">
              <button type="button" class="btn primary sm" data-submit-reroute>提交人工改派 →</button>
            </div>
          </details>` : ""}

        ${isLive && state.showRollbackPicker ? `
          <div class="sketch-preview-card" style="border-color:var(--violet-border)">
            <strong>选择要恢复的历史已评审候选（rollback）</strong>
            <div class="rollback-list">
              ${rollbackCandidates.length ? rollbackCandidates.map((rc) => `
                <div class="rollback-option">
                  <div><strong>R${rc.round} · ${esc(rc.native)}</strong> <span class="tiny mono">(${rc.major}重大 · ${rc.minor}轻微 · ${rc.regressions}回归)</span></div>
                  <button type="button" class="btn xs primary" data-confirm-rollback="${esc(rc.id)}">恢复此候选</button>
                </div>`).join("") : `<span class="tiny">当前仅有单轮候选，暂无更早的可回滚版本。</span>`}
            </div>
          </div>` : ""}
      </div>

      <div class="cockpit-footer">
        ${isViewingHistoricalOnLive ? `
          <div class="history-lock-box">
            <div class="history-lock-note">🔒 正在查看历史候选（非本轮最新候选），直接修订与验收已锁定</div>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              ${row.candidate ? `<button type="button" class="btn primary sm" style="flex:1" data-confirm-rollback="${esc(row.candidate)}">↺ 回滚到此版本（R${c?.round || 1}·${esc(c?.native || "候选")}）</button>` : ""}
              <button type="button" class="btn secondary sm" data-jump-point="${latestIdx}">切回本轮最新候选 →</button>
            </div>
          </div>
        ` : isLive ? `
          ${isLocalScope
            ? `<button type="button" class="btn success" style="flex:1" data-action-promote-probe>✓ 晋升局部片段${run.queuedProbes?.length ? "并进入下一探针" : "并回流整图"} →</button>
               <button type="button" class="btn secondary sm" data-action-revise>修订局部</button>`
            : c?.major === 0
              ? `<button type="button" class="btn success" style="flex:1" data-action-accept>✓ 验收并交付双产物</button>`
              : `<button type="button" class="btn primary" style="flex:1" data-action-revise>采纳诊断建议修订 →</button>
                 <button type="button" class="btn secondary sm" data-action-accept>强制验收</button>`}
          <button type="button" class="btn secondary sm" data-toggle-rollback-picker aria-pressed="${state.showRollbackPicker}">回滚</button>
          <button type="button" class="btn secondary sm" data-archive-run>归档</button>
        ` : `
          <span class="tiny">只读历史节点</span>
          ${(() => {
            const nextGate = run.events.findIndex((e, i) => i > state.cursor && e.event === "gate_submitted");
            return nextGate >= 0 ? `<button type="button" class="btn xs secondary" style="margin-left:auto" data-jump-point="${nextGate}">查看当时记录的决定 →</button>` : "";
          })()}
        `}
      </div>
    `;
  }

  function renderGenericCockpit(run, point, overlays) {
    const isDelivered = run.phase === "delivered" && state.cursor === run.events.length - 1;
    const isBlocked = run.phase === "blocked" && state.cursor === run.events.length - 1;
    return `
      <div class="cockpit-scroll">
        <div class="verdict-banner ${isDelivered ? "ok" : isBlocked ? "err" : ""}">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <strong>${esc(point.title)}</strong>
            <span class="pill tone-${point.tone || "plain"}">${esc(point.status)}</span>
          </div>
          <p class="tiny">${esc(point.blurb)}</p>
        </div>

        ${isDelivered ? `
          <details class="accordion" data-acc-id="delivered-pack" ${accOpen("delivered-pack")}>
            <summary><span>最终双形态交付产物</span><span class="pill tone-done no-dot">已验收</span></summary>
            <div class="accordion-body">
              <button type="button" class="file-row" data-open-file="finalCode"><span class="file-badge">GLSL</span><span>delivery/shader.glsl（参数版）</span><span class="tiny" style="margin-left:auto">↗</span></button>
              <button type="button" class="file-row" data-open-file="uniforms"><span class="file-badge">JSON</span><span>delivery/uniforms.json（实参）</span><span class="tiny" style="margin-left:auto">↗</span></button>
              <button type="button" class="file-row" data-open-file="baked"><span class="file-badge">GLSL</span><span>delivery/shader.baked.glsl（烘焙单文件）</span><span class="tiny" style="margin-left:auto">↗</span></button>
              <button type="button" class="btn sm primary" data-open-in-lab>在 GLSL 沙盒中打开交付着色器 →</button>
            </div>
          </details>` : ""}

        ${isBlocked ? `
          <details class="accordion" data-acc-id="blocked-pack" ${accOpen("blocked-pack")}>
            <summary><span>受阻诊断与恢复建议</span><span class="pill tone-error no-dot">受阻</span></summary>
            <div class="accordion-body">
              <p class="tiny">工作流已保留停止原因与最后生成的制品。若仅标准草拟失败，可原样重试；若预算不足或需补充素材，可基于当前配置发起新任务。</p>
              <button type="button" class="btn sm primary" data-open-new>以当前参考图新建运行 →</button>
            </div>
          </details>` : ""}

        ${overlays.length ? `
          <details class="accordion" data-acc-id="generic-anchors" ${accOpen("generic-anchors")}>
            <summary><span>画布测量锚点</span><span class="tiny mono">${overlays.length}</span></summary>
            <div class="accordion-body">
              ${overlays.slice(0, 8).map((o, i) => `<button type="button" class="anchor-item" data-locate-overlay="${i}"><span>${esc(o.kind)} · ${esc(o.label)}</span><span class="tiny">定位 ↗</span></button>`).join("")}
            </div>
          </details>` : ""}
      </div>
      <div class="cockpit-footer">
        <span class="tiny">${isDelivered ? "所有交付产物已核对落盘" : "按 [ / ] 可快速切换前后阶段节点"}</span>
      </div>
    `;
  }

  function renderCockpit(run, point, overlays) {
    const row = run.events[state.cursor] || {};
    const atGateA = row.phase === "gate_a" || run.gates?.a?.includes(state.cursor);
    const atGateB = row.phase === "gate_b" || run.gates?.b?.includes(state.cursor);
    const title = atGateA ? "门禁 A · 路线与标准" : atGateB ? (run.currentScope === "local" ? "门禁 B · 局部片段审核" : "门禁 B · 验收与归因") : "阶段驾驶舱";
    const body = atGateA ? renderGateACockpit(run, overlays)
      : atGateB ? renderGateBCockpit(run, overlays)
      : renderGenericCockpit(run, point, overlays);

    return `
      <aside class="cockpit-col" aria-label="门禁与证据驾驶舱">
        <div class="cockpit-head">
          <h2>${title}</h2>
          <span class="tiny mono">${run.interactive && state.cursor === run.events.length - 1 ? "可提交决策" : "只读"}</span>
        </div>
        ${body}
      </aside>
    `;
  }

  function advanceQueueIfNeeded() {
    const q = state.reviewQueue;
    if (!q) return;
    window.SDBENCH?.wakeNextQueuedInBatch?.(q.batchId);
    const nextPending = q.runIds.find((id) => isPendingRun(records.get(id)));
    if (nextPending) {
      selectRun(nextPending, true);
      toast("已自动唤醒并切至下一待处理评测题");
    } else {
      state.reviewQueue = null;
      toast("本批全部评测题目已审阅完成！");
      render();
    }
  }

  function handleGateASubmit(run) {
    if (state.gateATab === "compare_plans") {
      run.comparisonItems = [
        {
          id: "cmp-default",
          label: "S1 · 默认组合（Blinn-Phong 高光）",
          preview: run.documents["candidate1-preview"].body,
          major: 3, minor: 4,
          summary: "球体主体过渡自然，但左上高光偏宽、底缘红晕略弱。",
        },
        {
          id: "cmp-alt",
          label: "S1 · 备选 1（解析距离场月牙高光）",
          preview: run.documents["candidate3-preview"].body,
          major: 0, minor: 1,
          summary: "采样数值全通道差异 ±3 内，仅左上高光略宽（容差内）。",
        },
      ];
      run.remainingCalls = Math.max(0, (run.remainingCalls || 86) - 6);
      toast("双方案并行生成与独立评审完成，请在中间三联视图择优！");
      render();
      return;
    }

    const sketches = getArtifact(run, state.cursor, "sketches")?.body || [];
    const probesList = sketches[0]?.risk_probes || [{ probe_id: 0, target_ids: ["F5"], reason: "高光贴缘验证" }];

    if (state.gateATab === "run_probe") {
      const p1 = probesList.find((p) => p.probe_id === Number(state.probeFirstId)) || probesList[0];
      const p2 = state.probeSecondId !== "" ? probesList.find((p) => p.probe_id === Number(state.probeSecondId)) : null;
      run.currentScope = "local";
      run.activeProbe = { id: p1.probe_id, label: `${p1.target_ids.join("、")}（${p1.reason.slice(0, 10)}…）` };
      run.queuedProbes = p2 ? [{ id: p2.probe_id, label: `${p2.target_ids.join("、")}（${p2.reason.slice(0, 10)}…）` }] : [];
    } else {
      run.currentScope = "scene";
      run.activeProbe = null;
      run.queuedProbes = [];
    }

    const modeLabel = state.gateATab === "run_probe"
      ? `局部试验（${run.activeProbe.label}${run.queuedProbes.length ? ` + 排队 1 项` : ""}）`
      : "整图生成（S1）";
    const now = new Date().toISOString();
    const candKey = state.gateATab === "run_probe" ? "run-l9pt9dsz:run-l9pt9dsz-c001" : "run-cbcl20qq:run-cbcl20qq-c002";
    const revPath = state.gateATab === "run_probe" ? "review/run-_kf1t6mc/report" : "review/run-dm3dhvit/report";
    run.candidates = run.batchCandidates || window.SD.archive.candidates;
    run.documents["candidate1-code"] = { ...run.documents["candidate1-code"], body: PARAMETERIZED_SPHERE_GLSL };
    run.declaredUniforms = ["uRadius", "uTopDepth", "uSpecPower", "uRimStrength", "uShadowAlpha"];
    run.round = 1;
    run.phase = "gate_b";
    run.outcome = run.currentScope === "local" ? "门禁 B · 局部待晋升" : "等待门禁 B";
    run.comparisonItems = null;
    const baseIdx = run.events.length;
    run.events.push(
      { time: now, event: "gate_submitted", phase: "generation", round: 1, revision: 32, action: state.gateATab, label: `门禁 A · ${modeLabel}`, remaining_model_calls: 79, remaining_output_tokens: 196000 },
      { time: now, event: "state", phase: "gate_b", round: 1, revision: 38, candidate: candKey, review: revPath, diagnosis: "generation/run-cbcl20qq/diagnosis-059.json", label: "门禁 B · 审核候选", remaining_model_calls: 72, remaining_output_tokens: 174200 }
    );
    run.stages.push(
      { index: baseIdx, title: `已冻结 · ${state.gateATab === "run_probe" ? "局部探针" : "整图生成"}`, status: "已完成", tone: "done", blurb: `已冻结标准并启动${modeLabel}。`, inputs: ["sketches", "draft"], outputs: ["frozen", "code", "preview"] },
      { index: baseIdx + 1, title: run.currentScope === "local" ? "门禁 B · 局部晋升" : "门禁 B · 审核候选", status: "等待人工", tone: "wait", blurb: run.currentScope === "local" ? "局部探针已通过独立评审，可晋升为固定片段。" : "首轮生成与独立评审已完成，请决定验收、修订或改派。", inputs: ["review", "code"], outputs: [] }
    );
    run.gates.b.push(baseIdx + 1);
    run.films = [baseIdx + 1];
    run.defaultAt = baseIdx + 1;
    state.cursor = baseIdx + 1;
    toast(`门禁 A 已提交，进入${run.currentScope === "local" ? "局部探针门禁 B" : "整图门禁 B"}`);
    emit("workflow-advanced");
  }

  function handlePromoteProbe(run) {
    run.promotedSnippets = run.promotedSnippets || [];
    const cur = run.activeProbe || { id: 0, label: "F5 局部高光" };
    run.promotedSnippets.push({
      id: `probe-${cur.id}`,
      target: cur.label,
      digest: `sha256:${Math.random().toString(16).slice(2, 8)}`,
    });

    const now = new Date().toISOString();
    const idx = run.events.length;

    if (run.queuedProbes?.length) {
      const nextP = run.queuedProbes.shift();
      run.activeProbe = nextP;
      run.events.push({
        time: now, event: "state", phase: "gate_b", round: run.round, revision: 44,
        candidate: "run-l9pt9dsz:run-l9pt9dsz-c001", review: "review/run-_kf1t6mc/report",
        label: `晋升片段并进入下一探针：${nextP.label}`, remaining_model_calls: 65, remaining_output_tokens: 158000,
      });
      run.stages.push({
        index: idx, title: "门禁 B · 第 2 探针", status: "等待人工", tone: "wait",
        blurb: `首项片段已固定渲染时刻并晋升，正在审核第 2 项探针：${nextP.label}。`, inputs: ["preview", "review"], outputs: [],
      });
      run.gates.b.push(idx);
      run.films.push(idx);
      run.defaultAt = idx;
      state.cursor = idx;
      toast(`已晋升「${cur.label}」，自动进入第 2 项串联探针！`);
    } else {
      run.currentScope = "scene";
      run.activeProbe = null;
      run.outcome = "等待门禁 B";
      run.events.push({
        time: now, event: "state", phase: "gate_b", round: run.round + 1, revision: 50,
        candidate: "run-l9pt9dsz:run-l9pt9dsz-c001", review: "review/run-_kf1t6mc/report",
        label: "局部片段回流整图 · 门禁 B", remaining_model_calls: 58, remaining_output_tokens: 141000,
      });
      run.stages.push({
        index: idx, title: "门禁 B · 片段合并整图", status: "等待人工", tone: "wait",
        blurb: `全部 ${run.promotedSnippets.length} 项已晋升局部片段已回流整图并通过复评（0 重大问题）。`, inputs: ["preview", "review"], outputs: [],
      });
      run.gates.b.push(idx);
      run.films.push(idx);
      run.defaultAt = idx;
      state.cursor = idx;
      toast(`局部片段已全部晋升并自动回流整图，当前整图 0 重大问题！`);
    }
    emit("workflow-advanced");
  }

  function handleSelectComparison(run, cmpId) {
    const winner = cmpId === "cmp-alt";
    const candKey = winner ? "run-l9pt9dsz:run-l9pt9dsz-c001" : "run-cbcl20qq:run-cbcl20qq-c002";
    const revPath = winner ? "review/run-_kf1t6mc/report" : "review/run-dm3dhvit/report";
    run.candidates = run.batchCandidates || window.SD.archive.candidates;
    run.comparisonItems = null;
    run.round = 1;
    run.phase = "gate_b";
    run.outcome = "等待门禁 B";
    const idx = run.events.length;
    run.events.push({
      time: new Date().toISOString(), event: "state", phase: "gate_b", round: 1, revision: 40,
      candidate: candKey, review: revPath, label: "采纳对照候选 · 门禁 B",
      remaining_model_calls: run.remainingCalls, remaining_output_tokens: 181000,
    });
    run.stages.push({
      index: idx, title: "门禁 B · 对照优胜候选", status: "等待人工", tone: "wait",
      blurb: `已采用${winner ? "S1 备选 1（0 重大）" : "S1 默认方案"}送入门禁 B 审核。`,
      inputs: ["preview", "review", "frozen"], outputs: [],
    });
    run.gates.b.push(idx);
    run.films = [idx];
    run.defaultAt = idx;
    state.cursor = idx;
    toast("已采用所选对照候选，进入门禁 B");
    emit("workflow-advanced");
  }

  function handleConfirmRollback(run, candId) {
    const c = run.candidates?.[candId];
    if (!c) return;
    const revKey = c.prefix === "candidate1-" ? "review/run-dm3dhvit/report" : c.prefix === "candidate2-" ? "review/run-u0fbn8kt/report" : "review/run-_kf1t6mc/report";
    const idx = run.events.length;
    run.escalations = [];
    state.showRollbackPicker = false;
    run.events.push({
      time: new Date().toISOString(), event: "state", phase: "gate_b", round: run.round, revision: 70,
      candidate: candId, review: revKey, label: `人工回滚至 R${c.round}·${c.native}`,
      remaining_model_calls: run.remainingCalls, remaining_output_tokens: run.remainingTokens,
    });
    run.stages.push({
      index: idx, title: `回滚 · R${c.round} ${c.native}`, status: "等待人工", tone: "wait",
      blurb: `已恢复历史已评审候选 R${c.round}·${c.native} 作为回归保护基线与新修订起点。`,
      inputs: ["preview", "review"], outputs: [],
    });
    run.gates.b.push(idx);
    run.films.push(idx);
    run.defaultAt = idx;
    state.cursor = idx;
    toast(`已回滚至候选 R${c.round}·${c.native}，可在此基线上重新改派修订`);
    emit("workflow-advanced");
  }

  function handleGateBRevise(run, routeLabel = "采纳诊断建议修订") {
    const candKey = "run-l9pt9dsz:run-l9pt9dsz-c001";
    const now = new Date().toISOString();
    run.round = (run.round || 1) + 1;
    run.escalations = [];
    state.rerouteReasonDraft = "";
    const idx = run.events.length;
    run.events.push(
      { time: now, event: "gate_submitted", phase: "generation", round: run.round, revision: 62, action: "revise", label: routeLabel, remaining_model_calls: 29, remaining_output_tokens: 4820 },
      { time: now, event: "state", phase: "gate_b", round: run.round, revision: 68, candidate: candKey, review: "review/run-_kf1t6mc/report", label: "门禁 B · 复核修订候选", remaining_model_calls: 24, remaining_output_tokens: 3910 }
    );
    run.stages.push(
      { index: idx, title: `微回路 · ${routeLabel}`, status: "已执行", tone: "done", micro: true, blurb: `执行${routeLabel}，并通过保护区校验。`, inputs: ["review", "code"], outputs: ["code", "preview"] },
      { index: idx + 1, title: `门禁 B · R${run.round} 复核`, status: "等待人工", tone: "wait", blurb: "复评未见重大问题，各采样点通道误差在 ±3 以内，仅 1 项轻微差异，可验收交付。", inputs: ["preview", "review", "frozen"], outputs: [] }
    );
    run.gates.b.push(idx + 1);
    run.films = [...(run.films || []), idx + 1];
    run.defaultAt = idx + 1;
    state.cursor = idx + 1;
    toast(`${routeLabel}已完成，新候选（0 重大）等待复核`);
    emit("workflow-advanced");
  }

  function handleGateBAccept(run) {
    const idx = run.events.length;
    run.phase = "delivered";
    run.outcome = "已交付";
    run.events.push({
      time: new Date().toISOString(), event: "gate_submitted", phase: "delivered", round: run.round || 1,
      revision: 75, action: "accept", candidate: run.events[state.cursor]?.candidate || "run-l9pt9dsz:run-l9pt9dsz-c001",
      review: run.events[state.cursor]?.review || "review/run-_kf1t6mc/report",
      label: "验收并交付双产物", remaining_model_calls: 24, remaining_output_tokens: 3910,
    });
    run.stages.push({
      index: idx, title: "验收并交付", status: "已交付", tone: "done",
      blurb: "人工确认视觉效果达标，已导出参数版 shader.glsl、uniforms.json 与 const 烘焙版 shader.baked.glsl。",
      inputs: ["review"], outputs: ["finalCode", "uniforms", "baked", "accepted"],
    });
    run.defaultAt = idx;
    state.cursor = idx;
    if (run.batchTaskId && state.activeBatch) {
      const bj = state.activeBatch.jobs.find((j) => j.run === run.run);
      if (bj) bj.state = "accepted";
    }
    toast("已验收并生成双形态交付产物！");
    emit("workflow-advanced");
    advanceQueueIfNeeded();
  }

  function handleArchive(run) {
    const idx = run.events.length;
    run.phase = "archived";
    run.outcome = "已归档";
    run.events.push({ time: new Date().toISOString(), event: "gate_submitted", phase: "archived", round: run.round || 0, revision: 90, action: "archive", label: "人工归档" });
    run.stages.push({ index: idx, title: "已归档", status: "已归档", tone: "plain", blurb: "保留已有制品与评审记录并结束本工作流。", inputs: [], outputs: [] });
    run.defaultAt = idx;
    state.cursor = idx;
    if (run.batchTaskId && state.activeBatch) {
      const bj = state.activeBatch.jobs.find((j) => j.run === run.run);
      if (bj) bj.state = "archived";
    }
    toast("已归档当前运行");
    emit("workflow-advanced");
    advanceQueueIfNeeded();
  }

  function render() {
    if (!container) return;
    const run = currentRun();
    if (state.cursor >= run.events.length) state.cursor = run.events.length - 1;
    const point = getPoint(run, state.cursor);
    const overlays = collectOverlays(run);

    const existingInspector = container.querySelector("shader-inspector-v2");
    if (existingInspector) savedInspector = existingInspector;

    container.innerHTML = `
      <div class="studio-shell ${state.navCollapsed ? "nav-collapsed" : ""}">
        ${renderSidebar()}
        <div class="studio-workspace">
          ${renderQueueBanner()}
          ${renderPipelineBar(run, point)}
          ${renderSnippetsBar(run)}
          <div class="studio-split ${state.cockpitCollapsed ? "cockpit-collapsed" : ""}">
            <div class="studio-stage" data-drawer-size="${state.drawerSize}">
              ${renderVisualStage(run)}
              ${renderDrawer(run, point)}
            </div>
            ${renderCockpit(run, point, overlays)}
          </div>
        </div>
      </div>
    `;

    let insp = container.querySelector("shader-inspector-v2");
    if (insp) {
      if (savedInspector) {
        insp.replaceWith(savedInspector);
        insp = savedInspector;
      }
      insp.dataset.run = run.run;
      const srcs = imageSources(run);
      const loadKey = JSON.stringify([run.run, state.cursor, state.baselineCandidateId, srcs.length]);
      const canApplyProbe = Boolean(run.interactive && run.phase === "gate_a" && state.cursor === run.events.length - 1);
      insp.load(srcs, loadKey, overlays, canApplyProbe);
    }

    const nav = container.querySelector("#pipeline-steps");
    const activeStep = nav?.querySelector('[aria-current="step"]');
    if (nav && activeStep) {
      nav.scrollLeft = activeStep.offsetLeft - nav.offsetLeft - nav.clientWidth / 2 + activeStep.offsetWidth / 2;
    }
  }

  function init(el) {
    container = el;

    // 捕获手风琴开合变更，保持局部交互稳定性
    container.addEventListener("toggle", (e) => {
      const accId = e.target?.dataset?.accId;
      if (!accId) return;
      if (e.target.open) state.openAccordions.add(accId);
      else state.openAccordions.delete(accId);
    }, true);

    container.addEventListener("region-select", (e) => {
      const run = currentRun();
      if (!(run.interactive && run.phase === "gate_a" && state.cursor === run.events.length - 1)) return;
      run.probeRegion = e.detail.rect;
      state.gateATab = "run_probe";
      toast(`已更新局部试验区域 target_region：(${e.detail.rect.left},${e.detail.rect.top})–(${e.detail.rect.right},${e.detail.rect.bottom})`);
      render();
    });

    // 遵循 modern-web-guidance (ime-safe-enter-submit)：过滤中文输入法候选确认回车，避免半截拼音误提交
    container.addEventListener("keydown", (e) => {
      if (e.key !== "Enter") return;
      if (e.isComposing || e.keyCode === 229) return;
      const el = e.target;
      if (el.dataset?.criteriaInput) {
        e.preventDefault();
        container.querySelector(`[data-criteria-add="${el.dataset.criteriaInput}"]`)?.click();
        return;
      }
      if (el.id === "gate-a-redraft-reason") {
        e.preventDefault();
        container.querySelector("[data-action-retry-criteria]")?.click();
        return;
      }
      if (el.id === "reroute-reason") {
        e.preventDefault();
        container.querySelector("[data-submit-reroute]")?.click();
      }
    });

    container.addEventListener("input", (e) => {
      if (e.target.id === "studio-run-search") {
        state.runSearch = e.target.value;
        render();
        const inp = container.querySelector("#studio-run-search");
        if (inp) { inp.focus(); inp.setSelectionRange(inp.value.length, inp.value.length); }
      }
      if (e.target.id === "reroute-reason") state.rerouteReasonDraft = e.target.value;
      if (e.target.id === "gate-a-proxy-txt") state.probeProxyText = e.target.value;
      if (e.target.id === "gate-a-solid-col") { state.probeSolidColor = e.target.value; render(); }
    });

    container.addEventListener("change", (e) => {
      if (e.target.id === "studio-baseline-select") { state.baselineCandidateId = e.target.value; render(); }
      if (e.target.id === "gate-a-probe-1") {
        state.probeFirstId = Number(e.target.value);
        if (String(state.probeSecondId) === String(state.probeFirstId)) state.probeSecondId = "";
        render();
      }
      if (e.target.id === "gate-a-probe-2") { state.probeSecondId = e.target.value; render(); }
      if (e.target.id === "gate-a-probe-ctx") { state.probeContextMode = e.target.value; render(); }
      if (e.target.name === "reroute") {
        state.selectedReroute = e.target.value;
        state.gateBMode = "reroute";
        state.openAccordions.add("gateb-reroute");
        render();
      }
      if (e.target.dataset.criteriaToggle) {
        const [dimId, ci] = e.target.dataset.criteriaToggle.split(":");
        const run = currentRun();
        const dim = run.criteriaDraft?.dimensions?.find((d) => d.id === dimId);
        if (dim) {
          if (!dim._items) dim._items = (dim.required_checks || []).map((text) => ({ text, enabled: true }));
          const item = dim._items[Number(ci)];
          if (item) {
            item.enabled = e.target.checked;
            dim.required_checks = dim._items.filter((x) => x.enabled).map((x) => x.text);
            toast(item.enabled ? `已恢复「${DIM_LABELS[dimId]}」必查项` : `已暂不纳入「${DIM_LABELS[dimId]}」必查项（可随时重新勾回）`);
            render();
          }
        }
      }
    });

    container.addEventListener("click", async (e) => {
      const btn = e.target.closest("button");
      if (!btn || btn.disabled) return;
      const d = btn.dataset;
      const run = currentRun();

      if (d.pickRun) {
        if (state.reviewQueue && !state.reviewQueue.runIds.includes(d.pickRun)) {
          state.reviewQueue = null;
        }
        selectRun(d.pickRun);
        return;
      }
      if (d.runFilter) { state.runFilter = d.runFilter; render(); return; }
      if ("toggleSidebar" in d) { state.navUserToggled = true; state.navCollapsed = !state.navCollapsed; render(); return; }
      if ("toggleCockpit" in d) { state.cockpitCollapsed = !state.cockpitCollapsed; render(); return; }
      if ("openNew" in d) { window.SDNEWRUN.open(); return; }
      if (d.drawerSize) { state.drawerSize = d.drawerSize; render(); return; }
      if (d.jumpPoint !== undefined) {
        if (state.playing) { clearInterval(state.playing); state.playing = null; }
        state.cursor = Number(d.jumpPoint);
        render();
        return;
      }
      if ("togglePlay" in d) {
        if (state.playing) { clearInterval(state.playing); state.playing = null; render(); return; }
        const stages = run.stages || [];
        if (state.cursor >= run.events.length - 1) state.cursor = stages[0]?.index ?? 0;
        state.playing = setInterval(() => {
          const next = stages.find((s) => s.index > state.cursor);
          if (!next) { clearInterval(state.playing); state.playing = null; render(); return; }
          state.cursor = next.index;
          render();
        }, 1500);
        render();
        return;
      }
      if (d.drawerTab) { state.drawerTab = d.drawerTab; if (state.drawerSize === "collapsed") state.drawerSize = "normal"; render(); return; }
      if (d.artSub) { state.artifactSubTab = d.artSub; render(); return; }
      if ("toggleDiff" in d) { state.codeDiffMode = !state.codeDiffMode; render(); return; }
      if (d.logFilter) { state.logFilter = d.logFilter; render(); return; }
      if ("copyGlsl" in d) {
        const doc = getArtifact(run, state.cursor, "code");
        if (doc?.body) {
          try { await navigator.clipboard.writeText(doc.body); toast("已复制当前候选 GLSL"); } catch { toast("复制失败"); }
        }
        return;
      }
      if ("openInLab" in d) {
        const row = run.events[state.cursor] || {};
        const c = row.candidate && run.candidates?.[row.candidate];
        const doc = getArtifact(run, state.cursor, "code") || run.documents?.finalCode;
        window.SDLAB.openWithShader({
          title: `${run.title} · ${c ? `R${c.round} ${c.native}` : "GLSL"}`,
          code: doc?.body || PARAMETERIZED_SPHERE_GLSL,
          width: run.width || 505,
          height: run.height || 527,
          refRunId: run.documents?.reference ? run.run : "run-nfpsol7c",
          origin: {
            runId: run.run,
            runTitle: run.title,
            candidateLabel: c ? `R${c.round}·${c.native}` : "当前候选",
          },
        });
        return;
      }
      if ("viewRawArt" in d) {
        const key = state.artifactSubTab === "efr" ? "features" : state.artifactSubTab === "ms" ? "sketches" : "review";
        const doc = getArtifact(run, state.cursor, key);
        if (doc) openArtifactModal(doc.title, doc.kind, doc.path, doc.body);
        return;
      }
      if (d.openFile) {
        const doc = getArtifact(run, state.cursor, d.openFile);
        if (doc) openArtifactModal(doc.title, doc.kind, doc.path, doc.body, doc.kind === "PNG");
        return;
      }
      if (d.handoffTarget) {
        window.SDNEWRUN.openWithHandoff(run, state.cursor, d.handoffTarget);
        return;
      }
      if (d.locateOverlay !== undefined) {
        const ov = collectOverlays(run)[Number(d.locateOverlay)];
        if (ov) {
          container.querySelector("shader-inspector-v2")?.locate(ov.rect, ov.label, ov.other);
          toast(`已定位画布区域：${ov.label}`);
        }
        return;
      }
      if (d.gateATab) { state.gateATab = d.gateATab; render(); return; }
      if ("startCanvasBox" in d) {
        container.querySelector("shader-inspector-v2")?.setSelectMode(true);
        toast("请在左侧参考图上按住鼠标拖拽框选目标区域");
        return;
      }
      if (d.criteriaAdd) {
        const inp = container.querySelector(`[data-criteria-input="${d.criteriaAdd}"]`);
        const val = inp?.value.trim();
        if (!val) return;
        const dim = run.criteriaDraft?.dimensions?.find((x) => x.id === d.criteriaAdd);
        if (dim) {
          if ((dim.excluded_checks || []).includes(val)) { toast("冲突：该项已在排除列表中"); return; }
          if (!dim._items) dim._items = (dim.required_checks || []).map((text) => ({ text, enabled: true }));
          dim._items.push({ text: val, enabled: true });
          dim.required_checks = dim._items.filter((x) => x.enabled).map((x) => x.text);
          toast(`已向「${DIM_LABELS[d.criteriaAdd]}」添加必查项`);
          render();
        }
        return;
      }
      if ("actionRetryCriteria" in d) {
        const reason = container.querySelector("#gate-a-redraft-reason")?.value.trim();
        if (!reason) { toast("请先填写重新草拟评审标准的原因"); return; }
        run.remainingCalls = Math.max(0, (run.remainingCalls || 86) - 1);
        toast(`已按原因「${reason}」重新草拟 V2 评审标准（消耗 1 次调用）`);
        render();
        return;
      }
      if ("submitGateA" in d) { handleGateASubmit(run); return; }
      if ("clearCompare" in d) { run.comparisonItems = null; render(); return; }
      if (d.selectComparison) { handleSelectComparison(run, d.selectComparison); return; }
      if (d.applyEscalation) {
        state.selectedReroute = d.applyEscalation;
        state.gateBMode = "reroute";
        state.rerouteReasonDraft = "采纳控制面连败升级建议，改写局部高光与边缘距离场结构";
        state.openAccordions.add("gateb-reroute");
        render();
        return;
      }
      if (d.toggleUniform) {
        if (state.selectedUniforms.has(d.toggleUniform)) state.selectedUniforms.delete(d.toggleUniform);
        else state.selectedUniforms.add(d.toggleUniform);
        render();
        return;
      }
      if (d.toggleDispute) {
        if (state.selectedDisputedIds.has(d.toggleDispute)) state.selectedDisputedIds.delete(d.toggleDispute);
        else state.selectedDisputedIds.add(d.toggleDispute);
        render();
        return;
      }
      if ("actionPromoteProbe" in d) { handlePromoteProbe(run); return; }
      if ("actionRevise" in d) { handleGateBRevise(run, "采纳诊断建议修订"); return; }
      if ("submitReroute" in d) {
        const reason = (container.querySelector("#reroute-reason")?.value || state.rerouteReasonDraft).trim();
        if (!reason) { toast("人工改派必须填写说明原因（contracts.py 校验规则）"); return; }
        const label = ROUTE_SPECS.find((r) => r.id === state.selectedReroute)?.label || "人工改派";
        handleGateBRevise(run, `改派 · ${label}`);
        return;
      }
      if ("actionAccept" in d) { handleGateBAccept(run); return; }
      if ("toggleRollbackPicker" in d) { state.showRollbackPicker = !state.showRollbackPicker; render(); return; }
      if (d.confirmRollback) { handleConfirmRollback(run, d.confirmRollback); return; }
      if ("archiveRun" in d) { handleArchive(run); return; }
      if ("exportDelivery" in d) {
        const doc = run.documents?.baked || run.documents?.finalCode || getArtifact(run, state.cursor, "code");
        if (doc) openArtifactModal("最终交付包 · shader.baked.glsl", "GLSL", "delivery/shader.baked.glsl", doc.body);
        return;
      }
      if (d.queueStep) {
        const q = state.reviewQueue;
        if (!q) return;
        const idx = q.runIds.indexOf(state.activeRunId);
        const target = q.runIds[idx + Number(d.queueStep)];
        if (target) selectRun(target, true);
        return;
      }
      if ("exitQueue" in d) { state.reviewQueue = null; window.SD.setView("bench"); return; }
      if ("dismissQueue" in d) { state.reviewQueue = null; render(); toast("已退出连续审阅队列"); return; }
    });
  }

  return { init, render };
})();
