"use strict";

// Studio 门禁表单、证据读取和提交合同。
(() => {
  function workflowFile(job, path) {
    if (!path) return null;
    const absolute = path.startsWith("/") ? path : `${job.details.directory}/${path}`;
    return job.files.find(file => `${job.directory}/${file.name}` === absolute);
  }
  function regionDraft(raw) {
    try {
      const rect = JSON.parse(raw || "{}").target_region;
      return rect ? JSON.stringify({target_region:rect},null,2) : "";
    } catch { return ""; }
  }
  function probeSettings(raw, label) {
    let settings;
    try { settings = JSON.parse(raw || "{}"); }
    catch { throw new Error(label + "的上下文须为有效 JSON。"); }
    if (!settings?.target_region) throw new Error(label + "需要目标区域，请在参考图上框选或填写 target_region。");
    return settings;
  }
  function candidateLabel(state, candidate) {
    if (!candidate) return "本轮暂无候选";
    if (candidate.id === state.current_candidate?.id) return "本轮候选";
    return candidate.id === state.best_candidate?.id ? "历史最佳" : `历史候选 ${candidate.id}`;
  }
  function reviewedCandidates(state) {
    const candidates = [state.best_candidate, ...(state.candidates || [])];
    return [...new Map(candidates.filter(item => item?.verdict).map(item => [item.id,item])).values()];
  }

  function renderBudget(host, state) {
    const format = value => value.toLocaleString("zh-CN");
    const summary = [];
    if (state.round != null && state.max_rounds != null) summary.push(`轮次 ${state.round} / ${state.max_rounds}`);
    if (state.remaining_model_calls != null) summary.push(`可分配模型判断 ${format(state.remaining_model_calls)} 次`);
    if (state.remaining_output_tokens != null) summary.push(`可分配输出 ${format(state.remaining_output_tokens)} token`);
    host.hidden = !summary.length;
    if (host.hidden) return;
    if (!host.firstElementChild) host.append(document.createElement("summary"), document.createElement("div"));
    host.firstElementChild.textContent = summary.join(" · ");
    const lines = [];
    if (state.max_scene_attempts != null) lines.push(`每轮整图最多渲染 ${format(state.max_scene_attempts)} 次`);
    if (state.reported_output_tokens != null) lines.push(`回执确认输出 ${format(state.reported_output_tokens)} token`);
    if (state.request_attempts != null) lines.push(`传输尝试 ${format(state.request_attempts)} 次（含重试）`);
    if (state.unconfirmed_requests > 0) {
      const booked = state.max_output_tokens - state.remaining_output_tokens - state.reported_output_tokens;
      const counted = [state.max_output_tokens, state.remaining_output_tokens, state.reported_output_tokens].every(Number.isSafeInteger);
      const amount = counted && booked >= 0 ? ` · 保留输出额度 ${format(booked)} token` : "";
      lines.push(`尚无有效回执 ${format(state.unconfirmed_requests)} 次${amount}`);
    }
    if (state.remaining_total_tokens != null) lines.push(`可分配输入与输出总计 ${format(state.remaining_total_tokens)} token`);
    host.lastElementChild.textContent = lines.join(" · ") || "此运行没有记录请求用量明细";
  }

  function mount(host, options) {
    host.innerHTML = `
      <section id="workflow-panel" class="panel results" hidden aria-labelledby="gate-title">
        <div class="panel-heading"><h2 id="gate-title"></h2><details id="gate-budget" class="badge"></details></div>
        <p id="gate-summary" class="task-prompt"></p>
        <p id="gate-regressions" class="error" hidden></p>
        <div id="gate-review" class="file-links"></div>
        <div id="gate-evidence"></div>
        <div id="gate-comparison"></div>
        <pre id="gate-diagnosis" hidden></pre>
        <form id="gate-form">
          <label for="gate-action">本轮决定</label><select id="gate-action"></select>
          <div id="gate-plan-fields">
            <label for="gate-sketch">整图方案</label><select id="gate-sketch"></select>
            <label for="gate-alternative">局部备选</label><select id="gate-alternative"></select>
            <div id="gate-rival-fields" hidden><label for="gate-rival">对照路线</label><select id="gate-rival"></select></div>
            <details><summary>核对和微调冻结前的评审标准</summary><div id="gate-checklist"></div><label for="gate-criteria">完整标准 JSON</label><textarea id="gate-criteria" aria-label="评审标准 JSON" rows="12" spellcheck="false"></textarea></details>
          </div>
          <div id="gate-selection-field" hidden><label for="gate-selection">采用哪项对照结果</label><select id="gate-selection"></select></div>
          <div id="gate-rollback-field" hidden><label for="gate-rollback">恢复到哪个已评审候选</label><select id="gate-rollback"></select></div>
          <div id="gate-revision-fields" hidden>
            <div id="gate-route-field"><label for="gate-route">改派路线</label><select id="gate-route"><option value="">请选择改派路线</option><option value="observation_error">复核上游观察</option><option value="planning_limit">更换方法或方案</option><option value="code_structure">修订 GLSL 结构</option><option id="gate-route-numeric" value="numeric_tuning" disabled>只调外置参数</option><option value="evidence_gap">补上下文或重新渲染</option></select></div>
            <div id="gate-parameters-field" hidden>
              <label for="gate-parameters">允许调整的参数名</label><input id="gate-parameters" aria-describedby="gate-parameter-hint" placeholder="例如 uRed, uRadius" spellcheck="false">
              <p id="gate-parameter-hint" class="hint"></p>
            </div>
            <div id="gate-time-field" hidden><label for="gate-time">重新渲染的时间（秒）</label><input id="gate-time" type="number" step="any"></div>
            <div id="gate-dispute-field" hidden>
              <label for="gate-observation-picker">从本轮观察中添加</label><select id="gate-observation-picker"></select>
              <label for="gate-disputed">待复核的观察 ID</label><input id="gate-disputed" aria-describedby="gate-dispute-hint" placeholder="例如 F2, R1" spellcheck="false">
              <p id="gate-dispute-hint" class="hint" role="status"></p>
            </div>
          </div>
          <div id="gate-probe-fields" hidden>
            <label for="gate-probe">高风险点</label><select id="gate-probe"></select>
            <label for="gate-probe-context">试验区域与上下文</label>
            <textarea id="gate-probe-context" rows="4" spellcheck="false" placeholder='{"target_region":{"left":0,"top":0,"right":128,"bottom":128}}'></textarea>
            <div id="gate-second-fields" hidden>
              <label for="gate-second">第二个高风险点（可选）</label><select id="gate-second"></select>
              <label for="gate-second-context">第二项试验区域与上下文</label><textarea id="gate-second-context" rows="3" spellcheck="false" placeholder='{"target_region":{"left":0,"top":0,"right":128,"bottom":128}}'></textarea>
            </div>
          </div>
          <div id="gate-reason-field"><label id="gate-reason-label" for="gate-reason">备注</label><input id="gate-reason" maxlength="3000"></div>
          <button id="gate-submit" class="primary" type="submit">提交决定</button>
          <p id="gate-error" class="error" role="alert" hidden></p>
        </form>
      </section>
    `;
    const panel = host.querySelector("#workflow-panel");
    const $ = id => host.querySelector("#" + id);
    let shownGate = "", gateSubmitting = false, recommendedEvidence = false, needsObservationIds = false, numericReroute = false;
    let evidenceRequest = 0, shownGateView = "", currentDiagnosis;
    function option(value, text) { const node = document.createElement("option"); node.value = value; node.textContent = text; return node; }
    function syncOptions(id, entries) {
      const element = $(id), previous = element.value;
      const signature = JSON.stringify(entries);
      if (element.dataset.signature === signature) return;
      element.dataset.signature = signature;
      element.replaceChildren(...entries.map(([value,text]) => option(value,text)));
      if (entries.some(([value]) => value === previous)) element.value = previous;
    }
    function link(file, title) {
      const anchor = document.createElement("a"); anchor.href = file.url; anchor.textContent = title; anchor.download = file.name.split("/").pop(); return anchor;
    }
    // 编辑六维检查时只更新用户操作的维度，保留覆盖范围、采样区和来源等其余字段。
    function buildChecklist() {
      const host = $("gate-checklist"), source = $("gate-criteria");
      host.replaceChildren();
      let draft;
      try { draft = JSON.parse(source.value); } catch { return; }
      const dimensions = draft?.dimensions;
      if (!Array.isArray(dimensions)) return;
      const names = {content:"内容", layout:"布局", shape:"形状", color:"颜色", surface:"表面", relations:"关系"};
      for (const dimension of dimensions) {
        if (!Array.isArray(dimension?.required_checks) || !dimension.required_checks.every(x => typeof x === "string")) continue;
        const section = element("fieldset","");
        const legend = element("legend",names[dimension.id] || dimension.id);
        section.append(legend);
        const checks = element("div","");
        const save = () => {
          dimension.required_checks = [...checks.querySelectorAll("input:checked")].map(input => input.value);
          source.value = JSON.stringify(draft,null,2);
        };
        const add = text => {
          const row = element("label","");
          const toggle = document.createElement("input");
          toggle.type = "checkbox"; toggle.checked = true; toggle.value = text;
          toggle.addEventListener("change",save);
          row.append(toggle,document.createTextNode(text)); checks.append(row);
        };
        dimension.required_checks.forEach(add);
        section.append(checks);
        if (Array.isArray(dimension.excluded_checks) && dimension.excluded_checks.length) section.append(element("p","已排除 · " + dimension.excluded_checks.join("、")));
        const extra = document.createElement("input"), submit = element("button","添加检查");
        extra.type = "text"; extra.placeholder = "新增必查项"; extra.setAttribute("aria-label",legend.textContent + "新增必查项");
        submit.type = "button"; submit.className = "btn xs secondary";
        const append = () => {
          const value = extra.value.trim();
          if (!value) return;
          if ((Array.isArray(dimension.excluded_checks) && dimension.excluded_checks.includes(value)) || [...checks.querySelectorAll("input")].some(input=>input.value === value)) {
            extra.setCustomValidity("该检查已列入必查或排除项"); extra.reportValidity(); return;
          }
          add(value); save(); extra.value = "";
        };
        extra.oninput = () => extra.setCustomValidity("");
        extra.onkeydown = event => {
          if (event.isComposing || event.keyCode === 229 || event.key !== "Enter") return;
          event.preventDefault(); append();
        };
        submit.onclick = append; section.append(extra,submit);
        host.append(section);
      }
    }
    $("gate-criteria").addEventListener("input",buildChecklist);

    let observationKey = "", knownObservations = null, observationRequest = null;
    const splitRefs = text => [...new Set(text.trim().split(/[\s,，、]+/).filter(Boolean))];
    $("gate-observation-picker").onchange = event => {
      const field = $("gate-disputed");
      field.value = [...new Set([...splitRefs(field.value), event.target.value])].filter(Boolean).join(", ");
      event.target.value = "";
    };

    // 只从当前门禁固定的观察包读取，历史候选中的同名 ID 可指向另一条观察。
    function loadObservations(job) {
      const path = job.details.observation_path;
      const key = JSON.stringify([job.id, job.details.revision, path]);
      if (observationKey === key) return observationRequest;
      observationKey = key;
      knownObservations = null;
      const picker = $("gate-observation-picker"), hint = $("gate-dispute-hint");
      picker.replaceChildren(option("", "正在读取观察条目…"));
      picker.disabled = true;
      hint.textContent = "";
      observationRequest = (async () => {
        try {
          const groups = await Promise.all(["elements","features","relations"].map(async name => {
            const file = path && workflowFile(job, path + "/" + name + ".json");
            if (!file) throw new Error();
            const response = await fetch(file.url, {cache:"no-store"});
            if (!response.ok) throw new Error();
            const items = await response.json();
            if (!Array.isArray(items)) throw new Error();
            return items;
          }));
          if (key !== observationKey) return;
          const rows = groups.flat();
          knownObservations = new Set(rows.map(item => item.id));
          picker.replaceChildren(option("", "选择要添加的观察条目"), ...rows.map(item =>
            option(item.id, [item.id, item.name || item.description].filter(Boolean).join(" · "))));
          picker.disabled = !rows.length;
          hint.textContent = rows.length ? "可逐项添加，也可输入多个 ID，用逗号分隔。" : "本轮观察包没有已登记的 E/F/R 条目。";
        } catch {
          if (key !== observationKey) return;
          picker.replaceChildren(option("", "无法读取本轮观察条目"));
          hint.textContent = "可从归档观察包查到编号后手动输入，提交时工作流会核对版本。";
        }
      })();
      return observationRequest;
    }
    function disputedIds(job) {
      const ids = splitRefs($("gate-disputed").value);
      const invalid = ids.filter(id => !/^[EFR][1-9]\d*$/.test(id) || (knownObservations && !knownObservations.has(id)));
      if (invalid.length) throw new Error("本轮观察中无效的 ID：" + invalid.join("、") + "。请从上方列表添加元素、特征或关系。");
      if (!ids.length && knownObservations?.size && (!job.details.current_candidate?.diagnosis_path || needsObservationIds)) {
        throw new Error("请选择至少一个需要复核的观察 ID。");
      }
      return ids;
    }

    function gateInputs() {
      const job = options.getJob();
      const action = $("gate-action").value;
      const chooser = $("gate-sketch");
      for (const choice of chooser.options) {
        const plan = job?.workflow.sketches?.find(item => item.id === choice.value);
        choice.disabled = Boolean(plan && action === "run_probe" && !plan.risk_probes?.length);
      }
      if (chooser.selectedOptions[0]?.disabled) chooser.value = "";
      const sketchId = job?.status === "gate_b" ? job.details.sketch_id : chooser.value;
      const sketch = job?.workflow.sketches?.find(item => item.id === sketchId);
      syncOptions("gate-alternative", [["","默认方案"], ...(sketch?.alternatives || []).map((item,index) => [String(index), `备选 ${index + 1} · ${item.reason}`])]);
      const compare = action === "compare_plans";
      const planChoices = (job?.workflow.sketches || []).flatMap(plan =>
        [[null,"默认"],...(plan.alternatives || []).map((alt,i) => [i,alt.reason])].map(([alternative_index,label]) =>
          [JSON.stringify({sketch_id:plan.id,alternative_index}),`${plan.id} · ${label}`]));
      const firstPlan = JSON.stringify({sketch_id:sketchId,alternative_index:$("gate-alternative").value === "" ? null : Number($("gate-alternative").value)});
      syncOptions("gate-rival", [["","请选择另一条路线"], ...planChoices.filter(([value]) => value !== firstPlan)]);
      $("gate-rival-fields").hidden = !compare;
      $("gate-selection-field").hidden = action !== "select_comparison";
      $("gate-rollback-field").hidden = action !== "rollback";
      const hasRenderRecord = Boolean(job?.details.current_candidate?.render_record_path);
      $("gate-route-numeric").disabled = !hasRenderRecord && !numericReroute;
      if ($("gate-route-numeric").disabled && $("gate-route").value === "numeric_tuning") $("gate-route").value = "";
      const route = action === "reroute" ? $("gate-route").value : "";
      $("gate-parameters-field").hidden = route !== "numeric_tuning";
      const names = job?.workflow?.parameter_names || [];
      $("gate-parameter-hint").textContent = [
        names.length ? `本轮已声明：${names.join("、")}` : "",
        numericReroute ? "留空时沿用诊断建议。" : "请填写本轮候选中要调整的参数名。",
      ].filter(Boolean).join(" · ");
      const localRevision = action === "reroute" && ["code_structure","evidence_gap"].includes(route);
      syncOptions("gate-probe", [
        ["",localRevision ? "继续当前修订路线" : compare ? "对照整图" : "请选择高风险点"],
        ...(sketch?.risk_probes || []).map((item,index) => [String(index), `${item.target_ids.join("、")} · ${item.reason}`]),
        ...(localRevision ? [["manual","指定新试验或更换上下文"]] : []),
      ]);
      $("gate-probe-fields").hidden = action !== "run_probe" && !localRevision && !compare;
      $("gate-second-fields").hidden = action !== "run_probe";
      const others = (sketch?.risk_probes || []).map((item,index) => [String(index), `${item.target_ids.join("、")} · ${item.reason}`]);
      syncOptions("gate-second", [["","只做第一项"],...others.filter(([i]) => i !== $("gate-probe").value)]);
      $("gate-second-context").disabled = !$("gate-second").value;
      $("gate-probe-context").placeholder = $("gate-probe").value === "manual"
        ? '{"probe_override":{"target_ids":["F1"],"reason":"验证边缘","context_mode":"isolated_solid"},"target_region":{"left":0,"top":0,"right":128,"bottom":128}}'
        : '{"target_region":{"left":0,"top":0,"right":128,"bottom":128}}';
      const showTime = route === "evidence_gap" || (action === "revise" && recommendedEvidence);
      const showDispute = route === "observation_error" || (action === "revise" && needsObservationIds);
      $("gate-time-field").hidden = !showTime;
      $("gate-route-field").hidden = action !== "reroute";
      $("gate-dispute-field").hidden = !showDispute;
      if (showDispute && job) loadObservations(job);
      $("gate-revision-fields").hidden = action !== "reroute" && !showTime && !showDispute;
      $("gate-plan-fields").hidden = job?.status !== "gate_a" || !["generate_scene","run_probe","compare_plans"].includes(action);
      const redraft = job?.status === "gate_a" && action === "retry_criteria" && Boolean(job.details.criteria_path);
      $("gate-reason-field").hidden = job?.status === "blocked" || ["retry_review","retry_diagnosis"].includes(action) || (action === "retry_criteria" && !redraft);
      syncReasonRequirement(job);
    }
    function syncReasonRequirement(job) {
      const action = $("gate-action").value;
      const redraft = job?.status === "gate_a" && action === "retry_criteria" && Boolean(job.details.criteria_path);
      const acceptance = job?.workflow?.acceptance;
      const override = action === "accept" && acceptance?.reason_required && acceptance.candidate_id === options.getViewedId();
      $("gate-reason").required = Boolean(redraft || override);
      $("gate-reason-label").textContent = redraft ? "重拟原因（必填）" : override ? "保留评审问题仍决定接受的原因（必填）" : "备注";
    }
    function element(tag,text) { const node = document.createElement(tag); node.textContent = text; return node; }
    function regionText(r) { return r ? `(${r.left}, ${r.top})–(${r.right}, ${r.bottom})` : ""; }
    async function candidateAssessment(job,candidate) {
      if (!candidate?.id) return null;
      try {
        const response = await fetch(`/api/jobs/${encodeURIComponent(job.id)}/candidates/${encodeURIComponent(candidate.id)}/assessment`);
        return response.ok ? await response.json() : null;
      } catch { return null; }
    }
    function renderAssessment(assessment,hadCandidate) {
      const box = document.createElement("div");
      box.id = "gate-assessment";
      const status = {
        all_checks_match: "冻结检查项全部匹配",
        differences_observed: "评审发现差异",
        unassessed: "有冻结检查项尚未评估",
        unknown: "评审依据未知",
      };
      box.append(element("h3",status[assessment?.status] || status.unknown));
      if (!assessment && hadCandidate) box.append(element("p","评审依据读取失败，刷新页面后可重试。"));
      for (const [severity,label] of [["major","重大问题"],["minor","轻微差异"]]) {
        const issues = (assessment?.differences || []).filter(row => row.severity === severity);
        if (issues.length) box.append(element("h4",label),...issues.map(row => element("p",
          [row.source_ref || row.dimension, row.check, row.region, `${row.reference_observation} → ${row.rendered_observation}`, row.impact].filter(Boolean).join(" · "))));
      }
      const unassessed = assessment?.unassessed || [];
      if (unassessed.length) box.append(element("h4","待补证项"),...unassessed.map(row => element("p",
        `${row.dimension} · ${row.subject} · ${row.reason}`)));
      const unknown = assessment?.unknown_checks || [];
      if (unknown.length) box.append(element("h4","缺少逐项记录"),...unknown.map(row => element("p",`${row.dimension} · ${row.check}`)));
      return box;
    }
    async function gateEvidence(job,candidate,key) {
      const box = $("gate-evidence");
      const request = ++evidenceRequest;
      box.replaceChildren();
      const folder = job.details.observation_path;
      const load = async (path) => {
        const file = workflowFile(job,path); if (!file) return null;
        const response = await fetch(file.url); if (!response.ok) throw new Error("读取材料失败");
        return response.json();
      };
      const nodes = [];
      try {
        if (job.status === "gate_a" && folder) {
          const [manifest,elements,features,relations] = await Promise.all(["manifest","elements","features","relations"].map(name => load(`${folder}/${name}.json`)));
          const facts = [...(elements || []),...(features || []),...(relations || [])];
          const summary = document.createElement("details");
          summary.append(element("summary",`观察摘要 · ${facts.length} 项`), ...facts.map(row => element("p",`${row.id} · ${row.description || [row.name,row.region].join(" · ")}`)));
          nodes.push(summary,...(manifest?.gaps || []).map(row => element("p",`观察缺口 · ${row.description}`)));
          const anchors = manifest?.reference_measurements || [];
          if (anchors.length) nodes.push(element("h3","参考图测量"), ...anchors.map(row => element("p",
            `${row.id} · ${row.question} · ${regionText(row.region)}${row.mean_rgb ? ` · RGB ${row.mean_rgb.map(n => n.toFixed(1)).join(", ")} · 亮度 ${row.mean_luma.toFixed(1)}` : " · 裁图"}`)));
        } else if (job.status === "gate_b") {
          const assessment = await candidateAssessment(job,candidate);
          nodes.push(renderAssessment(assessment,Boolean(candidate?.id)));
          const samples = assessment?.samples || [];
          if (samples.length) nodes.push(element("h3","参考 → 候选像素测量"),...samples.map(row => {
            const a = row.reference, b = row.rendered;
            const delta = b.mean_luma - a.mean_luma;
            return element("p",`${row.label} · ${regionText(a.region)} · 亮度 ${a.mean_luma.toFixed(1)} → ${b.mean_luma.toFixed(1)} (Δ ${delta.toFixed(1)}) · ΔRGB ${b.mean_rgb.map((v,i) => (v-a.mean_rgb[i]).toFixed(1)).join(", ")}`);
          }));
        }
      } catch { nodes.push(element("p","材料读取失败，请查看本轮制品。")); }
      if (shownGate === key && request === evidenceRequest) box.replaceChildren(...nodes);
    }
    async function showComparison(job,key) {
      const box = $("gate-comparison"); box.replaceChildren();
      const file = workflowFile(job,job.details.comparison_path); if (!file || job.status !== "gate_a") return;
      try {
        const record = await (await fetch(file.url)).json();
        if (shownGate !== key) return;
        box.append(element("h3","方案对照"));
        for (const row of record.items) {
          const title = `${row.plan.sketch_id} · ${row.plan.alternative == null ? "默认" : "备选 " + (row.plan.alternative + 1)}`;
          const result = document.createElement("figure");
          result.append(element("figcaption",`${title} · ${row.review_verdict || row.review_error || row.error || row.stop_reason}`));
          const preview = workflowFile(job,row.preview_path), review = workflowFile(job,row.review_report_dir && `${row.review_report_dir}/review.json`);
          if (preview) { const img = document.createElement("img"); img.alt = title; img.src = preview.url; result.append(img); }
          if (review) result.append(link(review,"查看独立评审"));
          box.append(result);
        }
      } catch { if (shownGate === key) box.textContent = "请打开对照记录查看两项结果。"; }
    }
    async function loadDiagnosis(file) {
      if (!file) return [];
      try {
        const response = await fetch(file.url);
        const card = response.ok ? await response.json() : null;
        return Array.isArray(card?.items) ? card.items.filter(item => typeof item?.route === "string") : [];
      } catch { return []; }
    }
    async function showDiagnosis(cardRequest, key) {
      const box = $("gate-diagnosis");
      box.hidden = true;
      const rows = await cardRequest;
      if (shownGateView !== key || !rows.length) return;
      box.textContent = rows.map(item => `${item.source_ref || ""} · ${item.route} · ${item.target || ""}\n${Array.isArray(item.evidence) ? item.evidence.join("\n") : ""}`).join("\n\n");
      box.hidden = false;
    }
    async function loadCurrentDiagnosis(key, request) {
      const rows = await request;
      if (shownGate !== key || !rows.length) return;
      recommendedEvidence = rows.every(item => item.route === "evidence_gap");
      needsObservationIds = rows.some(item => item.route === "observation_error" && item.source_ref === "user_requirement" && !item.disputed_ids?.length);
      numericReroute = rows.some(item => item.route === "numeric_tuning" && item.parameter_names?.length);
      gateInputs();
    }
    function renderGateView(job, viewed, key) {
      const viewKey = `${key}-${viewed?.id || ""}`;
      if (shownGateView === viewKey) return;
      shownGateView = viewKey;
      const state = job.details;
      const history = viewed && viewed.id !== state.current_candidate?.id;
      gateEvidence(job,viewed,key);
      $("gate-regressions").hidden = !viewed?.regressions?.length;
      $("gate-regressions").textContent = viewed?.regressions?.length ? `已匹配项出现回归：${viewed.regressions.join("、")}` : "";
      const reason = /^ValueError: (?:Analysis|Review) response reached output limit; no tools executed$/.test(state.reason)
        ? "评审模型的单次回复达到输出上限，本条回复没有执行工具。" : state.reason;
      $("gate-summary").textContent = [
        viewed ? `审批对象 · ${candidateLabel(state,viewed)} · ${viewed.id}` : "",
        history ? "要修订这个候选，请先回滚到此版本。" : reason, viewed?.verdict,
        viewed && (viewed.verdict && viewed.review_path ? `轻微问题 ${viewed.minor_issue_count ?? 0} 项` : "尚无正式评审，问题数量未知"),
        viewed?.major_issues?.length ? `重大问题 ${viewed.major_issues.length} 项` : "",
        viewed?.remaining_issues?.length ? `待补证 ${viewed.remaining_issues.length} 项` : "",
        !history && state.queued_probes?.length ? `晋升后依次验证：${state.queued_probes.map(p => p.target_ids.join("、")).join(" / ")}` : "",
        ...(history ? [] : state.escalations || []).map(item => typeof item === "string" ? item : JSON.stringify(item)),
      ].filter(Boolean).join(" · ");
      const observation = viewed?.observation_path || state.observation_path, planning = viewed?.planning_path || state.planning_path;
      const artifacts = [
        [observation && `${observation}/README.md`, "观察与测量"],
        [planning && `${planning}/README.md`, "规划方案"],
        [viewed?.review_path && `${viewed.review_path}/review.json`, "评审与像素测量"],
        [viewed?.diagnosis_path,"诊断建议"],
        [state.comparison_path,"对照记录"],
        ["workflow-trace.jsonl","全流程追踪"],
        [state.vista_history_record && `history/${state.vista_history_record}`,"候选历史"],
      ];
      $("gate-review").replaceChildren(...artifacts.flatMap(([path,title]) => {
        const file = workflowFile(job,path); return file ? [link(file,title)] : [];
      }));
      showDiagnosis(history ? loadDiagnosis(workflowFile(job,viewed.diagnosis_path)) : currentDiagnosis,viewKey);
    }
    function updateSubmit(job) {
      const readOnly = job?.workflow?.review_only_gate === null;
      $("gate-submit").disabled = readOnly || gateSubmitting || options.isBusy();
      $("gate-submit").textContent = readOnly ? "快照无法校验，仅供查看" : "提交决定";
    }
    function renderGate(job,viewedCandidate) {
      const phase = job.status;
      const criteriaRetry = job.workflow?.criteria_retry_available;
      const blockedDraft = phase === "blocked" && criteriaRetry;
      $("workflow-panel").hidden = job.mode !== "workflow" || (!["gate_a","gate_b"].includes(phase) && !blockedDraft);
      if ($("workflow-panel").hidden) { if (job.mode !== "workflow" || phase !== "running") shownGate = shownGateView = ""; return; }
      const state = job.details, current = state.current_candidate, acceptance = job.workflow?.acceptance;
      updateSubmit(job);
      const budgetOnly = phase === "gate_b" ? job.workflow.review_only_gate : job.workflow.comparison_only_gate;
      const key = `${job.id}-${phase}-${state.revision}-${current?.id || ""}-${Boolean(criteriaRetry)}-${budgetOnly}`;
      const viewed = viewedCandidate || current;
      const failure = job.workflow.decision_error;
      if (failure) { $("gate-error").textContent = failure; $("gate-error").hidden = false; }
      if (shownGate === key) { renderGateView(job,viewed,key); syncReasonRequirement(job); return; }
      shownGate = key;
      recommendedEvidence = needsObservationIds = numericReroute = false;
      currentDiagnosis = loadDiagnosis(workflowFile(job,current?.diagnosis_path));
      loadCurrentDiagnosis(key,currentDiagnosis);
      renderGateView(job,viewed,key); showComparison(job,key);
      $("gate-title").textContent = phase === "gate_a" ? (state.observation_retry_available ? "等待重试观察" : state.observation_path && !state.planning_path && !state.observation_revision_request ? "等待重新规划" : "确认方案与评审标准") : blockedDraft ? "标准草拟受阻" : "验收或修订";
      renderBudget($("gate-budget"), state);
      const rollback = reviewedCandidates(state).filter(candidate => candidate.id !== current?.id);
      const retryMissingDraft = criteriaRetry && !state.criteria_path;
      const actions = blockedDraft ? [["retry_criteria","重试标准草拟"]] : phase === "gate_a"
        ? [
          ...(state.observation_retry_available ? [["retry_observation","重试观察（沿用原图和剩余额度）"]] : []),
          ...(retryMissingDraft ? [["retry_criteria","重试标准草拟"]] : []),
          ...(state.comparison_candidate_ids?.length ? [["select_comparison","采用已评审的对照候选"]] : []),
          ...(state.planning_path ? [["generate_scene","确认标准并生成整图"],["run_probe","先验证高风险局部"],["compare_plans","并行对照两套路线"]] : []),
          ...(state.observation_revision_request ? [["revise_observation","复核争议观察"]] : []),
          ...(state.observation_path ? [["replan","重新规划"]] : []),
          ...(criteriaRetry && state.criteria_path ? [["retry_criteria","重新草拟评审标准"]] : []),
          ["archive","归档"],
        ]
        : [
          ...(acceptance ? [["accept",acceptance.effect === "promote_probe" ? "晋升局部片段" : "验收并交付"]] : []),
          ...(current && !current.review_path && !current.verdict ? [["retry_review","重新评审本轮候选（同一帧）"]] : []),
          ...(current?.review_path && !current.diagnosis_path && (current.major_issues?.length || current.remaining_issues?.length)
            ? [["retry_diagnosis","重试本轮归因（沿用已有评审）"]] : []),
          ...(current?.diagnosis_path ? [["revise","采纳建议修订"]] : []),
          ["reroute","人工改派路线"],
          ...(rollback.length ? [["rollback","回滚到已评审候选"]] : []),
          ["archive","归档"],
        ];
      const manualAction = phase === "gate_b" ? "accept" : "select_comparison";
      const available = budgetOnly ? actions.filter(([action]) => action === manualAction || action === "archive") : actions;
      const sketches = job.workflow.sketches || [];
      const routes = sketches.reduce((count, sketch) => count + 1 + (sketch.alternatives?.length || 0),0);
      const unavailable = {
        run_probe: sketches.some(sketch => sketch.risk_probes?.length) ? "" : "规划中没有高风险试验",
        compare_plans: routes >= 2 ? "" : "需要第二条路线",
      };
      $("gate-action").replaceChildren(...available.map(([id,title]) => {
        const reason = unavailable[id];
        const item = option(id,reason ? `${title}（${reason}）` : title);
        item.disabled = Boolean(reason);
        return item;
      }));
      syncOptions("gate-rollback", [["","请选择已评审候选"], ...rollback.map(row => [row.id,`${candidateLabel(state,row)} · ${row.verdict}`])]);
      $("gate-rollback").value = rollback.some(row => row.id === state.best_candidate?.id) ? state.best_candidate.id : "";
      syncOptions("gate-sketch", [["","请选择方案"], ...(job.workflow.sketches || []).map(item => [item.id,`${item.id} · ${item.name}`])]);
      syncOptions("gate-selection",[["","请选择要继续的对照候选"], ...(state.comparison_candidate_ids || []).map(id => {
        const row = (state.candidates || []).find(item => item.id === id);
        if (!row) return [id,id];
        return [id,`${row.sketch_id} · ${row.alternative_index == null ? "默认" : "备选 " + (row.alternative_index + 1)} · ${row.verdict}`];
      })]);
      $("gate-criteria").value = job.workflow.criteria ? JSON.stringify(job.workflow.criteria,null,2) : "";
      buildChecklist();
      for (const id of ["gate-reason","gate-time","gate-route","gate-disputed","gate-probe-context","gate-second-context","gate-parameters"]) $(id).value = "";
      $("gate-error").hidden = !failure;
      gateInputs();
    }
    function workflowDecision(job) {
      const action = $("gate-action").value, decision = {action,expected_revision:job.details.revision};
      const candidate = job.details.current_candidate;
      const acceptance = action === "accept" ? job.workflow?.acceptance : null;
      if (action === "accept" && !acceptance) throw new Error("本轮候选无法接受，请刷新后核对评审。");
      if (["accept","revise","reroute","retry_review","retry_diagnosis"].includes(action)) {
        const id = acceptance?.candidate_id ?? candidate?.id ?? "";
        if (id !== options.getViewedId()) throw new Error("请切回本轮候选，或先回滚到正在查看的历史候选。");
        if (id) decision.candidate_id = id;
      }
      const reason = $("gate-reason-field").hidden ? "" : $("gate-reason").value.trim();
      if (reason) decision.reason = reason;
      if (acceptance?.reason_required && !reason) throw new Error("请填写保留评审问题仍决定接受的原因。");
      if (action === "retry_criteria" && job.details.criteria_path && !reason) throw new Error("请填写重新草拟的原因");
      if (job.status === "gate_a" && ["generate_scene","run_probe","compare_plans"].includes(action)) {
        decision.sketch_id = $("gate-sketch").value;
        if (!decision.sketch_id) throw new Error("请选择一套整图方案");
        if ($("gate-alternative").value !== "") decision.alternative_index = Number($("gate-alternative").value);
        if ($("gate-criteria").value) decision.criteria = JSON.parse($("gate-criteria").value);
        if (action === "run_probe" && $("gate-probe").value === "") throw new Error("请选择要验证的高风险点");
        if (action === "compare_plans") {
          if (!$("gate-rival").value) throw new Error("请选择另一条对照路线");
          decision.comparison_plan = JSON.parse($("gate-rival").value);
        }
      } else if (action === "select_comparison") {
        if (!$("gate-selection").value) throw new Error("请选择要继续的已评审候选");
        decision.candidate_id = $("gate-selection").value;
      } else if (action === "rollback") {
        if (!$("gate-rollback").value) throw new Error("请选择要恢复的已评审候选");
        const id = $("gate-rollback").value;
        if (job.details.candidates?.some(candidate => candidate.id === id)) decision.candidate_id = id;
      } else if (["revise","reroute"].includes(action)) {
        if (action === "reroute") {
          decision.route = $("gate-route").value;
          if (!decision.route || !decision.reason) throw new Error("请选择改派路线并说明原因");
          if (decision.route === "numeric_tuning") {
            const names = [...new Set($("gate-parameters").value.split(/[\s,，、]+/).filter(Boolean))];
            if (!names.length && !numericReroute) throw new Error("请填写本轮候选中要调整的外置参数名");
            if (names.length) decision.parameter_names = names;
          }
        }
        if (!$("gate-time-field").hidden && $("gate-time").value !== "") decision.time = Number($("gate-time").value);
        if (!$("gate-dispute-field").hidden) {
          const ids = disputedIds(job);
          if (ids.length) decision.disputed_ids = ids;
        }
      }
      if (!$("gate-probe-fields").hidden && $("gate-probe").value !== "") {
        const {target_region, solid_rgba, proxy_context, patch_source, probe_override} = probeSettings($("gate-probe-context").value,"局部试验");
        const settings = {target_region,solid_rgba,proxy_context,patch_source};
        if (action === "run_probe" && $("gate-second").value) {
          decision.probes = [
            {...settings,probe_id:Number($("gate-probe").value)},
            {...probeSettings($("gate-second-context").value,"第二项试验"),probe_id:Number($("gate-second").value)},
          ];
        } else Object.assign(decision,settings);
        if ($("gate-probe").value === "manual") {
          if (!probe_override) throw new Error("请提供新试验的目标、原因及上下文模式");
          decision.probe_override = probe_override;
        } else if (!decision.probes) decision.probe_id = Number($("gate-probe").value);
      }
      if (action === "accept") {
        if (!options.isShowing("reference",workflowFile(job,job.details.reference_path))) throw new Error("请等待所选任务的归档参考图加载完成。");
        if (candidate?.id !== acceptance?.candidate_id || !options.isShowing("preview",workflowFile(job,candidate?.preview_path))) {
          throw new Error("请切回本轮候选并等待预览加载完成。");
        }
      }
      return decision;
    }
    for (const id of ["gate-action","gate-sketch"]) $(id).onchange = () => {
      // 目标矩形绑定本次参考图, 更换方案只重置依赖路线的参数.
      for (const field of ["gate-probe","gate-second","gate-rival","gate-second-context"]) $(field).value = "";
      $("gate-probe-context").value = regionDraft($("gate-probe-context").value);
      if ($("gate-action").value === "rollback" && [...$("gate-rollback").options].some(item => item.value === options.getViewedId())) $("gate-rollback").value = options.getViewedId();
      gateInputs();
    };
    for (const id of ["gate-alternative","gate-route","gate-probe","gate-second"]) $(id).onchange = gateInputs;
    $("gate-form").onsubmit = async (event) => {
      event.preventDefault();
      if ($("gate-submit").disabled || panel.hidden) return;
      const job = options.getJob(), box = $("gate-error");
      box.hidden = true; gateSubmitting = true; $("gate-submit").disabled = true;
      try {
        if (!$("gate-dispute-field").hidden) await loadObservations(job);
        const current = options.getJob();
        if (current?.id !== job.id || current.details.revision !== job.details.revision) throw new Error("门禁状态已变化，请重新核对。");
        await options.post(`/api/advance/${job.id}`, workflowDecision(job));
        await options.refresh();
      }
      catch (failure) { if (options.getJob()?.id === job?.id) { box.textContent = failure.message; box.hidden = false; } }
      finally { gateSubmitting = false; updateSubmit(options.getJob()); }
    };
    return {render: renderGate};
  }
  window.SDGates = {mount, workflowFile, candidateLabel, reviewedCandidates, renderBudget};
})();
