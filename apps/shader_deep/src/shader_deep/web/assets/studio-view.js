"use strict";

// 工作台只展示任务快照和文件索引中已发布的材料。
(() => {
  const modes = {workflow:"完整工作流", analyze:"观察", plan:"规划", generate:"直接生成", planned:"按方案生成", report:"按历史报告生成", review:"独立评审", import:"导入制品"};
  const statuses = {running:"运行中", settling:"旧服务任务仍在执行", gate_a:"门禁 A · 待确认方案", completed:"已完成", failed:"失败", error:"失败", partial:"部分完成", presented:"已提交候选", cancelled:"已停止", interrupted:"运行中断", blocked:"受阻", attempt_limit:"渲染预算耗尽", model_limit:"模型预算耗尽"};
  const tabs = {stage:"阶段输入与输出", files:"全部制品", code:"GLSL", log:"事件与日志"};
  let root, inspector, gate, autonomy, exploration, drawer, dialog;
  let query = "", filter = "all", tab = "stage", stageId = "", previewId = "", lastRun = "", lastCandidate = "";
  const busy = record => ["running","settling"].includes(record.status);
  const drawerSizes = ["normal","expanded","collapsed"];
  let drawerSize = "normal", explicitStage = false, layoutOverride = false;
  let chosen = null, reference = null, sidebarKey = "", detailKey = "", stopping = false;
  let dialogReader;
  let lastGraph, graphKey, requestedGraphNode;
  let generationBrowsing;
  const live = () => window.SDLive;
  const job = () => live().jobs.find(item => item.id === live().selectedId);
  const $ = id => root.querySelector("#" + id);
  const wf = (...args) => window.SDGates.workflowFile(...args);
  const statusLabel = record => record.status === "gate_b"
    ? "门禁 B · " + window.SDGates.gateBLabel(record.workflow?.gate_b_status)
    : statuses[record.status] || record.status;
  const modeLabel = record => modes[record.mode] || record.mode;
  const title = record => record.name || record.prompt || record.id;

  function node(tag, text, cls) {
    const result = document.createElement(tag);
    if (text !== undefined) result.textContent = text;
    if (cls) result.className = cls;
    return result;
  }
  function button(text, cls, fn) {
    const result = node("button", text, cls);
    result.type = "button";
    result.onclick = fn;
    return result;
  }
  function download(file) {
    const link = node("a", "下载", "btn xs secondary");
    link.href = file.url;
    link.download = file.name.split("/").pop();
    return link;
  }
  function fileRow(file) {
    const row = node("div", undefined, "live-file");
    const open = button("", "file-row", () => viewFile(file));
    open.append(node("span", file.name.split(".").pop().toUpperCase(), "file-badge"), node("span", file.name, "mono"));
    row.append(open, download(file));
    return row;
  }

  // 限制内联文本预览大小；完整文件始终可下载。
  async function viewFile(file) {
    dialogReader?.abort();
    dialogReader = new AbortController();
    const {signal} = dialogReader;
    const content = $("studio-file-content");
    $("studio-file-title").textContent = file.name;
    $("studio-file-download").replaceChildren(download(file));
    content.replaceChildren();
    if (!dialog.open) dialog.showModal();
    if (file.name.toLowerCase().endsWith(".png")) {
      const image = node("img"); image.src = file.url; image.alt = file.name;
      content.append(image); return;
    }
    const text = node("pre", "正在读取…", "live-code"); content.append(text);
    try {
      const response = await fetch(file.url, {signal});
      if (!response.ok || !response.body) throw new Error("制品读取失败");
      const reader = response.body.getReader(), decoder = new TextDecoder();
      const limit = 128 * 1024;
      let size = 0, value = "";
      for (;;) {
        const chunk = await reader.read();
        if (chunk.done) { value += decoder.decode(); break; }
        const part = chunk.value.subarray(0, limit - size);
        value += decoder.decode(part, {stream:true});
        size += part.length;
        if (part.length < chunk.value.length || size >= limit) {
          await reader.cancel();
          value += decoder.decode() + "\n… 已显示前 128 KiB，下载可查看完整文件。"; break;
        }
      }
      if (!signal.aborted) text.textContent = value;
    } catch (error) { if (!signal.aborted) text.textContent = error.message; }
  }

  function matching(record, relative) {
    if (!relative) return [];
    const absolute = relative.startsWith("/") ? relative : record.details.directory + "/" + relative;
    return record.files.filter(file => {
      const path = record.directory + "/" + file.name;
      return path === absolute || path.startsWith(absolute + "/");
    });
  }
  function previews(record) {
    const state = record.details;
    if (record.mode === "workflow") {
      const candidates = new Map();
      for (const candidate of [state.current_candidate, ...(state.candidates || []), state.best_candidate]) {
        if (!candidate || candidates.has(candidate.id)) continue;
        candidates.set(candidate.id, {
          id:candidate.id, candidate, label:window.SDGates.candidateLabel(state, candidate),
          file:wf(record,candidate.preview_path), code:wf(record,candidate.code_path),
          render:wf(record,candidate.render_record_path),
        });
      }
      return [...candidates.values()];
    }
    const index = new Map();
    for (const file of record.files) {
      index.set(file.name,file);
      index.set(record.directory + "/" + file.name,file);
    }
    const byPreview = new Map();
    for (const candidate of Object.values(state.blackboard?.candidates || {})) {
      const file = index.get(candidate.preview_path);
      if (file) byPreview.set(file.name,candidate);
    }
    return record.files.filter(file => byPreview.has(file.name) || /\/candidate-[^/]+\.png$/.test(file.name) ||
      (record.mode === "review" && /(^|\/)(rendered|candidate)\.png$/.test(file.name))).map(file => {
      const candidate = byPreview.get(file.name);
      const code = index.get(candidate?.code_path || file.name.replace(/\.png$/, ".glsl"));
      const render = index.get(candidate?.render_record_path || file.name.replace(/\.png$/, ".parameters.json"));
      return {id:candidate?.id || file.name,file,code,render,label:candidate?.id || file.name.split("/").pop(),
        selected:Boolean(candidate && candidate.id === state.selected_candidate_id)};
    });
  }

  const stageNames = {analysis:"observe",observe_reference:"observe",planning:"plan",plan_scene:"plan",criteria:"plan",
    generation:"generate",generate_shader:"generate",comparison:"generate",review_candidate:"review",review:"review","review expansion":"review",diagnosis:"review"};
  let evidenceKey = "", failedStage = null;

  function readableFailure(stage, reason) {
    if (/^ValueError: (?:Analysis|Planning|Review) response reached output limit; no tools executed$/.test(reason)) {
      const label = {observe:"观察",plan:"规划",review:"评审"}[stage] || "本阶段";
      return label + "模型的单次回复达到输出上限。本条回复没有执行工具。";
    }
    return reason;
  }

  async function readStageEvidence(record, key) {
    const state = record.details, trace = wf(record, "workflow-trace.jsonl");
    const archived = /^(?:Analysis|Planning) ended (?:failed|error|blocked); see ((analysis|planning)\/run-[\w-]+)$/.exec(state.reason || "");
    let stage, result, source;
    if (archived) {
      stage = stageNames[archived[2]];
      result = wf(record, archived[1] + "/result.json");
    } else if (trace) {
      const response = await fetch(trace.url, {cache:"no-store"});
      if (!response.ok || Number(response.headers.get("content-length")) > 2 * 1024 * 1024) return;
      const events = (await response.text()).trim().split("\n").filter(Boolean).map(line => JSON.parse(line));
      const last = events.at(-1);
      const event = events.findLast(e => ["stage_start","stage_end","stage_error","gate_submitted"].includes(e.event));
      if (!event || !stageNames[event.stage] || event.revision > state.revision || last.revision !== state.revision) return;
      stage = stageNames[event.stage];
      if (event.event === "stage_error" && record.status === "blocked" && last.phase === "blocked" && event.error === state.reason) {
        source = trace;
      } else if (event.event === "stage_end" && event.artifact) {
        result = wf(record, event.artifact + (stage === "generate" ? "/run.json" : "/result.json"));
      } else return;
    }
    let reason = state.reason;
    if (result) {
      const detail = await boundedJSON(result);
      const status = detail.stop_reason || detail.status;
      if (!archived && !["failed","error","model_limit","attempt_limit","blocked"].includes(status)) return;
      source = result;
      reason = detail.error || ({model_limit:"本阶段已用完模型调用次数。",attempt_limit:"本阶段已用完渲染次数。"}[status]) || reason;
    }
    if (!stage || (!source && !archived) || key !== evidenceKey) return;
    if (state.budget_stop && state.remaining_output_tokens === 0) reason = "本次运行的输出 token 预算已耗尽。";
    failedStage = {stage, reason:readableFailure(stage, reason), file:source};
    detailKey = "";
    render();
  }

  function syncFailure(record) {
    const key = JSON.stringify([record.id, record.status, record.details.revision, record.details.reason]);
    if (key === evidenceKey) return;
    evidenceKey = key;
    failedStage = null;
    if (record.mode === "workflow" && ["gate_b","blocked"].includes(record.status) && record.details.reason) {
      readStageEvidence(record, key).catch(() => { /* 无法核实失败阶段时保留工作流的原始说明。 */ });
    }
  }

  function workflowStages(record) {
    const state = record.details, current = state.pending_review_candidate_id ?
      state.candidates?.find(row=>row.id === state.pending_review_candidate_id) : state.current_candidate;
    const referenceFiles = [reference].filter(Boolean);
    const observations = matching(record,state.observation_path);
    const plans = matching(record,state.planning_path);
    const criteria = matching(record,state.frozen_criteria_path);
    const output = [wf(record,current?.code_path),wf(record,current?.preview_path)].filter(Boolean);
    const review = matching(record,current?.review_path);
    const delivery = matching(record,state.delivery_path);
    const rows = [
      {id:"observe", name:"观察", inputs:referenceFiles, outputs:observations, done:observations.length},
      {id:"plan", name:"规划", inputs:observations, outputs:[...plans,...matching(record,state.criteria_path)], done:plans.length},
      {id:"gate_a", name:"门禁 A", inputs:[...plans,...matching(record,state.criteria_path)], outputs:criteria, done:criteria.length, active:record.status === "gate_a"},
      {id:"generate", name:"生成", inputs:[...referenceFiles,...plans,...criteria], outputs:output, done:output.length},
      {id:"review", name:"评审", inputs:[...referenceFiles,...output.filter(x => x.name.endsWith(".png")),...criteria], outputs:review, done:review.length},
      {id:"gate_b", name:"门禁 B", inputs:[...output,...review], outputs:delivery, done:delivery.length, active:record.status === "gate_b"},
      {id:"deliver", name:"交付", inputs:output, outputs:delivery, done:delivery.length},
    ];
    const active = busy(record) && stageNames[state.inflight || state.pending_stage];
    if (active) rows.find(row => row.id === active).active = true;
    if (failedStage) rows.find(row => row.id === failedStage.stage).failure = failedStage;
    return rows;
  }
  function stageRows(record) {
    if (record.mode === "workflow") return workflowStages(record);
    const inputs = record.files.filter(f => ["reference.png","rendered.png","review-task.json"].includes(f.name));
    const outputs = record.files.filter(f => !inputs.includes(f));
    const upstream = live().jobs.find(item => item.id === record.source);
    if (upstream && record.source_package) {
      inputs.push(...upstream.files.filter(file => file.name.startsWith(record.source_package + "/")));
    }
    return [{id:record.mode, name:modeLabel(record), inputs, outputs, active:busy(record), done:["completed","presented"].includes(record.status)}];
  }

  function renderSidebar() {
    const jobs = live().jobs;
    const selection = live().selectedId;
    const key = JSON.stringify([jobs.map(x=>[x.id,x.name,x.prompt,x.mode,x.status,statusLabel(x)]),selection,filter,query]);
    if (key === sidebarKey) return;
    sidebarKey = key;
    $("studio-count").textContent = String(jobs.length);
    const matches = jobs.filter(x => (filter === "all" || (filter === "waiting" ? ["gate_a","gate_b"].includes(x.status) : busy(x))) &&
      [x.id,x.name,x.prompt,modeLabel(x),statusLabel(x)].join(" ").toLocaleLowerCase().includes(query));
    const rows = matches.map(item => {
      const choice = button("", "run-item", () => live().select(item.id));
      choice.dataset.jobId = item.id;
      choice.setAttribute("aria-current", String(selection === item.id));
      choice.append(node("span",title(item),"run-item-title"),node("span",modeLabel(item) + " · " + statusLabel(item),"run-item-meta"),node("span",item.id,"run-item-tag"));
      return choice;
    });
    $("studio-runs").replaceChildren(...(rows.length ? rows : [node("p",jobs.length ? "没有匹配的运行" : "暂无运行","tiny")]));
  }

  function showStage(id, graphNode = null) {
    stageId = id; requestedGraphNode = graphNode; explicitStage = true; tab = "stage"; detailKey = "";
    if (drawerSize === "collapsed") sizeDrawer("normal");
    render();
    drawer.scrollTop = 0;
  }
  function renderStages(rows) {
    const pipeline = $("studio-stages");
    pipeline.replaceChildren(...rows.map(row => {
      const state = row.failure ? "受阻" : row.active ? "当前" : row.done ? "已记录" : "暂无产物";
      const item = button("", "step-node " + (row.failure ? "error" : row.active ? "wait" : row.done ? "done" : ""), () => showStage(row.id));
      item.append(node("span",undefined,"s-dot"),document.createTextNode(row.name + (row.failure ? " · 受阻" : "")));
      item.title = row.name + " · " + state;
      item.setAttribute("aria-label",item.title);
      if (row.id === stageId) item.setAttribute("aria-current","step");
      return item;
    }));
  }
  function drawerTabs() {
    $("studio-drawer-tabs").replaceChildren(...Object.entries(tabs).map(([key,title]) => {
      const choice = button(title, "btn xs secondary", () => { tab = key; if (drawerSize === "collapsed") sizeDrawer("normal"); detailKey = ""; render(); });
      choice.setAttribute("aria-pressed", String(key === tab));
      return choice;
    }));
  }
  function filesBlock(title, files, empty) {
    const block = node("section",undefined,"live-file-group");
    block.append(node("h3",title),...(files.length ? files.map(fileRow) : [node("p",empty,"tiny")]));
    return block;
  }

  async function boundedJSON(file) {
    const response = await fetch(file.url, {cache:"no-store"});
    if (!response.ok) throw new Error("读取制品失败");
    if (Number(response.headers.get("content-length")) > 2 * 1024 * 1024) throw new Error("此制品较大，请下载查看");
    return response.json();
  }

  function reportForGraph(record, stage) {
    if (record.mode === "workflow") {
      if (stage !== "observe" && stage !== "plan") return null;
      const path = stage === "plan" ? record.details.planning_path : record.details.observation_path;
      const file = path && wf(record,path + "/manifest.json");
      return file && {path:file.name.slice(0,-"/manifest.json".length), planning:stage === "plan"};
    }
    if (!["analyze","plan","import"].includes(stage)) return null;
    const pkg = record.packages?.find(p => ["scene_observations_v1","scene_planning_v1"].includes(p.protocol));
    return pkg && {path:pkg.path, planning:pkg.protocol === "scene_planning_v1"};
  }

  function stageGraph(record, stage) {
    const pkg = reportForGraph(record,stage);
    if (!pkg) return null;
    const byPath = new Map(record.files.map(file => [file.name,file]));
    const files = {};
    for (const name of ["elements","features","relations"]) {
      files[name] = byPath.get(pkg.path + (pkg.planning ? "/observation/" : "/") + name + ".json");
    }
    if (pkg.planning) {
      for (const name of ["sketches","mechanisms"]) files[name] = byPath.get(pkg.path + "/" + name + ".json");
    }
    const plan = stage === "observe" && reportForGraph(record,"plan");
    const binding = plan && byPath.get(plan.path.replace(/\/report$/, "/inputs/binding.json"));
    const key = JSON.stringify([record.id,pkg.path,files,binding?.url]);
    if (key !== graphKey) {
      const graph = document.createElement("sd-stage-graph");
      graph.files = files;
      graph.readJSON = boundedJSON;
      graph.selected = requestedGraphNode;
      requestedGraphNode = null;
      if (binding) {
        boundedJSON(binding).then(value => {
          if (value.source_observation_dir !== record.directory + "/" + pkg.path) return;
          graph.goToPlan = id => showStage("plan",id);
          if (graph.isConnected && graph.buttons?.has(graph.selected)) graph.select(graph.selected);
        }).catch(() => {}); // 旧包未保存来源时仍可独立阅读两张图。
      }
      graphKey = key; lastGraph = graph;
    }
    return lastGraph;
  }

  function structuredPanel(files) {
    const names = {elements:"元素",features:"局部特征",relations:"关系",mechanisms:"机制",sketches:"规划方案"};
    const selected = files.filter(file => Object.hasOwn(names,file.name.split("/").pop().replace(/\.json$/,"")));
    if (!selected.length) return null;
    const block = node("div",undefined,"live-structures");
    for (const file of selected) {
      const key = file.name.split("/").pop().slice(0,-5);
      const detail = node("details",undefined,"efr-card");
      const rows = node("div");
      detail.append(node("summary",names[key]),rows);
      detail.ontoggle = async () => {
        if (!detail.open || rows.dataset.loaded) return;
        rows.dataset.loaded = "true";
        try {
          const list = await boundedJSON(file);
          if (!Array.isArray(list)) throw new Error("制品格式与阶段不符");
          const children = list.map(item => {
            const card = node("article",undefined,"live-fact");
            card.append(node("b",[item.id,item.name].filter(Boolean).join(" · ")),
              node("p",item.description || item.method || item.composition || item.region || ""));
            const refs = item.participants || item.feature_ids;
            if (refs?.length) card.append(node("small",refs.join(" · "),"mono"));
            return card;
          });
          rows.replaceChildren(...(children.length ? children : [node("p","该制品没有登记条目","tiny")]));
        } catch (error) { rows.textContent = error.message; }
      };
      block.append(detail);
    }
    return block;
  }

  async function compareCode(first, second, result) {
    result.textContent = "正在读取两份源码…";
    const read = async file => {
      const response = await fetch(file.url, {cache:"no-store"});
      if (!response.ok) throw new Error("读取源码失败");
      if (Number(response.headers.get("content-length")) > 512 * 1024) throw new Error("源码较大，请下载比较");
      return (await response.text()).split(/\r?\n/);
    };
    try {
      const [before,after] = await Promise.all([read(first),read(second)]);
      let start = 0, tail = 0;
      while (start < before.length && start < after.length && before[start] === after[start]) start++;
      if (start === before.length && start === after.length) { result.textContent = "两个版本的 GLSL 相同"; return; }
      while (tail < before.length - start && tail < after.length - start &&
             before[before.length-tail-1] === after[after.length-tail-1]) tail++;
      const deleted = before.slice(start,before.length-tail).map(line=>"- " + line);
      const added = after.slice(start,after.length-tail).map(line=>"+ " + line);
      result.textContent = ["从第 " + (start + 1) + " 行开始的改动区间",...deleted,...added].join("\n");
    } catch (error) { result.textContent = error.message; }
  }
  function codeComparator(record, current) {
    if (!current) return null;
    const options = previews(record).filter(item=>item.code && item.code.url !== current.url);
    if (!options.length) return null;
    const box = node("div",undefined,"live-code-compare");
    const select = node("select"); select.setAttribute("aria-label","选择对照候选 GLSL");
    for (const item of options) select.append(new Option(item.label + " · " + item.id,item.id));
    const result = node("pre",undefined,"live-code"); result.hidden = true;
    const run = button("与当前源码比较","btn xs secondary",async () => {
      const item = options.find(item=>item.id === select.value);
      if (!item) return;
      run.disabled = true; select.disabled = true; result.hidden = false;
      try { await compareCode(item.code,current,result); }
      finally { run.disabled = false; select.disabled = false; }
    });
    box.append(select,run,result); return box;
  }

  function handoffs(record) {
    const actions = (record.packages || []).flatMap(pkg => {
      const mode = pkg.protocol === "scene_observations_v1" ? "plan" : pkg.protocol === "scene_planning_v1" ? "planned" : null;
      if (!mode) return [];
      const title = mode === "plan" ? "用这份观察继续规划" : "用这份方案继续生成";
      return [button(title, "btn xs primary", () => window.SDNEWRUN.open({mode,source:record.id,source_package:pkg.path}))];
    });
    if (window.SDNEWRUN.canUseLegacyReport(record)) {
      actions.push(button("用这份历史报告生成", "btn xs primary", () => window.SDNEWRUN.open({mode:"report",source:record.id})));
    }
    const candidate = chosen?.candidate;
    if (record.status === "blocked" && candidate?.scope === "scene" && !candidate.review_path && chosen.file && reference) {
      const fixed = wf(record,candidate.scene_criteria_path);
      if (fixed) {
        const referenceUrl = reference.url, candidateUrl = chosen.file.url;
        actions.unshift(button("用当前候选新建独立评审","btn xs primary",async () => {
          try {
            const frozen = await live().get(fixed.url);
            if (job()?.id !== record.id || chosen?.id !== candidate.id) return;
            if (!frozen.request || frozen.criteria_sha256 !== candidate.criteria_sha256) throw new Error("已保存的标准与候选不匹配");
            window.SDNEWRUN.openReview({referenceUrl,candidateUrl,reviewTask:frozen.request,title:"独立评审 · "+title(record)});
          } catch (error) { live().toast(error.message); }
        }));
      }
    }
    return actions;
  }
  function renderDrawer(record, stages, items) {
    drawerTabs();
    drawer.replaceChildren();
    if (tab === "stage") {
      const selected = stages.find(x=>x.id === stageId) || stages[0];
      const io = node("div",undefined,"io-grid");
      io.append(filesBlock("输入",selected.inputs,"暂无已发布的输入文件"),filesBlock("输出",selected.outputs,"暂无已发布的输出文件"));
      drawer.append(node("h3",selected.name));
      if (selected.failure) {
        drawer.append(node("p", selected.failure.reason));
        if (selected.failure.file) drawer.append(button("查看失败记录", "btn xs secondary", () => viewFile(selected.failure.file)));
      }
      if (selected.id === "generate" && record.mode === "workflow") {
        const history = generationHistory(record,items);
        if (history) drawer.append(history);
      }
      const structured = stageGraph(record,selected.id) || structuredPanel(selected.outputs);
      if (structured) drawer.append(structured);
      drawer.append(io);
    } else if (tab === "files") {
      drawer.append(filesBlock("任务制品",record.files,"尚无归档文件"));
    } else if (tab === "code") {
      const code = chosen?.code;
      const deliveries = matching(record,record.details.delivery_path);
      const files = code ? [code,...deliveries.filter(f=>f.name.endsWith(".glsl"))] : record.files.filter(f=>f.name.endsWith(".glsl"));
      drawer.append(filesBlock("着色器源码",files,"尚无 GLSL 制品"));
      if (code) drawer.append(button("在 GLSL 沙盒打开", "btn xs secondary", () => openLab(record)));
      const compare = codeComparator(record,code);
      if (compare) drawer.append(compare);
    } else {
      const trace = wf(record,"workflow-trace.jsonl");
      if (trace) drawer.append(fileRow(trace));
      drawer.append(node("pre",record.log || "尚无运行日志","live-code"));
    }
  }

  function compareAttempt(ref, frame, label, region) {
    dialogReader?.abort();
    $("studio-file-title").textContent = "生成历史 · "+label;
    $("studio-file-download").replaceChildren(download(frame));
    const reader = node("shader-inspector-v2");
    $("studio-file-content").replaceChildren(reader);
    if (!dialog.open) dialog.showModal();
    reader.load([{src:ref.url,label:"本次固定参考图"},{src:frame.url,label}],frame.url,
      region?[{kind:"本次目标",label,rect:region}]:[]);
  }
  function generationHistory(record,items) {
    const episodes = matching(record,"generation").filter(f=>/\/run-[^/]+\/run\.json$/.test(f.name) && !/\/reviews?\//.test(f.name));
    if (!episodes.length) return null;
    const published = items.map(({candidate:c,file})=>({...c,previewUrl:file?.url,
      ledger:wf(record,c.run_path+"/run.json")?.url,reviewFile:c.review_path && wf(record,c.review_path+"/review.json")}));
    generationBrowsing ||= {frames:new Map()};
    const browsing = generationBrowsing;
    const candidate = chosen?.candidate || record.details.current_candidate;
    const preferred = browsing.run || (candidate && wf(record,candidate.run_path+"/run.json")?.url);
    function preview(frame) {
      if (browsing !== generationBrowsing) return;
      browsing.frame = frame;
      const previous = chosen;
      renderPreview(record,items);
      if (record.status === "blocked" && previous !== chosen) {
        $("studio-handoffs").replaceChildren(...handoffs(record));
        showStateNote(record);
      }
      gate.render(record,record.status === "gate_b" ? chosen?.candidate : null);
    }
    return window.SDGenerationHistory({episodes,initial:episodes.find(f=>f.url===preferred)||episodes[0],
      files:record.files,published,browsing,preferredId:candidate?.native_id || candidate?.id,
      preview,read:boundedJSON,viewFile,compare:compareAttempt,node,button});
  }

  async function openLab(record) {
    if (!chosen?.code) return;
    const selected = chosen, referenceUrl = reference?.url, state = record.details;
    try {
      let width = state.width, height = state.height;
      if (selected.file) {
        const frame = inspector.images.find(image => image.src === selected.file.url);
        if (frame) { width = frame.w; height = frame.h; }
        else {
          const image = new Image();
          image.src = selected.file.url; await image.decode();
          if (chosen !== selected || job()?.id !== record.id) return;
          width = image.naturalWidth; height = image.naturalHeight;
        }
      }
      await window.SDLAB.openCandidate({jobId:record.id,candidateId:selected.id,codeUrl:selected.code.url,referenceUrl,
        recordUrl:selected.render?.url,width,height,time:selected.candidate?.time ?? state.time,
        expectedRevision:state.revision});
    } catch (error) { live().toast(error.message); }
  }
  function showCandidates(record, items) {
    const notice = node("strong",undefined,"tiny"); notice.id = "studio-history-notice";
    const lab = button("GLSL 沙盒", "btn xs secondary", () => openLab(record)); lab.id = "studio-film-lab";
    const choices = items.map(item => {
      const choice = button("", "film-btn", () => {
        previewId = item.id;
        const frame = drawer.querySelector(`.gen-frame[data-candidate-id="${CSS.escape(item.id)}"]`);
        if (frame) { frame.click(); return; }
        generationBrowsing = null; detailKey = ""; render();
      });
      choice.dataset.previewId = item.id;
      choice.title = item.id;
      if (item.file) { const img = node("img"); img.alt = ""; img.src = item.file.url; img.loading = "lazy"; choice.append(img); }
      const meta = node("span",undefined,"film-meta");
      meta.append(node("b",item.label),node("small",item.candidate?.verdict || (item.selected ? "已选定" : item.id)));
      choice.append(meta);
      return choice;
    });
    if (record.status === "gate_b" && !record.details.current_candidate && items.length) {
      const empty = button("本轮暂无候选", "film-btn", () => {
        previewId = ""; generationBrowsing = null; detailKey = ""; render();
      });
      empty.dataset.previewId = "";
      choices.unshift(empty);
    }
    $("studio-films").replaceChildren(notice,...choices,lab);
  }

  function renderPreview(record, items) {
    const state = record.details, frame = generationBrowsing?.frame;
    const official = frame && items.find(item=>item.id === frame.candidateId && item.file && item.file.url === frame.file?.url);
    chosen = frame ? official : items.find(item=>item.id === previewId) ||
      (record.mode === "workflow" ? items.find(item=>item.id === (state.pending_review_candidate_id || state.current_candidate?.id)) : items.find(item=>item.selected) || items.at(-1));
    const previewReference = frame && !official ? frame.reference : reference;
    const file = frame?.file || chosen?.file;
    const urls = [previewReference && {src:previewReference.url,label:frame && !official?"本次固定参考图":"参考图"},
      file && {src:file.url,label:frame?.label || chosen.label}].filter(Boolean);
    const overlays = frame && !official ? [] : [
      ...(record.workflow?.criteria?.samples || []).map(x=>({kind:"成对采样",label:x.label,rect:x.reference_region,other:x.rendered_region})),
      ...(chosen?.candidate?.optimization_regions || []).map(rect=>({kind:"优化区域",rect})),
    ];
    if (frame?.region && file) overlays.push({kind:"本次目标",label:frame.label,rect:frame.region});
    const canProbe = (!frame || official) && record.status === "gate_a" && Boolean(record.workflow?.sketches?.some(s=>s.risk_probes?.length));
    inspector.load(urls,[record.id,...urls.map(x=>x.src),frame?.id || ""].join(","),overlays,canProbe);
    const strip = $("studio-films"), notice = $("studio-history-notice");
    const selectedId = chosen?.id ?? (frame ? null : "");
    for (const btn of strip.querySelectorAll(".film-btn")) btn.setAttribute("aria-pressed",String(btn.dataset.previewId === selectedId));
    notice.hidden = !frame || Boolean(chosen);
    if (!notice.hidden) notice.textContent = "历史预览 · "+frame.label+(frame.message?" · "+frame.message:"");
    $("studio-film-lab").hidden = !chosen?.code;
    strip.hidden = !items.length && !frame;
  }

  function showStateNote(record) {
    const state = record.details;
    const stage = state.inflight || state.pending_stage;
    const hint = record.status === "blocked" && failedStage
      ? record.workflow?.criteria_retry_available ? "可在审批栏重试标准草拟。" :
        chosen?.candidate?.scope === "scene" && !chosen.candidate.review_path && chosen.file ? "可下载本轮候选，或用原参考、候选和冻结标准新建独立评审。" :
        record.packages?.some(pkg => pkg.protocol === "scene_planning_v1") ? "可用下方已保存的规划方案新建生成任务。" :
        record.packages?.some(pkg => pkg.protocol === "scene_observations_v1") ? "可用下方已保存的观察包继续规划。" :
        "可在「新建运行」中选择已有参考图重新提交。"
      : "";
    $("studio-state-note").textContent = [statusLabel(record), failedStage?.reason || state.reason, hint,
      busy(record) && stage && "执行阶段 · " + stage, record.prompt !== title(record) && record.prompt].filter(Boolean).join("\n");
  }

  function renderBody(record) {
    const state = record.details;
    if (record.id !== lastRun) {
      lastRun = record.id; configureLayout(); stageId = ""; explicitStage = false; previewId = ""; tab = "stage";
      generationBrowsing = null;
      if (dialog.open) dialog.close();
    }
    const current = state.pending_review_candidate_id || state.current_candidate?.id || "";
    if (current !== lastCandidate) {
      lastCandidate = current; previewId = current;
      if (!generationBrowsing?.run) generationBrowsing = null;
    }
    reference = wf(record,state.reference_path) || record.files.find(f=>f.name === "reference.png") || record.files.find(f=>f.name.endsWith("/reference.png"));
    syncFailure(record);
    const stages = stageRows(record);
    if (!explicitStage || !stages.some(x=>x.id === stageId)) {
      const terminal = !["running","settling","gate_a","gate_b"].includes(record.status);
      const latest = terminal ? stages.find(x=>x.failure) || stages.findLast(x=>x.done) : stages.find(x=>!x.done);
      stageId = (stages.find(x=>x.active) || latest || stages[0]).id;
    }
    $("studio-run-title").textContent = title(record);
    $("studio-run-status").textContent = statusLabel(record);
    $("studio-run-meta").textContent = [modeLabel(record),record.id,state.revision == null ? "" : "版本 " + state.revision].filter(Boolean).join(" · ");
    window.SDGates.renderBudget($("studio-budget"), state);
    $("studio-stop").hidden = record.status !== "running" || record.details.autonomy_status === "running";
    $("studio-stop").disabled = stopping;
    renderStages(stages);
    if (stageId !== "generate" || tab !== "stage") generationBrowsing = null;
    const items = previews(record);
    showCandidates(record,items);
    renderPreview(record,items);
    $("studio-handoffs").replaceChildren(...handoffs(record));
    showStateNote(record);
    renderDrawer(record,stages,items);
    const delivery = matching(record,state.delivery_path).map(fileRow);
    if (state.delivery_path && delivery.length) {
      delivery.unshift(node("p", "复现验收帧请使用 shader.glsl 和 uniforms.json，并沿用该候选的画布尺寸与时间。烘焙版可单文件运行，浮点舍入可能略有差异。", "tiny"));
    }
    $("studio-delivery").replaceChildren(...delivery);
  }
  function render() {
    if (!root) return;
    renderSidebar();
    const record = job();
    autonomy?.render(record);
    exploration?.render(record);
    $("studio-empty").hidden = Boolean(record);
    $("studio-active").hidden = !record;
    if (record) {
      const key = JSON.stringify([record.id,record.mode,record.status,record.name,record.prompt,record.details,record.workflow,record.files,record.source,record.source_package,record.packages,window.SDNEWRUN.canUseLegacyReport(record),tab === "log" && record.log]);
      if (key !== detailKey) { renderBody(record); detailKey = key; }
      gate.render(record,record.status === "gate_b" ? chosen?.candidate : null);
      $("studio-passive").hidden = !$("workflow-panel").hidden;
    } else {
      if (dialog.open) dialog.close();
      lastRun = detailKey = ""; reference = chosen = generationBrowsing = null; setPanel("list",false);
    }
    window.SDBENCH?.mountQueue?.(root.querySelector("[data-bench-queue]"));
  }

  function prefillRevision({jobId,candidateId,route,parameterNames=[],reason,expectedRevision}) {
    const record = live().jobs.find(x=>x.id === jobId);
    if (record?.status !== "gate_b" || record.details.current_candidate?.id !== candidateId || record.details.revision !== expectedRevision) {
      throw new Error("任务已推进，请重新打开当前候选并核对修改。");
    }
    if (!["numeric_tuning","code_structure"].includes(route)) throw new Error("此改派路线不支持从沙盒回填");
    live().select(jobId); live().navigate("studio"); generationBrowsing = null; previewId = candidateId; detailKey = ""; render();
    const action = $("gate-action"), routeSelect = $("gate-route");
    if (![...action.options].some(opt=>opt.value === "reroute")) throw new Error("当前门禁无法改派");
    const option = [...routeSelect.options].find(opt=>opt.value === route);
    if (!option || option.disabled) throw new Error("当前候选缺少该路线所需的渲染记录");
    action.value = "reroute"; action.dispatchEvent(new Event("change"));
    routeSelect.value = route; routeSelect.dispatchEvent(new Event("change"));
    $("gate-parameters").value = parameterNames.join(", ");
    $("gate-reason").value = reason || "";
    $("gate-reason").focus();
    return true;
  }
  async function stop() {
    const record = job();
    if (!record || record.status !== "running" || stopping) return;
    stopping = $("studio-stop").disabled = true;
    try {
      await live().post("/api/stop/" + encodeURIComponent(record.id),{});
      await live().refresh();
    } catch (error) { live().toast(error.message); }
    finally { stopping = false; if (root) $("studio-stop").disabled = false; }
  }
  function regionSelected(event) {
    if (job()?.status !== "gate_a" || !event.detail?.rect || $("workflow-panel").hidden) return;
    const action = $("gate-action");
    if (!["run_probe","compare_plans"].includes(action.value)) {
      if (![...action.options].some(x=>x.value === "run_probe" && !x.disabled)) return;
      action.value = "run_probe"; action.dispatchEvent(new Event("change"));
    }
    const input = $("gate-probe-context");
    try { input.value = JSON.stringify({...JSON.parse(input.value || "{}"),target_region:event.detail.rect},null,2); }
    catch { live().toast("试验上下文 JSON 无效，请修正后再填入框选结果。"); }
  }
  function sizeDrawer(size) {
    drawerSize = size;
    root.querySelector(".studio-stage").dataset.drawerSize = size;
    const labels = {normal:"标准",expanded:"展开",collapsed:"收起"};
    $("studio-drawer-size").textContent = "抽屉 · " + labels[size];
  }
  function nextDrawerSize() {
    sizeDrawer(drawerSizes[(drawerSizes.indexOf(drawerSize) + 1) % drawerSizes.length]);
  }
  function setPanel(which, collapsed) {
    const left = which === "list", panel = root.querySelector(left ? ".studio-shell" : ".studio-split");
    panel.classList.toggle(left ? "nav-collapsed" : "cockpit-collapsed",collapsed);
    const target = $(left ? "studio-sidebar" : "studio-cockpit");
    target.inert = collapsed;
    $("studio-toggle-" + which).setAttribute("aria-expanded",String(!collapsed));
  }
  function configureLayout() {
    if (layoutOverride) return;
    setPanel("list",Boolean(job()) && window.matchMedia("(max-width: 1120px)").matches);
    setPanel("gate",false);
  }
  function shortcut(event) {
    if (live().view !== "studio" || !job() || event.isComposing || event.defaultPrevented || event.altKey ||
        event.ctrlKey || event.metaKey || event.target.closest?.("input,select,textarea,[contenteditable=true]") ||
        document.querySelector("dialog[open], [popover]:popover-open")) return;
    const key = event.key.toLowerCase();
    if (/^[1-4]$/.test(key)) inspector.querySelector('[data-mode="' + (Number(key)-1) + '"]')?.click();
    else if (key === "b") {
      const backgrounds = [...inspector.querySelectorAll("[data-bg]")];
      const index = backgrounds.findIndex(x=>x.getAttribute("aria-pressed") === "true");
      backgrounds[(index + 1) % backgrounds.length]?.click();
    } else if (key === "[" || key === "]") {
      const stages = [...$("studio-stages").children];
      const index = stages.findIndex(x=>x.getAttribute("aria-current") === "step");
      stages[Math.max(0,Math.min(stages.length-1,index + (key === "]" ? 1 : -1)))]?.click();
    } else if (key === "d") nextDrawerSize();
    else return;
    event.preventDefault();
  }
  function init(container) {
    if (root === container) return;
    root = container;
    root.innerHTML = `
      <div class="studio-shell live-studio">
        <aside class="studio-sidebar" id="studio-sidebar">
          <div class="sidebar-head">
            <div class="sidebar-title-row"><h2>运行收件箱</h2><span class="tiny mono" id="studio-count">0</span></div>
            <input type="search" class="sidebar-search" id="studio-search" placeholder="搜索任务或运行 ID" aria-label="搜索运行">
            <div class="sidebar-filters" aria-label="运行筛选">
              <button type="button" class="chip-filter" data-filter="all" aria-pressed="true">全部</button>
              <button type="button" class="chip-filter" data-filter="waiting" aria-pressed="false">待处理</button>
              <button type="button" class="chip-filter" data-filter="running" aria-pressed="false">运行中</button>
            </div>
          </div>
          <div class="sidebar-list" id="studio-runs"></div>
        </aside>
        <div class="studio-workspace">
          <div data-bench-queue></div>
          <section class="live-studio-empty" id="studio-empty"><div><h1>开始一次 Shader 运行</h1>
            <p>选择参考 PNG，提交后查看各阶段的进度和产物。</p>
            <button type="button" id="studio-create" class="btn primary">新建运行</button></div></section>
          <div id="studio-active" hidden>
            <div class="pipeline-bar">
              <div class="pipeline-top"><button type="button" class="btn xs secondary" id="studio-toggle-list" aria-controls="studio-sidebar" aria-expanded="true">运行列表</button><div class="pipeline-ident"><h1 id="studio-run-title"></h1><span id="studio-run-status" class="badge"></span></div>
                <button type="button" class="btn xs secondary" id="studio-toggle-gate" aria-controls="studio-cockpit" aria-expanded="true">审批面板</button>
                <button type="button" class="btn xs danger" id="studio-stop" hidden>停止运行</button></div>
              <div class="pipeline-meta"><span id="studio-run-meta"></span><details id="studio-budget" hidden></details></div>
              <div class="pipeline-steps" id="studio-stages" aria-label="阶段与输入输出"></div>
            </div>
            <div class="studio-split">
              <section class="studio-stage">
                <div class="card"><shader-inspector-v2></shader-inspector-v2><div class="filmstrip" id="studio-films"></div></div>
                <div class="card drawer-card"><div class="drawer-header"><div id="studio-drawer-tabs" aria-label="运行详情"></div><button type="button" class="btn xs secondary" id="studio-drawer-size" title="循环切换抽屉高度 (D)">抽屉 · 标准</button></div><div class="drawer-body" id="studio-drawer"></div></div>
              </section>
              <aside class="cockpit-col" id="studio-cockpit"><div class="cockpit-scroll">
                <div id="studio-gate-host"></div>
                <div id="studio-autonomy-host"></div>
                <section id="studio-passive"><h2>运行状态</h2><p id="studio-state-note"></p><div id="studio-delivery"></div></section>
                <div id="studio-exploration-host"></div>
                <div id="studio-handoffs"></div>
              </div></aside>
            </div>
          </div>
        </div>
      </div>
      <dialog class="modal-dialog live-file-dialog" id="studio-file-dialog" aria-labelledby="studio-file-title">
        <div class="drawer-header"><h2 id="studio-file-title"></h2><span id="studio-file-download"></span><button type="button" class="btn xs secondary" id="studio-file-close">关闭</button></div>
        <div id="studio-file-content"></div>
      </dialog>`;
    inspector = root.querySelector("shader-inspector-v2");
    inspector.addEventListener("region-select", regionSelected);
    drawer = $("studio-drawer"); dialog = $("studio-file-dialog");
    dialog.addEventListener("close", () => dialogReader?.abort());
    $("studio-file-close").onclick = () => dialog.close();
    $("studio-create").onclick = () => live().openNewRun();
    $("studio-stop").onclick = stop;
    $("studio-drawer-size").onclick = nextDrawerSize;
    for (const name of ["list","gate"]) $("studio-toggle-" + name).onclick = event => {
      layoutOverride = true; setPanel(name,event.currentTarget.getAttribute("aria-expanded") === "true");
    };
    window.matchMedia("(max-width: 1120px)").addEventListener("change",() => { layoutOverride = false; configureLayout(); });
    document.addEventListener("keydown",shortcut);
    $("studio-search").oninput = event => { query = event.target.value.trim().toLocaleLowerCase(); renderSidebar(); };
    for (const chip of root.querySelectorAll("[data-filter]")) chip.onclick = () => {
      filter = chip.dataset.filter;
      root.querySelectorAll("[data-filter]").forEach(x=>x.setAttribute("aria-pressed",String(x === chip)));
      renderSidebar();
    };
    gate = window.SDGates.mount($("studio-gate-host"),{
      getJob:job, getViewedId:() => chosen?.candidate?.id || "",
      showCandidate:id => {
        previewId = id; generationBrowsing = null; detailKey = ""; render();
      },
      isBusy:() => live().jobs.some(busy),
      isShowing:(name,file) => Boolean(file && !inspector.hasAttribute("aria-busy") && inspector.images[name === "reference" ? 0 : 1]?.src === file.url),
      post:(path,body)=>live().post(path,body), refresh:()=>live().refresh(),
    });
    const controls = {
      getJob:job, isBusy:() => live().jobs.some(busy), select:id=>live().select(id),
      post:(path,body)=>live().post(path,body), refresh:()=>live().refresh(),
    };
    autonomy = window.SDAUTONOMY?.mount({...controls,host:$("studio-autonomy-host")});
    exploration = window.SDEXPLORATION?.mount({...controls,host:$("studio-exploration-host")});
    render();
  }
  window.SDSTUDIO = {init,render,prefillRevision};
})();
