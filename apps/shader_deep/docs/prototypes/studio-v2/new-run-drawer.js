"use strict";

// 全局模态抽屉：新建运行（完整工作流 / 单 Agent 调试 / 导入外部 CLI 产物）
// 第二轮升级：补齐「独立评审 Agent」双图并排选择（参考 PNG + 待评审候选 PNG）与 local 模式 target_kind / 局部裁剪框字段。
window.SDNEWRUN = (function () {
  const { esc, state, records, archive, selectRun, toast, TARGETS, DIM_LABELS, PARAMETERIZED_SPHERE_GLSL } = window.SD;

  let dialog = null;
  let shell = null;
  let draftPrompt = "按输入 PNG 的原始画布，用单 Pass GLSL 复现画面主体、颜色渐变、高光与阴影关系。";
  let draftName = "";
  let draftBg = "透明";
  let draftVisualMemory = true;
  let draftMaxRounds = 4;
  let draftMaxTokens = 256000;
  let draftTime = 0;
  let draftReviewMode = "visual"; // visual | json
  let draftReviewScope = "scene"; // scene | local
  let draftReviewTargetKind = "feature"; // feature | element
  let draftReviewTargetName = "F5 左上贴缘月牙高光";
  let draftReviewRegion = { left: 78, top: 44, right: 245, bottom: 180 };
  let draftReviewProtocol = "visual_review_v2";
  let draftRenderedPreset = "cand1";
  let draftReviewChecks = {
    content: ["主体元素完整存在"],
    layout: ["构图位置与画面比例匹配"],
    shape: ["外轮廓与边缘过渡一致"],
    color: ["主色调与明暗渐变一致"],
    surface: ["高光与表面质感匹配"],
    relations: ["阴影与背景衔接自然"],
  };
  let selectedObsRun = "run-nfpsol7c";
  let selectedPlanRun = "run-live-gate-a";
  let selectedSketchId = "S1";
  let selectedAltIdx = "";
  let customReviewJson = "";
  let importStatus = "";

  function defaultRef() {
    if (state.newRunRefImage) return state.newRunRefImage;
    return {
      name: "reference.png（内置粉色光泽球示例）",
      width: archive.width,
      height: archive.height,
      dataUrl: archive.documents.reference.body,
    };
  }

  function defaultRendered() {
    if (state.newRunRenderedImage) return state.newRunRenderedImage;
    const map = {
      cand1: { name: "candidate-002.png（R1 首轮候选）", dataUrl: archive.documents["candidate1-preview"].body },
      cand2: { name: "candidate-002.png（R3 回归轮候选）", dataUrl: archive.documents["candidate2-preview"].body },
      cand3: { name: "candidate-001.png（R4 最终候选）", dataUrl: archive.documents["candidate3-preview"].body },
    };
    const chosen = map[draftRenderedPreset] || map.cand1;
    return { name: chosen.name, width: archive.width, height: archive.height, dataUrl: chosen.dataUrl };
  }

  function loadImageFile(file, role = "ref") {
    if (!file || !file.type.includes("png")) {
      toast("请选择 PNG 格式图片（最大 12 MB）");
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      const im = new Image();
      im.onload = () => {
        const obj = { name: file.name, width: im.naturalWidth, height: im.naturalHeight, dataUrl: reader.result };
        if (role === "rendered") state.newRunRenderedImage = obj;
        else state.newRunRefImage = obj;
        toast(`已载入${role === "rendered" ? "待评审渲染图" : "参考图"}：${file.name} (${im.naturalWidth}×${im.naturalHeight})`);
        render();
      };
      im.src = reader.result;
    };
    reader.readAsDataURL(file);
  }

  function renderDropzone() {
    const ref = defaultRef();
    return `
      <div class="dropzone" id="nr-dropzone">
        <div class="dropzone-preview"><img src="${ref.dataUrl}" alt="参考图预览"></div>
        <div style="display:grid;gap:5px;min-width:0;flex:1">
          <strong style="font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(ref.name)}</strong>
          <span class="tiny mono">${ref.width} × ${ref.height} px · 支持拖拽或按 Cmd/Ctrl+V 粘贴 PNG</span>
          <div class="inspector-toolbar-group" style="margin-top:3px">
            <label class="btn xs secondary" style="position:relative;overflow:hidden;cursor:pointer">
              选择本地 PNG
              <input type="file" id="nr-file-input" accept="image/png,.png" style="position:absolute;inset:0;opacity:0;cursor:pointer">
            </label>
            <button type="button" class="btn xs secondary" data-use-orange-ref>换橙色圆形示例</button>
          </div>
        </div>
      </div>
    `;
  }

  // Item 2: 独立评审专用的双图并排选择器（左参考 PNG + 右待评审渲染 PNG，双框均支持拖拽上传）
  function renderDualReviewDropzone() {
    const ref = defaultRef();
    const rend = defaultRendered();
    return `
      <div class="dual-drop-grid">
        <div class="mini-drop" data-drop-role="ref">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <strong style="font-size:12px">1. 固定参考 PNG</strong>
            <span class="tiny mono">${ref.width}×${ref.height}</span>
          </div>
          <div class="mini-drop-thumb"><img src="${ref.dataUrl}" alt="固定参考 PNG"></div>
          <span class="tiny" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(ref.name)}</span>
          <label class="btn xs secondary" style="position:relative;overflow:hidden;cursor:pointer">
            上传或拖入参考 PNG
            <input type="file" id="nr-file-input" accept="image/png,.png" style="position:absolute;inset:0;opacity:0;cursor:pointer">
          </label>
        </div>

        <div class="mini-drop" data-drop-role="rendered">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <strong style="font-size:12px">2. 待评审渲染 PNG（必选）</strong>
            <span class="tiny mono">${rend.width}×${rend.height}</span>
          </div>
          <div class="mini-drop-thumb"><img src="${rend.dataUrl}" alt="待评审渲染 PNG"></div>
          <select id="nr-rendered-preset" aria-label="选择历史候选渲染图">
            <option value="cand1" ${!state.newRunRenderedImage && draftRenderedPreset === "cand1" ? "selected" : ""}>历史候选 · R1 C002（首轮）</option>
            <option value="cand2" ${!state.newRunRenderedImage && draftRenderedPreset === "cand2" ? "selected" : ""}>历史候选 · R3 C002（含回归）</option>
            <option value="cand3" ${!state.newRunRenderedImage && draftRenderedPreset === "cand3" ? "selected" : ""}>历史候选 · R4 C001（最终）</option>
            ${state.newRunRenderedImage ? `<option value="custom" selected>本地上传 · ${esc(state.newRunRenderedImage.name)}</option>` : ""}
          </select>
          <label class="btn xs secondary" style="position:relative;overflow:hidden;cursor:pointer">
            上传或拖入渲染 PNG
            <input type="file" id="nr-rendered-file" accept="image/png,.png" style="position:absolute;inset:0;opacity:0;cursor:pointer">
          </label>
        </div>
      </div>
    `;
  }

  function renderWorkflowTab() {
    return `
      <div class="sketch-preview-card" style="border-left:3px solid var(--violet)">
        <strong>主推路径 · 分阶段生成与双门禁验收</strong>
        <span class="tiny">自动串联：观察 E/F/R → 规划 M/S → 门禁 A（路线与 V2 标准冻结）→ 生成/数值优化 → 独立盲评 → 诊断 → 门禁 B。</span>
      </div>
      ${renderDropzone()}
      <div class="field">
        <label for="nr-name">运行名称（可选）</label>
        <input type="text" id="nr-name" value="${esc(draftName)}" placeholder="例如：玻璃按钮边缘光复现">
      </div>
      <div class="field">
        <label for="nr-prompt">整图复现要求</label>
        <textarea id="nr-prompt" rows="3" required>${esc(draftPrompt)}</textarea>
      </div>
      <details class="accordion" open>
        <summary><span>预算、视觉记忆与渲染条件</span><span class="tiny mono">默认沿用原图像素画布</span></summary>
        <div class="accordion-body">
          <div class="field-grid-3">
            <div class="field"><label for="nr-rounds">最多大轮次</label><input id="nr-rounds" type="number" min="1" max="5" value="${draftMaxRounds}"></div>
            <div class="field"><label for="nr-tokens">输出 Token 预算</label><input id="nr-tokens" type="number" min="1000" step="1000" value="${draftMaxTokens}"></div>
            <div class="field"><label for="nr-time">初始时刻 t (s)</label><input id="nr-time" type="number" step="0.1" value="${draftTime}"></div>
          </div>
          <div class="field-grid-2">
            <div class="field"><label for="nr-bg">背景要求</label><input id="nr-bg" type="text" value="${esc(draftBg)}"></div>
            <label style="display:flex;align-items:center;gap:8px;margin-top:18px;font-size:12px">
              <input type="checkbox" id="nr-vm" ${draftVisualMemory ? "checked" : ""}>
              <span>启用按需视觉记忆（VISTA）</span>
            </label>
          </div>
        </div>
      </details>
    `;
  }

  function renderAgentTab() {
    const t = TARGETS[state.newRunAgent] || TARGETS.analysis;
    const planRec = records.get(selectedPlanRun) || records.get("run-live-gate-a");
    const sketches = planRec?.documents?.sketches?.body || [];
    const sk = sketches.find((s) => s.id === selectedSketchId) || sketches[0];

    let specific = "";
    if (state.newRunAgent === "analysis") {
      specific = `${renderDropzone()}<div class="field"><label for="nr-prompt">观察要求</label><textarea id="nr-prompt" rows="3">${esc(draftPrompt)}</textarea></div>`;
    } else if (state.newRunAgent === "planning") {
      specific = `
        <div class="field">
          <label for="nr-obs-source">上游观察包（scene_observations_v1）</label>
          <select id="nr-obs-source">
            <option value="run-nfpsol7c" ${selectedObsRun === "run-nfpsol7c" ? "selected" : ""}>粉色光泽球 · analysis/run-tdxkifde/report（3E / 8F / 3R）</option>
            <option value="run-ndouxonn" ${selectedObsRun === "run-ndouxonn" ? "selected" : ""}>橙色圆形 · 已发布观察包</option>
          </select>
        </div>
        <div class="field"><label for="nr-prompt">规划要求</label><textarea id="nr-prompt" rows="3">按原图规划完整单 Pass GLSL 实现方案，标出高风险点与备选路线。</textarea></div>`;
    } else if (state.newRunAgent === "generation") {
      specific = `
        <div class="field">
          <label>上游规划包（scene_planning_v1）</label>
          <select id="nr-plan-source">
            <option value="run-live-gate-a" ${selectedPlanRun === "run-live-gate-a" ? "selected" : ""}>粉色光泽球 · 规划包（含备选与高风险点）</option>
            <option value="run-nfpsol7c" ${selectedPlanRun === "run-nfpsol7c" ? "selected" : ""}>粉色光泽球 · 历史规划包 run-2xzpe21v</option>
          </select>
        </div>
        ${sk ? `
          <div class="sketch-preview-card">
            <div style="display:flex;justify-content:space-between;align-items:center">
              <strong>已选方案：${esc(sk.id)} · ${esc(sk.name)}</strong>
              <span class="pill tone-active no-dot">505×527 · t=0s</span>
            </div>
            <p class="tiny">${esc(sk.composition || "整图组合方案")}</p>
            ${sk.gaps?.length ? `<p class="tiny" style="color:var(--amber)">方案缺口：${esc(sk.gaps[0].description)}</p>` : `<p class="tiny" style="color:var(--mint)">无已知必要缺口</p>`}
            ${sk.alternatives?.length ? `
              <div class="field" style="margin-top:4px">
                <label for="nr-alt">局部备选（核对原因后再选）</label>
                <select id="nr-alt">
                  <option value="">默认组合</option>
                  ${sk.alternatives.map((a, i) => `<option value="${i}" ${String(i) === selectedAltIdx ? "selected" : ""}>备选 ${i + 1} · ${esc(a.reason)}</option>`).join("")}
                </select>
              </div>` : ""}
          </div>` : ""}
        <div class="field-grid-2">
          <div class="field"><label for="nr-bg">背景要求</label><input id="nr-bg" type="text" value="${esc(draftBg)}"></div>
          <label style="display:flex;align-items:center;gap:8px;margin-top:18px;font-size:12px">
            <input type="checkbox" id="nr-vm" ${draftVisualMemory ? "checked" : ""}>
            <span>启用按需视觉记忆</span>
          </label>
        </div>`;
    } else {
      const reviewReqObj = {
        protocol: draftReviewProtocol,
        scope: draftReviewScope,
        ...(draftReviewScope === "local" ? {
          target_kind: draftReviewTargetKind,
          target: draftReviewTargetName,
          reference_region: draftReviewRegion,
          rendered_region: draftReviewRegion,
        } : {
          target: "整图",
        }),
        requirements: draftPrompt,
        dimensions: Object.entries(draftReviewChecks).map(([id, checks]) => (
          checks.length ? { id, required_checks: checks } : { id, excluded_checks: ["本轮不纳入必查"] }
        )),
      };

      specific = `
        ${renderDualReviewDropzone()}
        <div class="field-grid-2">
          <div class="field">
            <label for="nr-rev-scope">评审范围（scope）</label>
            <select id="nr-rev-scope">
              <option value="scene" ${draftReviewScope === "scene" ? "selected" : ""}>整图（scene）</option>
              <option value="local" ${draftReviewScope === "local" ? "selected" : ""}>局部（local · 需填 target_kind）</option>
            </select>
          </div>
          <div class="field">
            <label for="nr-rev-proto">评审协议（protocol）</label>
            <select id="nr-rev-proto">
              <option value="visual_review_v2" ${draftReviewProtocol === "visual_review_v2" ? "selected" : ""}>V2 逐项评审（推荐）</option>
              <option value="visual_review_v1" ${draftReviewProtocol === "visual_review_v1" ? "selected" : ""}>V1 整份六维评审</option>
            </select>
          </div>
        </div>
        ${draftReviewScope === "local" ? `
          <div class="sketch-preview-card" style="border-color:var(--violet-border)">
            <div class="field-grid-2">
              <div class="field">
                <label for="nr-rev-tk">局部目标类型（target_kind · 必填）</label>
                <select id="nr-rev-tk">
                  <option value="feature" ${draftReviewTargetKind === "feature" ? "selected" : ""}>特征（feature）</option>
                  <option value="element" ${draftReviewTargetKind === "element" ? "selected" : ""}>元素（element）</option>
                </select>
              </div>
              <div class="field">
                <label for="nr-rev-tname">目标名称（target · 必填）</label>
                <input type="text" id="nr-rev-tname" value="${esc(draftReviewTargetName)}">
              </div>
            </div>
            <div class="field">
              <label>成对裁剪像素窗口（left, top, right, bottom）</label>
              <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:6px">
                ${["left", "top", "right", "bottom"].map((k) => `<input type="number" data-nr-reg="${k}" value="${draftReviewRegion[k]}" aria-label="${k}">`).join("")}
              </div>
            </div>
          </div>
        ` : ""}
        <div style="display:flex;justify-content:space-between;align-items:center">
          <strong style="font-size:12px">六维评审任务构造器</strong>
          <div class="seg">
            <button type="button" data-rev-mode="visual" aria-pressed="${draftReviewMode === "visual"}">可视化表单</button>
            <button type="button" data-rev-mode="json" aria-pressed="${draftReviewMode === "json"}">JSON 源码</button>
          </div>
        </div>
        ${draftReviewMode === "visual" ? `
          <div style="display:grid;gap:6px">
            ${Object.entries(draftReviewChecks).map(([id, list]) => `
              <div class="criteria-dim">
                <div class="criteria-dim-head"><span>${esc(DIM_LABELS[id])}</span><span class="tiny mono">${list.length} 项必查</span></div>
                <input type="text" data-nr-dim="${id}" value="${esc(list.join("；"))}" placeholder="用分号分隔必查项，留空自动归为排除">
              </div>`).join("")}
          </div>` : `<textarea id="nr-rev-json" rows="9" class="mono" spellcheck="false" aria-label="评审任务 JSON 源码">${esc(customReviewJson || JSON.stringify(reviewReqObj, null, 2))}</textarea>`}
      `;
    }

    return `
      <div class="seg" style="width:100%">
        ${["analysis", "planning", "generation", "review"].map((k) => `
          <button type="button" style="flex:1" data-nr-agent="${k}" aria-pressed="${state.newRunAgent === k}">${TARGETS[k].label.replace(" Agent", "")}</button>
        `).join("")}
      </div>
      <div class="sketch-preview-card">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          <span class="mono tiny" style="color:var(--violet)">${esc(t.entry)}</span>
          <span class="tiny">${esc(t.from)} → ${esc(t.to)}</span>
        </div>
      </div>
      ${state.newRunHandoff ? `<div class="replay-banner"><span>已自动绑定上游：${esc(state.newRunHandoff.label)}</span><button type="button" class="text-btn" data-clear-handoff>解除绑定</button></div>` : ""}
      ${specific}
      <div class="sketch-preview-card" style="flex-direction:row;display:flex;justify-content:space-between;align-items:center">
        <span class="tiny">想直接调试单 Pass GLSL 或实时拖动 Uniforms？无需填表单：</span>
        <button type="button" class="btn xs secondary" data-jump-lab>打开 GLSL 沙盒 →</button>
      </div>
    `;
  }

  function renderImportTab() {
    return `
      <div class="sketch-preview-card">
        <strong>导入本地 CLI 产物（替代旧版手动登记表单）</strong>
        <span class="tiny">支持直接导入终端跑出的 <code>scene_observations_v1</code> / <code>scene_planning_v1</code> 报告目录，或导入外部 <code>.glsl</code> 直接进入沙盒验证。</span>
      </div>
      <div class="field">
        <label>选择已发布的报告包目录（含 manifest.json）</label>
        <input type="file" id="nr-import-dir" webkitdirectory multiple>
      </div>
      ${importStatus ? `<p class="tiny" style="color:var(--mint)">${esc(importStatus)}</p>` : ""}
    `;
  }

  function render() {
    if (!shell) return;
    shell.innerHTML = `
      <header class="dialog-head">
        <div>
          <span class="tiny mono">新建或衔接运行 · 不打断当前画布</span>
          <h2 id="new-run-title">新建运行</h2>
        </div>
        <button type="button" class="icon-btn" data-close-new aria-label="关闭新建抽屉">×</button>
      </header>
      <div class="dialog-body">
        <div class="seg" style="width:100%">
          <button type="button" style="flex:1" data-nr-tab="workflow" aria-pressed="${state.newRunTab === "workflow"}">完整工作流（推荐）</button>
          <button type="button" style="flex:1" data-nr-tab="agent" aria-pressed="${state.newRunTab === "agent"}">单 Agent 调试</button>
          <button type="button" style="flex:1" data-nr-tab="import" aria-pressed="${state.newRunTab === "import"}">导入外部 CLI 产物</button>
        </div>
        ${state.newRunTab === "workflow" ? renderWorkflowTab() : state.newRunTab === "agent" ? renderAgentTab() : renderImportTab()}
      </div>
      <footer class="dialog-foot">
        <span class="tiny">当前模型：OpenRouter · glm-4.5v（原型模拟不扣费）</span>
        <div class="inspector-toolbar-group">
          <button type="button" class="btn secondary sm" data-close-new>取消</button>
          ${state.newRunTab !== "import" ? `<button type="button" class="btn primary" data-submit-new-run>${state.newRunTab === "workflow" ? "启动工作流（到达门禁 A）→" : "创建单模块任务 →"}</button>` : ""}
        </div>
      </footer>
    `;
  }

  function buildReviewReqObject() {
    if (draftReviewMode === "json" && customReviewJson.trim()) {
      try { return JSON.parse(customReviewJson); } catch {}
    }
    return {
      protocol: draftReviewProtocol,
      scope: draftReviewScope,
      ...(draftReviewScope === "local" ? {
        target_kind: draftReviewTargetKind,
        target: draftReviewTargetName,
        reference_region: draftReviewRegion,
        rendered_region: draftReviewRegion,
      } : { target: "整图" }),
      requirements: draftPrompt,
      dimensions: Object.entries(draftReviewChecks).map(([id, checks]) => (
        checks.length ? { id, required_checks: checks } : { id, excluded_checks: ["本轮不纳入必查"] }
      )),
    };
  }

  function submitRun() {
    const target = state.newRunTab === "workflow" ? "workflow" : state.newRunAgent;
    const isWf = target === "workflow";
    const isRev = target === "review";
    const isGen = target === "generation";
    const isPlan = target === "planning";

    let ref = defaultRef();
    if (isPlan && selectedObsRun === "run-ndouxonn" && !state.newRunRefImage) {
      const orange = records.get("run-ndouxonn");
      if (orange?.documents?.reference?.body) {
        ref = { name: "orange-circle.png", width: orange.width || 128, height: orange.height || 96, dataUrl: orange.documents.reference.body };
      }
    }

    const rend = defaultRendered();
    const runId = `run-new-${String(state.serial++).padStart(3, "0")}`;
    const title = draftName.trim() || `${TARGETS[target].label} · ${ref.name.replace(/\.png.*$/i, "")}`;
    const now = new Date().toISOString();

    const stageOutputs = isWf ? ["sketches", "draft"]
      : isPlan ? ["mechanisms", "sketches"]
      : isGen ? ["code", "preview"]
      : isRev ? ["review", "preview"]
      : ["elements", "features", "relations"];

    const candidates = {};
    const extraDocs = {};
    const endEvent = {
      time: now,
      event: "state",
      phase: isWf ? "gate_a" : "completed",
      round: isGen || isRev ? 1 : 0,
      revision: 8,
      observation: target === "analysis" || isPlan || isWf ? "analysis/run-tdxkifde/report" : undefined,
      planning: isPlan || isGen || isWf ? "planning/run-2xzpe21v/report" : undefined,
      label: isWf ? "门禁 A · 等待人工确认" : `${TARGETS[target].label}完成`,
      remaining_model_calls: 92,
      remaining_output_tokens: (Number(draftMaxTokens) || 256000) - 18400,
    };

    if (isGen) {
      const useAlt = selectedAltIdx !== "";
      endEvent.candidate = "single-gen-c1";
      candidates["single-gen-c1"] = {
        prefix: "single-gen-",
        round: 1,
        native: useAlt ? "C001" : "C002",
        major: useAlt ? 0 : 2,
        minor: 1,
        regressions: 0,
        verdict: useAlt ? "no_major_issue_observed" : "needs_revision",
      };
      extraDocs["single-gen-code"] = {
        title: "生成候选 GLSL",
        kind: "GLSL",
        path: `${runId}/candidate.glsl`,
        body: useAlt ? archive.documents["candidate3-code"].body : PARAMETERIZED_SPHERE_GLSL,
      };
      extraDocs["single-gen-preview"] = {
        title: "生成候选渲染图",
        kind: "PNG",
        path: `${runId}/candidate.png`,
        body: useAlt ? archive.documents["candidate3-preview"].body : archive.documents["candidate1-preview"].body,
      };
    }

    if (isRev) {
      const isClean = !state.newRunRenderedImage && draftRenderedPreset === "cand3";
      const hasReg = !state.newRunRenderedImage && draftRenderedPreset === "cand2";
      const reqPayload = buildReviewReqObject();
      const baseReview = structuredClone(
        (isClean ? archive.documents["candidate3-review"] : archive.documents["candidate1-review"])?.body || {}
      );
      baseReview.protocol = reqPayload.protocol || draftReviewProtocol;
      baseReview.scope = reqPayload.scope || draftReviewScope;
      baseReview.request = reqPayload;

      endEvent.candidate = "single-rev-c1";
      endEvent.review = `${runId}/review-report.json`;
      candidates["single-rev-c1"] = {
        prefix: "single-rev-",
        round: 1,
        native: "REVIEW",
        major: isClean ? 0 : 3,
        minor: isClean ? 1 : 4,
        regressions: hasReg ? 1 : 0,
        verdict: isClean ? "no_major_issue_observed" : "needs_revision",
      };
      extraDocs["single-rev-preview"] = { title: "待评审渲染图", kind: "PNG", path: rend.name, body: rend.dataUrl };
      extraDocs["single-rev-review"] = { title: "独立视觉评审报告", kind: "JSON", path: `${runId}/review-report.json`, body: baseReview };
      extraDocs.renderedInput = { title: "待评审渲染图", kind: "PNG", path: rend.name, body: rend.dataUrl };
    }

    const sourceDocPack = isPlan && selectedObsRun === "run-ndouxonn"
      ? (records.get("run-ndouxonn")?.documents || archive.documents)
      : archive.documents;

    const rec = {
      run: runId,
      title,
      kind: isWf ? "live" : "draft",
      target,
      outcome: isWf ? "等待门禁 A" : "已完成（模拟）",
      phase: isWf ? "gate_a" : "completed",
      currentScope: isRev ? draftReviewScope : "scene",
      interactive: isWf,
      width: ref.width,
      height: ref.height,
      frame: Number(draftTime) || 0,
      round: isGen || isRev ? 1 : 0,
      maxRounds: Number(draftMaxRounds) || 4,
      remainingCalls: 92,
      remainingTokens: Number(draftMaxTokens) || 256000,
      defaultAt: 1,
      events: [
        { time: now, event: "stage_start", stage: target, phase: target, round: 0, revision: 1, label: "固定输入与参数", remaining_model_calls: 100, remaining_output_tokens: Number(draftMaxTokens) || 256000 },
        endEvent,
      ],
      stages: [
        { index: 0, title: "固定输入与契约", status: "已完成", tone: "done", blurb: `已固定参考图（${ref.width}×${ref.height}）${isRev ? `与待评审图（${rend.name}）` : ""}。`, inputs: ["reference", ...(isRev ? ["renderedInput"] : ["request"])], outputs: [] },
        { index: 1, title: isWf ? "门禁 A · 确认方案" : "发布阶段产物", status: isWf ? "等待人工" : "已完成", tone: isWf ? "wait" : "done", blurb: isWf ? "观察与规划已完成，请在右侧驾驶舱选择路线并冻结六维评审标准。" : `单模块 ${TARGETS[target].label} 已完成产物发布。`, inputs: ["reference"], outputs: stageOutputs },
      ],
      gates: { a: isWf ? [1] : [], b: [] },
      films: isGen || isRev ? [1] : [],
      documents: {
        ...sourceDocPack,
        reference: { title: "固定参考图", kind: "PNG", path: ref.name, body: ref.dataUrl },
        request: { title: "本次要求", kind: "JSON", path: "inputs/request.json", body: isRev ? buildReviewReqObject() : { request: draftPrompt, background: draftBg, visual_memory: draftVisualMemory } },
        "candidate1-code": { ...archive.documents["candidate1-code"], body: PARAMETERIZED_SPHERE_GLSL },
        ...extraDocs,
      },
      candidates,
      anchors: archive.anchors || [],
      criteriaDraft: structuredClone(archive.documents.draft.body),
      probeRegion: { left: 60, top: 40, right: Math.min(ref.width, 240), bottom: Math.min(ref.height, 200) },
    };

    if (isPlan) { state.drawerTab = "artifacts"; state.artifactSubTab = "ms"; }
    else if (isGen) { state.drawerTab = "code"; }
    else if (isRev) { state.drawerTab = "artifacts"; state.artifactSubTab = "review"; }
    else if (target === "analysis") { state.drawerTab = "artifacts"; state.artifactSubTab = "efr"; }

    records.set(runId, rec);
    dialog.close();
    selectRun(runId, true);
    toast(`已创建并打开：${title}`);
  }

  function pauseBackgroundReplay() {
    if (state.playing) {
      clearInterval(state.playing);
      state.playing = null;
      if (state.view === "studio") window.SDSTUDIO?.render();
    }
    try { document.getElementById("env-popover")?.hidePopover(); } catch {}
  }

  function open() {
    pauseBackgroundReplay();
    state.newRunHandoff = null;
    render();
    dialog.showModal();
  }

  function openWithHandoff(run, cursor, target) {
    pauseBackgroundReplay();
    state.newRunTab = "agent";
    state.newRunAgent = target;
    state.newRunHandoff = { sourceRunId: run.run, label: `${run.title}（${run.run}）` };
    if (run.documents?.reference?.body) {
      state.newRunRefImage = { name: `${run.title} · reference.png`, width: run.width || 505, height: run.height || 527, dataUrl: run.documents.reference.body };
    }
    const row = run.events[cursor] || {};
    const c = row.candidate && run.candidates?.[row.candidate];
    const prevDoc = c && run.documents?.[c.prefix + "preview"];
    if (prevDoc?.body) {
      state.newRunRenderedImage = { name: `${c.native}.png（来自 ${run.run}）`, width: run.width || 505, height: run.height || 527, dataUrl: prevDoc.body };
    }
    render();
    dialog.showModal();
  }

  function init(dialogEl) {
    dialog = dialogEl;
    shell = dialogEl.querySelector("#new-run-shell");

    document.addEventListener("paste", (e) => {
      if (!dialog.open) return;
      const item = [...(e.clipboardData?.items || [])].find((i) => i.type === "image/png");
      if (item) loadImageFile(item.getAsFile(), "ref");
    });

    shell.addEventListener("dragover", (e) => {
      const dz = e.target.closest("#nr-dropzone, [data-drop-role]");
      if (dz) { e.preventDefault(); dz.classList.add("dragover"); }
    });
    shell.addEventListener("dragleave", (e) => {
      const dz = e.target.closest("#nr-dropzone, [data-drop-role]");
      if (dz) dz.classList.remove("dragover");
    });
    shell.addEventListener("drop", (e) => {
      const dz = e.target.closest("#nr-dropzone, [data-drop-role]");
      if (!dz) return;
      e.preventDefault(); dz.classList.remove("dragover");
      const file = e.dataTransfer?.files?.[0];
      const role = dz.dataset.dropRole || "ref";
      if (file) loadImageFile(file, role);
    });

    shell.addEventListener("input", (e) => {
      const el = e.target;
      if (el.id === "nr-name") draftName = el.value;
      if (el.id === "nr-prompt") draftPrompt = el.value;
      if (el.id === "nr-bg") draftBg = el.value;
      if (el.id === "nr-rounds") draftMaxRounds = el.value;
      if (el.id === "nr-tokens") draftMaxTokens = el.value;
      if (el.id === "nr-time") draftTime = el.value;
      if (el.id === "nr-rev-tname") draftReviewTargetName = el.value;
      if (el.id === "nr-rev-json") {
        customReviewJson = el.value;
        try {
          const parsed = JSON.parse(el.value);
          if (parsed.protocol) draftReviewProtocol = parsed.protocol;
          if (parsed.scope) draftReviewScope = parsed.scope;
        } catch {}
      }
      if (el.dataset.nrReg) { draftReviewRegion[el.dataset.nrReg] = Number(el.value) || 0; customReviewJson = ""; }
      if (el.dataset.nrDim) {
        draftReviewChecks[el.dataset.nrDim] = el.value.split(/[;；]/).map((s) => s.trim()).filter(Boolean);
        customReviewJson = "";
      }
    });

    shell.addEventListener("change", (e) => {
      const el = e.target;
      if (el.id === "nr-file-input" && el.files?.[0]) loadImageFile(el.files[0], "ref");
      if (el.id === "nr-rendered-file" && el.files?.[0]) loadImageFile(el.files[0], "rendered");
      if (el.id === "nr-rendered-preset" && el.value !== "custom") {
        state.newRunRenderedImage = null;
        draftRenderedPreset = el.value;
        render();
      }
      if (el.id === "nr-vm") draftVisualMemory = el.checked;
      if (el.id === "nr-obs-source") { selectedObsRun = el.value; render(); }
      if (el.id === "nr-plan-source") { selectedPlanRun = el.value; render(); }
      if (el.id === "nr-alt") selectedAltIdx = el.value;
      if (el.id === "nr-rev-scope") { draftReviewScope = el.value; customReviewJson = ""; render(); }
      if (el.id === "nr-rev-tk") { draftReviewTargetKind = el.value; customReviewJson = ""; }
      if (el.id === "nr-rev-proto") { draftReviewProtocol = el.value; customReviewJson = ""; }
      if (el.id === "nr-import-dir" && el.files?.length) {
        const names = [...el.files].map((f) => f.webkitRelativePath || f.name);
        const hasManifest = names.some((n) => n.endsWith("manifest.json"));
        importStatus = hasManifest
          ? `已识别报告包目录（共 ${names.length} 个文件，含 manifest.json），可直接用于下游任务。`
          : `目录中未发现 manifest.json（检测到 ${names.length} 个文件）。`;
        render();
      }
    });

    shell.addEventListener("click", (e) => {
      const btn = e.target.closest("button");
      if (!btn) return;
      const d = btn.dataset;
      if ("closeNew" in d) { dialog.close(); return; }
      if (d.nrTab) { state.newRunTab = d.nrTab; render(); return; }
      if (d.nrAgent) { state.newRunAgent = d.nrAgent; render(); return; }
      if (d.revMode) {
        if (d.revMode === "json" && !customReviewJson) customReviewJson = JSON.stringify(buildReviewReqObject(), null, 2);
        draftReviewMode = d.revMode;
        render();
        return;
      }
      if ("clearHandoff" in d) { state.newRunHandoff = null; render(); return; }
      if ("useOrangeRef" in d) {
        const orange = records.get("run-ndouxonn");
        if (orange?.documents?.reference?.body) {
          state.newRunRefImage = { name: "orange-circle.png（内置历史示例）", width: orange.width || 512, height: orange.height || 512, dataUrl: orange.documents.reference.body };
          render();
        }
        return;
      }
      if ("jumpLab" in d) { dialog.close(); window.SD.setView("lab"); return; }
      if ("submitNewRun" in d) { submitRun(); return; }
    });
  }

  return { init, open, openWithHandoff };
})();
