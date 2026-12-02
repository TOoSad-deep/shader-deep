"use strict";

// 一级工作区：评测中心（第二轮升级：支持 C1-C7×S1-S3 热力矩阵单元格点击下钻 + 一键勾选未通过题重跑）
window.SDBENCH = (function () {
  const {
    esc, archive, state, records, benchHistory, selectRun, openArtifactModal, emit, toast,
    CAT_LABELS, MODE_LABELS, PAIRED_MAP, isPendingRun, PARAMETERIZED_SPHERE_GLSL,
  } = window.SD;

  let container = null;
  const bench = archive.bench;

  function filteredTaskIds() {
    const q = state.benchSearch.trim().toLowerCase();
    return bench.suites.core.filter((id) => {
      const t = bench.tasks[id];
      const inp = t.input;
      if (state.benchCatFilter !== "ALL" && inp.primary_category !== state.benchCatFilter) return false;
      if (state.benchCompFilter !== "ALL" && inp.complexity !== state.benchCompFilter) return false;
      if (state.benchModeFilter !== "ALL" && t.mode !== state.benchModeFilter) return false;
      if (state.benchPairedOnly && !PAIRED_MAP[id]) return false;
      if (q && !`${id} ${t.title} ${inp.generation_prompt}`.toLowerCase().includes(q)) return false;
      return true;
    });
  }

  function buildTaskSpecificReview(tid, t, isMajor = true) {
    const focus = t.reviewGuide?.focus || t.input.generation_prompt;
    return {
      protocol: "visual_review_v2",
      verdict: isMajor ? "needs_revision" : "no_major_issue_observed",
      submission: {
        summary: isMajor
          ? `${tid} 首轮候选已完成主体构图，但在主考点「${focus.slice(0, 28)}」存在可观测亮色/边界偏差，建议进入修订。`
          : `${tid} 修订候选与参考图主考点一致，仅保留容差内细微过渡差异。`,
        issues: isMajor ? [
          {
            severity: "major",
            dimension: t.reviewGuide?.focus_dimensions?.[0] || "surface",
            source_ref: t.input.primary_category,
            region: "中心主视觉区",
            check: focus,
            reference_observation: "参考图边缘过渡干净、明暗对比准确",
            rendered_observation: "首轮候选局部亮度偏高且高频细节略软",
          },
        ] : [
          {
            severity: "minor",
            dimension: "color",
            source_ref: t.input.primary_category,
            region: "次要过渡边缘",
            impact: "细微色阶差异在 ±2 容差内，不影响验收",
          },
        ],
        unassessed: [],
      },
      evidence: { samples: [] },
    };
  }

  async function hydrateSimulatedCandidateThumbs(rec, srcThumb) {
    if (!srcThumb) return;
    try {
      const im = new Image();
      im.src = srcThumb;
      await im.decode();
      const w = im.naturalWidth || rec.width || 256;
      const h = im.naturalHeight || rec.height || 256;

      // 首轮候选：施加轻微暖偏与柔化偏移，使 Diff ×1 / ×4 呈现真实非零误差
      const c1 = document.createElement("canvas");
      c1.width = w; c1.height = h;
      const ctx1 = c1.getContext("2d");
      ctx1.filter = "contrast(0.92) brightness(1.07)";
      ctx1.drawImage(im, 2, -1, w, h);
      ctx1.filter = "none";
      ctx1.fillStyle = "rgba(245, 190, 117, 0.08)";
      ctx1.fillRect(Math.round(w * 0.18), Math.round(h * 0.18), Math.round(w * 0.64), Math.round(h * 0.64));
      rec.documents["candidate1-preview"].body = c1.toDataURL("image/png");

      // 终轮修订候选：微幅像素级贴合原图（极低残差）
      const c3 = document.createElement("canvas");
      c3.width = w; c3.height = h;
      const ctx3 = c3.getContext("2d");
      ctx3.filter = "brightness(1.01)";
      ctx3.drawImage(im, 0, 0, w, h);
      rec.documents["candidate3-preview"].body = c3.toDataURL("image/png");

      if (state.activeRunId === rec.run && state.view === "studio") {
        window.SDSTUDIO?.render();
      }
    } catch {}
  }

  function activateQueuedJob(rec, tid, t, inp) {
    rec.phase = "gate_a";
    rec.outcome = "等待门禁 A";
    rec.interactive = true;
    rec.gates.a = [1];
    rec.events[1] = {
      time: new Date().toISOString(),
      event: "state",
      phase: "gate_a",
      round: 0,
      revision: 14,
      label: "等待门禁 A",
      remaining_model_calls: 88,
      remaining_output_tokens: 224000,
    };
    rec.stages[1] = {
      index: 1,
      title: "门禁 A · 确认方案",
      status: "等待人工",
      tone: "wait",
      blurb: t?.reviewGuide?.focus || inp?.generation_prompt || "请选择路线并冻结评审标准。",
      inputs: ["reference", "caseInput", "sketches", "draft"],
      outputs: [],
    };
  }

  function wakeNextQueuedInBatch(batchId) {
    const b = state.activeBatch;
    if (!b || (batchId && b.id !== batchId)) return null;
    for (const j of b.jobs) {
      const rec = records.get(j.run);
      if (rec && rec.phase === "queued") {
        const t = bench.tasks[j.tid];
        activateQueuedJob(rec, j.tid, t, t?.input);
        j.state = "gate_a";
        if (state.reviewQueue && state.reviewQueue.batchId === b.id && !state.reviewQueue.runIds.includes(rec.run)) {
          state.reviewQueue.runIds.push(rec.run);
        }
        return rec.run;
      }
    }
    return null;
  }

  function startBatch() {
    const ids = [...state.benchSelected];
    if (!ids.length) { toast("请至少选择一道测试题目"); return; }
    const batchId = `batch-${String(state.serial++).padStart(3, "0")}`;
    const jobs = ids.map((tid, idx) => {
      const t = bench.tasks[tid];
      const inp = t.input;
      const runId = `${batchId}-${tid.toLowerCase()}`;
      const thumb = bench.thumbs[inp.asset_id] || archive.documents.reference.body;
      const waitGateA = idx % 2 === 0;
      const phase = idx < 3 ? (waitGateA ? "gate_a" : "gate_b") : "queued";
      const outcome = phase === "gate_a" ? "等待门禁 A" : phase === "gate_b" ? "等待门禁 B" : "排队中";

      const draftBody = {
        scope: t.reviewGuide?.review_scope || "scene",
        target: t.title,
        requirements: inp.generation_prompt,
        dimensions: ["content", "layout", "shape", "color", "surface", "relations"].map((dim) => ({
          id: dim,
          required_checks: (t.reviewGuide?.focus_dimensions || []).includes(dim)
            ? (t.reviewGuide?.must_have_checks?.length ? [...t.reviewGuide.must_have_checks.slice(0, 2)] : [t.reviewGuide?.focus || "核对主考点视觉一致性"])
            : ["核对整体构图与边界无明显伪影"],
          excluded_checks: (t.reviewGuide?.excluded_checks || []).slice(0, 1),
        })),
      };

      const batchCandidates = {
        "run-cbcl20qq:run-cbcl20qq-c002": {
          prefix: "candidate1-",
          round: 1,
          native: "C001",
          major: 1,
          minor: 2,
          regressions: 0,
          verdict: "needs_revision",
        },
        "run-l9pt9dsz:run-l9pt9dsz-c001": {
          prefix: "candidate3-",
          round: 2,
          native: "C002",
          major: 0,
          minor: 1,
          regressions: 0,
          verdict: "no_major_issue_observed",
        },
      };

      const rec = {
        run: runId,
        batchId,
        batchTaskId: tid,
        title: `${tid} · ${t.title}`,
        kind: "batch",
        target: "workflow",
        outcome,
        phase,
        currentScope: "scene",
        interactive: phase === "gate_a" || phase === "gate_b",
        width: inp.width,
        height: inp.height,
        frame: inp.eval_times?.[0] ?? 0,
        round: phase === "gate_b" ? 1 : 0,
        maxRounds: 4,
        remainingCalls: phase === "gate_b" ? 64 : 88,
        remainingTokens: phase === "gate_b" ? 168000 : 224000,
        defaultAt: 1,
        events: [
          { time: new Date().toISOString(), event: "stage_start", stage: "analysis", phase: "analysis", round: 0, revision: 1, label: "加载脱敏 AgentBenchmarkInput", remaining_model_calls: 100, remaining_output_tokens: 256000 },
          {
            time: new Date().toISOString(), event: "state", phase, round: phase === "gate_b" ? 1 : 0, revision: 14,
            label: outcome,
            candidate: phase === "gate_b" ? "run-cbcl20qq:run-cbcl20qq-c002" : undefined,
            review: phase === "gate_b" ? `${tid}/review-r1.json` : undefined,
            diagnosis: phase === "gate_b" ? `${tid}/diagnosis-r1.json` : undefined,
            remaining_model_calls: phase === "gate_b" ? 64 : 88,
            remaining_output_tokens: phase === "gate_b" ? 168000 : 224000,
          },
        ],
        stages: [
          { index: 0, title: "脱敏输入载入", status: "已完成", tone: "done", blurb: "按防泄漏边界仅载入 AgentBenchmarkInput，隔离真值 GLSL 与评分标准。", inputs: ["reference", "caseInput"], outputs: [] },
          { index: 1, title: phase === "gate_a" ? "门禁 A · 确认方案" : phase === "gate_b" ? "门禁 B · 审核候选" : "排队等待执行", status: outcome, tone: phase === "queued" ? "plain" : "wait", blurb: t.reviewGuide?.focus || inp.generation_prompt, inputs: ["reference", "caseInput"], outputs: [] },
        ],
        gates: { a: phase === "gate_a" ? [1] : [], b: phase === "gate_b" ? [1] : [] },
        films: phase === "gate_b" ? [1] : [],
        documents: {
          ...archive.documents,
          reference: { title: "题目参考图", kind: "PNG", path: inp.reference_image_path, body: thumb },
          caseInput: { title: "脱敏题目输入", kind: "JSON", path: `${tid} · AgentBenchmarkInput`, body: inp },
          draft: { title: "V2 标准草案", kind: "JSON", path: `${tid}/criteria-draft.json`, body: draftBody },
          frozen: { title: "冻结 V2 标准", kind: "JSON", path: `${tid}/criteria-frozen.json`, body: draftBody },
          sketches: { title: "整图方案包", kind: "JSON", path: `${tid}/sketches.json`, body: [{ id: "S1", name: `${t.title} · 单 Pass 方案`, composition: inp.generation_prompt, alternatives: [{ reason: "备选近似方案（双路线对照）" }], risk_probes: [{ probe_id: 0, target_ids: [inp.primary_category], reason: t.reviewGuide?.focus || "主考点局部验证", default_region: { left: 24, top: 24, right: Math.min(inp.width, 160), bottom: Math.min(inp.height, 160) } }] }] },
          "candidate1-code": { title: "首轮候选 GLSL", kind: "GLSL", path: `${tid}/candidate-001.glsl`, body: PARAMETERIZED_SPHERE_GLSL },
          "candidate1-preview": { title: "首轮候选渲染图", kind: "PNG", path: `${tid}/candidate-001.png`, body: thumb },
          "candidate1-review": { title: "首轮独立评审", kind: "JSON", path: `${tid}/review-r1.json`, body: buildTaskSpecificReview(tid, t, true) },
          "candidate1-diagnosis": { title: "首轮诊断归因", kind: "JSON", path: `${tid}/diagnosis-r1.json`, body: { items: [{ source_ref: inp.primary_category, route: "code_structure", target: `针对「${t.title}」修正局部渐变与高频边缘函数` }], protected_regions: [] } },
          "candidate3-code": { title: "修订候选 GLSL", kind: "GLSL", path: `${tid}/candidate-002.glsl`, body: PARAMETERIZED_SPHERE_GLSL },
          "candidate3-preview": { title: "修订候选渲染图", kind: "PNG", path: `${tid}/candidate-002.png`, body: thumb },
          "candidate3-review": { title: "复评报告", kind: "JSON", path: `${tid}/review-r2.json`, body: buildTaskSpecificReview(tid, t, false) },
          finalCode: { title: "参数版着色器", kind: "GLSL", path: `${tid}/delivery/shader.glsl`, body: PARAMETERIZED_SPHERE_GLSL },
          baked: { title: "常量烘焙版着色器", kind: "GLSL", path: `${tid}/delivery/shader.baked.glsl`, body: PARAMETERIZED_SPHERE_GLSL },
        },
        batchCandidates,
        candidates: batchCandidates,
        criteriaDraft: structuredClone(draftBody),
      };
      records.set(runId, rec);
      void hydrateSimulatedCandidateThumbs(rec, thumb);
      return { tid, run: runId, state: phase };
    });

    state.activeBatch = { id: batchId, preset: state.benchPreset, startedAt: new Date().toISOString(), jobs };
    state.benchSubTab = "progress";
    toast(`已启动评测批次 ${batchId}（共 ${jobs.length} 题，前 3 题已到达门禁等待审阅）`);
    emit("batch-started");
  }

  function enterContinuousReview(startRunId) {
    if (!state.activeBatch) return;
    const pendingIds = state.activeBatch.jobs
      .map((j) => j.run)
      .filter((rid) => isPendingRun(records.get(rid)));
    const runIds = pendingIds.length ? pendingIds : state.activeBatch.jobs.map((j) => j.run);
    state.reviewQueue = { batchId: state.activeBatch.id, runIds };
    selectRun(startRunId || runIds[0], true);
    toast(`已进入 Studio 连续审阅队列（${runIds.length} 题）`);
  }

  function renderGalleryTab() {
    const visible = filteredTaskIds();
    const presets = [
      ["single", "先试一题", "单题端到端快速验证", 1],
      ["smoke", "快速回归 Smoke", "C1–C7 七类视觉能力各取 1 题", bench.suites.smoke.length],
      ["core", "完整回归 Core", "覆盖核心题单全部 26 题（含契约边界）", bench.suites.core.length],
    ];

    return `
      <div class="preset-row">
        ${presets.map(([key, name, desc, count]) => `
          <button type="button" class="preset-card" data-preset="${key}" aria-pressed="${state.benchPreset === key}">
            <strong><span>${name}</span><span class="pill tone-active no-dot">${count} 题</span></strong>
            <span>${desc}</span>
          </button>`).join("")}
      </div>

      <div class="filter-bar">
        <div class="filter-group">
          <button type="button" class="chip-filter" data-bcat="ALL" aria-pressed="${state.benchCatFilter === "ALL"}">全部类目</button>
          ${Object.entries(CAT_LABELS).map(([k, lbl]) => `
            <button type="button" class="chip-filter" data-bcat="${k}" aria-pressed="${state.benchCatFilter === k}">${lbl.split(" ")[0]}</button>
          `).join("")}
        </div>
        <div class="filter-group">
          <select id="bench-comp-filter" aria-label="按复杂度筛选">
            <option value="ALL" ${state.benchCompFilter === "ALL" ? "selected" : ""}>全部复杂度</option>
            <option value="S1" ${state.benchCompFilter === "S1" ? "selected" : ""}>S1 单一主体</option>
            <option value="S2" ${state.benchCompFilter === "S2" ? "selected" : ""}>S2 多层结构</option>
            <option value="S3" ${state.benchCompFilter === "S3" ? "selected" : ""}>S3 强耦合复合</option>
          </select>
          <select id="bench-mode-filter" aria-label="按评测模式筛选">
            <option value="ALL" ${state.benchModeFilter === "ALL" ? "selected" : ""}>全部模式</option>
            <option value="appearance" ${state.benchModeFilter === "appearance" ? "selected" : ""}>外观复现</option>
            <option value="mechanism" ${state.benchModeFilter === "mechanism" ? "selected" : ""}>机理变参</option>
            <option value="boundary" ${state.benchModeFilter === "boundary" ? "selected" : ""}>契约边界</option>
          </select>
          <button type="button" class="chip-filter" data-toggle-paired aria-pressed="${state.benchPairedOnly}">仅看对照组 paired_with</button>
          <input type="search" id="bench-search" value="${esc(state.benchSearch)}" placeholder="搜索题号/标题" style="width:150px">
        </div>
      </div>

      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px">
        <span class="tiny">当前筛选显示 ${visible.length} 题 · 已勾选 <b class="mono" style="color:var(--ink)">${state.benchSelected.size}</b> 题 · 仅向 Agent 暴露脱敏 <code>AgentBenchmarkInput</code></span>
        <div class="inspector-toolbar-group">
          <button type="button" class="btn xs secondary" data-select-visible>全选当前结果</button>
          <button type="button" class="btn xs secondary" data-clear-selected>清空已选</button>
          <button type="button" class="btn primary sm" data-start-batch ${state.benchSelected.size ? "" : "disabled"}>启动评测批次（${state.benchSelected.size} 题）→</button>
        </div>
      </div>

      <div class="gallery-grid">
        ${visible.map((id) => {
          const t = bench.tasks[id];
          const inp = t.input;
          const picked = state.benchSelected.has(id);
          const pair = PAIRED_MAP[id];
          const frames = inp.eval_times?.length || 1;
          return `
            <article class="task-card ${picked ? "selected" : ""}">
              <div class="task-thumb-box">
                <img src="${bench.thumbs[inp.asset_id] || ""}" alt="${esc(t.title)}" loading="lazy">
                <label class="task-pick-overlay">
                  <input type="checkbox" data-pick-task="${id}" ${picked ? "checked" : ""}>
                  <span class="mono">${id}</span>
                </label>
                <span class="task-cat-badge">${esc(inp.primary_category)} · ${esc(inp.complexity)}</span>
              </div>
              <div class="task-card-body">
                <h3>${esc(t.title)}</h3>
                <p class="task-card-prompt">${esc(inp.generation_prompt)}</p>
                <div class="task-tags">
                  <span class="mini-tag ${t.mode === "mechanism" ? "mech" : ""}">${esc(MODE_LABELS[t.mode] || t.mode)}</span>
                  <span class="mini-tag">${inp.width}×${inp.height}</span>
                  ${frames > 1 ? `<span class="mini-tag time">${frames} 帧动效</span>` : ""}
                  ${inp.uniform_specs?.length ? `<span class="mini-tag mech">${inp.uniform_specs.length} uniforms</span>` : ""}
                  ${pair ? `<span class="mini-tag paired">↔ ${pair}</span>` : ""}
                </div>
              </div>
              <div class="task-card-foot">
                <button type="button" class="text-btn" data-inspect-task="${id}">脱敏输入 JSON ↗</button>
                <button type="button" class="btn xs secondary" data-quick-single="${id}">单跑此题</button>
              </div>
            </article>
          `;
        }).join("")}
      </div>
    `;
  }

  function renderProgressTab() {
    const b = state.activeBatch;
    if (!b) {
      return `
        <div class="card" style="padding:26px;text-align:center;display:grid;gap:10px;justify-items:center">
          <h2>当前没有运行中的评测批次</h2>
          <p class="tiny">从「题库画廊」勾选题目并启动批次；到达门禁的题目将自动聚合到 Studio 连续审阅队列。</p>
          <button type="button" class="btn primary sm" data-bench-tab="gallery">前往题库画廊 →</button>
        </div>
      `;
    }
    const pendingJobs = b.jobs.filter((j) => isPendingRun(records.get(j.run)));
    const accepted = b.jobs.filter((j) => records.get(j.run)?.phase === "delivered").length;
    const archived = b.jobs.filter((j) => records.get(j.run)?.phase === "archived").length;

    return `
      <div class="card" style="padding:14px 16px;display:flex;justify-content:space-between;align-items:center;gap:14px;flex-wrap:wrap">
        <div>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <h2 style="font-size:16px">批次 ${esc(b.id)}</h2>
            <span class="pill tone-wait">待人工门禁 ${pendingJobs.length} 题</span>
            <span class="pill tone-done">已验收 ${accepted}</span>
            <span class="pill tone-plain">已归档 ${archived}</span>
          </div>
          <p class="tiny" style="margin-top:4px">所有需要人工审核的题目均在 Studio 完整视觉检验台中逐题过门禁，支持 J / K 快捷键快速切题。</p>
        </div>
        <div class="inspector-toolbar-group">
          <button type="button" class="btn primary" data-enter-queue ${pendingJobs.length ? "" : "disabled"}>进入 Studio 连续审阅（${pendingJobs.length} 题）→</button>
          <button type="button" class="btn secondary sm" data-bench-tab="report">查看能力矩阵报告</button>
        </div>
      </div>

      <div class="card" style="overflow:hidden">
        <table class="data-table">
          <thead><tr><th>#</th><th>题目</th><th>类别 / 复杂度</th><th>当前阶段</th><th>视觉结论</th><th>操作</th></tr></thead>
          <tbody>
            ${b.jobs.map((j, idx) => {
              const t = bench.tasks[j.tid];
              const rec = records.get(j.run);
              const tone = rec?.phase === "delivered" ? "done" : isPendingRun(rec) ? "wait" : "plain";
              const visual = rec?.phase === "delivered" ? "人工已验收" : "未评测";
              return `
                <tr>
                  <td class="mono tiny">${idx + 1}</td>
                  <td><strong>${esc(j.tid)}</strong> · ${esc(t.title)}</td>
                  <td class="mono tiny">${esc(t.input.primary_category)} · ${esc(t.input.complexity)}</td>
                  <td><span class="pill tone-${tone}">${esc(rec?.outcome || j.state)}</span></td>
                  <td class="tiny">${visual}</td>
                  <td><button type="button" class="btn xs secondary" data-open-batch-run="${esc(j.run)}">在 Studio 打开 →</button></td>
                </tr>`;
            }).join("")}
          </tbody>
        </table>
      </div>
    `;
  }

  // Item 9: 热力矩阵单元格点击下钻 + 一键勾选未通过题重跑
  function renderReportTab() {
    const { baseline, experiment } = benchHistory;
    const ids = bench.suites.core;
    const countPass = (res) => ids.filter((id) => res[id]?.status === "accepted").length;
    const basePass = countPass(baseline.results);
    const expPass = countPass(experiment.results);
    const baseRate = Math.round((basePass / ids.length) * 100);
    const expRate = Math.round((expPass / ids.length) * 100);
    const newlyPassed = ids.filter((id) => experiment.results[id].status === "accepted" && baseline.results[id].status !== "accepted");
    const newlyRegressed = ids.filter((id) => experiment.results[id].status !== "accepted" && baseline.results[id].status === "accepted");
    const failedIds = ids.filter((id) => experiment.results[id].status !== "accepted");

    const cats = Object.keys(CAT_LABELS);
    const comps = ["S1", "S2", "S3"];
    const cellStats = (cat, comp) => {
      const group = ids.filter((id) => bench.tasks[id].input.primary_category === cat && bench.tasks[id].input.complexity === comp);
      if (!group.length) return null;
      const pass = group.filter((id) => experiment.results[id].status === "accepted").length;
      const bPass = group.filter((id) => baseline.results[id].status === "accepted").length;
      return { total: group.length, pass, delta: pass - bPass, group };
    };

    const dd = state.benchDrilldown;
    const ddStats = dd && cellStats(dd.cat, dd.comp);

    const pairedRows = [
      ["T-C4-03", "T-C7-R01", "多层玻璃叠圆 vs 缺少折射背景上下文的边界题"],
      ["T-C6-14", "T-C7-R02", "4 帧时序波纹动效 vs 缺关键帧边界题"],
    ];

    return `
      <div class="kpi-strip">
        <div class="kpi-box">
          <small>Core 26 题人工验收通过率</small>
          <strong>${expRate}% <span class="tiny">(${expPass}/26)</span></strong>
          <span class="kpi-delta up">+${expRate - baseRate}% 较基线 v0.9 (${basePass}/26)</span>
        </div>
        <div class="kpi-box">
          <small>跨批次变化（v1.0 vs v0.9）</small>
          <strong>+${newlyPassed.length} / −${newlyRegressed.length}</strong>
          <span class="tiny">新增通过 ${newlyPassed.length} 题 · 新增回归 ${newlyRegressed.length} 题</span>
        </div>
        <div class="kpi-box">
          <small>平均工作流大轮次</small>
          <strong>${experiment.avgRounds} 轮</strong>
          <span class="kpi-delta up">−${(baseline.avgRounds - experiment.avgRounds).toFixed(1)} 轮（微回路减少往返）</span>
        </div>
        <div class="kpi-box">
          <small>累计输出 Token 成本</small>
          <strong>${(experiment.totalOutputTokens / 1e6).toFixed(2)}M</strong>
          <span class="kpi-delta up">−29.2% 较基线 ${(baseline.totalOutputTokens / 1e6).toFixed(2)}M</span>
        </div>
      </div>

      <div class="card" style="padding:14px 16px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px">
          <div>
            <h2 style="font-size:14px">能力热力矩阵 · C1–C7 主考点 × S1–S3 结构复杂度（点击任意单元格下钻）</h2>
            <span class="tiny">对比对象：${esc(experiment.label)} vs ${esc(baseline.label)}</span>
          </div>
          <div class="inspector-toolbar-group">
            <button type="button" class="btn sm primary" data-rerun-failed>一键重跑本批未通过题（${failedIds.length} 题）→</button>
          </div>
        </div>
        <table class="heatmap-table">
          <thead><tr><th style="width:170px">视觉能力分类</th><th>S1 · 单一主体 / 纯场</th><th>S2 · 多元素分层</th><th>S3 · 强耦合复合</th></tr></thead>
          <tbody>
            ${cats.map((cat) => `
              <tr>
                <th>${esc(CAT_LABELS[cat])}</th>
                ${comps.map((comp) => {
                  const st = cellStats(cat, comp);
                  if (!st) return `<td><div class="heat-cell empty">—</div></td>`;
                  const ratio = st.pass / st.total;
                  const cls = ratio >= 0.8 ? "high" : ratio >= 0.45 ? "mid" : "low";
                  const active = dd?.cat === cat && dd?.comp === comp;
                  return `<td><button type="button" class="heat-cell ${cls}" data-drill="${cat}:${comp}" aria-pressed="${active}"><b>${st.pass} / ${st.total}</b><small>${st.delta > 0 ? `+${st.delta} 提升` : st.delta < 0 ? `${st.delta} 回归` : "持平"} · 点击查看</small></button></td>`;
                }).join("")}
              </tr>`).join("")}
          </tbody>
        </table>

        ${ddStats ? `
          <div class="drilldown-panel">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <strong>下钻详情：${esc(CAT_LABELS[dd.cat])} × ${dd.comp}（共 ${ddStats.total} 题，通过 ${ddStats.pass} 题）</strong>
              <div class="inspector-toolbar-group">
                <button type="button" class="btn xs primary" data-rerun-cell="${dd.cat}:${dd.comp}">勾选本组题目去重跑 →</button>
                <button type="button" class="btn xs secondary" data-close-drill>关闭下钻</button>
              </div>
            </div>
            <table class="data-table">
              <thead><tr><th>题号与名称</th><th>v0.9 基线</th><th>v1.0 当前</th><th>轮次 / Token</th><th>操作</th></tr></thead>
              <tbody>
                ${ddStats.group.map((id) => {
                  const t = bench.tasks[id];
                  const br = baseline.results[id];
                  const er = experiment.results[id];
                  const statusLbl = (s) => (s === "accepted" ? ["已通过", "done"] : s === "blocked" ? ["受阻", "error"] : ["需修订", "wait"]);
                  const [bTxt, bTone] = statusLbl(br.status);
                  const [eTxt, eTone] = statusLbl(er.status);
                  return `
                    <tr>
                      <td><strong class="mono">${id}</strong> · ${esc(t.title)}</td>
                      <td><span class="pill tone-${bTone}">${bTxt}</span></td>
                      <td><span class="pill tone-${eTone}">${eTxt}</span></td>
                      <td class="mono tiny">${er.rounds} 轮 · ${(er.tokens / 1000).toFixed(1)}k</td>
                      <td><button type="button" class="btn xs secondary" data-quick-single="${id}">单跑此题 →</button></td>
                    </tr>`;
                }).join("")}
              </tbody>
            </table>
          </div>
        ` : ""}
      </div>

      <div class="card" style="padding:14px 16px">
        <h2 style="font-size:14px;margin-bottom:8px">对称对照组核对（paired_with：正样本 vs 契约边界题）</h2>
        <table class="data-table">
          <thead><tr><th>正样本题</th><th>v1.0 结果</th><th>对应边界题</th><th>v1.0 边界守卫</th><th>对照说明</th></tr></thead>
          <tbody>
            ${pairedRows.map(([pos, bnd, note]) => {
              const pOk = experiment.results[pos]?.status === "accepted";
              const bOk = experiment.results[bnd]?.status === "accepted";
              return `
                <tr>
                  <td class="mono">${pos} · ${esc(bench.tasks[pos]?.title || "")}</td>
                  <td><span class="pill tone-${pOk ? "done" : "wait"}">${pOk ? "外观复现通过" : "需修订"}</span></td>
                  <td class="mono">${bnd} · ${esc(bench.tasks[bnd]?.title || "")}</td>
                  <td><span class="pill tone-${bOk ? "done" : "error"}">${bOk ? "正确止损/声明缺口" : "边界失守"}</span></td>
                  <td class="tiny">${esc(note)}</td>
                </tr>`;
            }).join("")}
          </tbody>
        </table>
      </div>
    `;
  }

  function render() {
    if (!container) return;
    container.innerHTML = `
      <div class="bench-wrap">
        <div class="bench-inner">
          <header class="bench-header">
            <div>
              <span class="tiny mono">shader_benchmark_v1 · shader_effects_v0（26 核心题 / 7 类能力）</span>
              <h1>评测中心</h1>
            </div>
            <div class="seg" role="tablist">
              <button type="button" data-bench-tab="gallery" aria-pressed="${state.benchSubTab === "gallery"}">题库画廊与发起</button>
              <button type="button" data-bench-tab="progress" aria-pressed="${state.benchSubTab === "progress"}">当前批次进度${state.activeBatch ? ` (${state.activeBatch.jobs.length})` : ""}</button>
              <button type="button" data-bench-tab="report" aria-pressed="${state.benchSubTab === "report"}">能力矩阵与跨批次对比</button>
            </div>
          </header>
          ${state.benchSubTab === "gallery" ? renderGalleryTab() : state.benchSubTab === "progress" ? renderProgressTab() : renderReportTab()}
        </div>
      </div>
    `;
  }

  function init(el) {
    container = el;

    container.addEventListener("input", (e) => {
      if (e.target.id === "bench-search") {
        state.benchSearch = e.target.value;
        render();
        const inp = container.querySelector("#bench-search");
        if (inp) { inp.focus(); inp.setSelectionRange(inp.value.length, inp.value.length); }
      }
    });

    container.addEventListener("change", (e) => {
      if (e.target.id === "bench-comp-filter") { state.benchCompFilter = e.target.value; render(); }
      if (e.target.id === "bench-mode-filter") { state.benchModeFilter = e.target.value; render(); }
      if (e.target.dataset.pickTask) {
        const id = e.target.dataset.pickTask;
        if (e.target.checked) state.benchSelected.add(id); else state.benchSelected.delete(id);
        state.benchPreset = "custom";
        render();
      }
    });

    container.addEventListener("click", (e) => {
      const btn = e.target.closest("button");
      if (!btn || btn.disabled) return;
      const d = btn.dataset;

      if (d.benchTab) { state.benchSubTab = d.benchTab; render(); return; }
      if (d.preset) {
        state.benchPreset = d.preset;
        if (d.preset === "single") state.benchSelected = new Set([bench.suites.core[0]]);
        else if (d.preset === "smoke") state.benchSelected = new Set(bench.suites.smoke);
        else state.benchSelected = new Set(bench.suites.core);
        render();
        return;
      }
      if (d.bcat) { state.benchCatFilter = d.bcat; render(); return; }
      if ("togglePaired" in d) { state.benchPairedOnly = !state.benchPairedOnly; render(); return; }
      if ("selectVisible" in d) { filteredTaskIds().forEach((id) => state.benchSelected.add(id)); state.benchPreset = "custom"; render(); return; }
      if ("clearSelected" in d) { state.benchSelected.clear(); state.benchPreset = "custom"; render(); return; }
      if (d.inspectTask) {
        const t = bench.tasks[d.inspectTask];
        openArtifactModal(`${d.inspectTask} · ${t.title}`, "AgentBenchmarkInput（已脱敏）", t.input.reference_image_path, t.input);
        return;
      }
      if (d.drill) {
        const [cat, comp] = d.drill.split(":");
        if (state.benchDrilldown?.cat === cat && state.benchDrilldown?.comp === comp) state.benchDrilldown = null;
        else state.benchDrilldown = { cat, comp };
        render();
        return;
      }
      if ("closeDrill" in d) { state.benchDrilldown = null; render(); return; }
      if (d.rerunCell) {
        const [cat, comp] = d.rerunCell.split(":");
        const group = bench.suites.core.filter((id) => bench.tasks[id].input.primary_category === cat && bench.tasks[id].input.complexity === comp);
        state.benchSelected = new Set(group);
        state.benchPreset = "custom";
        startBatch();
        return;
      }
      if ("rerunFailed" in d) {
        const failed = bench.suites.core.filter((id) => benchHistory.experiment.results[id].status !== "accepted");
        state.benchSelected = new Set(failed);
        state.benchPreset = "custom";
        startBatch();
        return;
      }
      if (d.quickSingle) {
        state.benchPreset = "single";
        state.benchSelected = new Set([d.quickSingle]);
        startBatch();
        return;
      }
      if ("startBatch" in d) { startBatch(); return; }
      if ("enterQueue" in d) { enterContinuousReview(); return; }
      if (d.openBatchRun) {
        const rec = records.get(d.openBatchRun);
        if (rec?.phase === "queued") {
          const t = bench.tasks[rec.batchTaskId];
          activateQueuedJob(rec, rec.batchTaskId, t, t?.input);
        }
        enterContinuousReview(d.openBatchRun);
        return;
      }
    });
  }

  return { init, render, wakeNextQueuedInBatch };
})();
