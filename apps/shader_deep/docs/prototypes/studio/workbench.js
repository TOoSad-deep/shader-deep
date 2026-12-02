"use strict";

const benchmark = archive.bench;
const byId = id => document.getElementById(id);
const esc = value => String(value ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
const fmt = value => value.toLocaleString("zh-CN");
const timeFmt = new Intl.DateTimeFormat("en-GB", {timeZone:"Asia/Shanghai", hour:"2-digit", minute:"2-digit", second:"2-digit", hour12:false});
const timeAt = index => timeFmt.format(new Date(db.events[index].time));
const variantNames = {A:"阶段视图", B:"画面对照", C:"事件视图"};
const stageNames = {analysis:"观察", planning:"规划", criteria:"整理评审标准", generation:"生成", review:"独立评审", diagnosis:"诊断"};
const actions = {generate_scene:"生成整图", reroute:"人工改派", rollback:"回滚候选", accept:"接收交付"};
const events = {stage_start:"阶段开始", stage_end:"阶段结束", stage_error:"阶段异常", gate_submitted:"提交决定", state:"更新快照", operator_budget_increase:"调整历史预算", operator_round_allowance:"调整历史轮次"};
const verdicts = {needs_revision:"需要修订", no_major_issue_observed:"未见重大问题", inconclusive:"证据不足"};
const modes = {appearance:"外观复现", mechanism:"机理验证", boundary:"契约边界"};
const primaryStages = [
  // 事件下标将解说锚定到同一条 trace。输入输出只列该时刻已经存在的材料。
  [0, "观察参考图", "运行中", "active", "观察角色读取固定原图与要求，开始记录元素、特征和关系。", ["reference","request"], [], "观察报告尚未发布。"],
  [2, "发布观察报告", "已发布", "done", "观察包记录了 3 个元素、8 个特征和 3 条关系。规划将使用这个版本。", ["reference","request"], ["elements","features","relations"]],
  [5, "发布整图方案", "已发布", "done", "规划把观察条目映射到 9 个实现方法，组合为整图方案 S1。", ["elements","features","relations"], ["mechanisms","sketches"]],
  [7, "门禁 A · 确认方案", "等待人工", "wait", "评审标准草案已整理。此时由人选择整图、局部试验或方案对照，并确认评审标准。", ["sketches","draft"], [], "等待选择方案和冻结标准。"],
  [9, "冻结评审标准", "已确认", "done", "操作者选择 S1 直接生成整图。本次决定同时固定后续评审使用的标准。", ["sketches","draft","event:8"], ["frozen"]],
  [11, "生成整图", "运行中", "active", "生成角色按选定方案编写 GLSL 并渲染。此刻还没有登记工作流候选。", ["reference","request","sketches"], [], "等待生成角色选定候选。"],
  [13, "登记首轮候选", "已登记", "done", "生成角色选定本次渲染的 C002。候选图和实际代码已可查看。", ["reference","sketches"], ["code","preview"]],
  [16, "发布独立评审", "已发布", "done", "评审角色对照同帧参考图、候选图和冻结标准，记录逐项差异。", ["reference","preview","frozen"], ["review"]],
  [19, "门禁 B · 审核候选", "等待人工", "wait", "首轮评审标出 3 项重大问题。可以对照高光和底缘，再查看诊断给出的修订理由。", ["review","diagnosis","code"], [], "候选与建议均已就绪，等待人工接收、修订或归档。"],
  [20, "改派结构修订", "已提交", "done", "操作者要求修订高光、底缘、渐变与投影，将任务改派到 GLSL 结构修改。", ["review","diagnosis","code"], ["event:20"]],
  [24, "输出预算耗尽", "运行受阻", "error", "本轮生成在登记新候选前耗尽输出额度。异常事件保留了停止原因。", ["frozen","event:20"], ["event:23","event:24"]],
  [26, "恢复已评审候选", "历史操作", "plain", "这次历史实验补充了输出预算，并从首轮已评审候选继续。", ["event:24"], ["event:26","preview"]],
  [31, "登记修订候选", "已登记", "done", "第三轮生成返回新的 C002。它属于另一条生成运行，可以单独核对代码与图像。", ["event:27","sketches"], ["code","preview"]],
  [36, "诊断未能发布", "阶段异常", "error", "本轮已有正式评审，记录了 1 项回归。数值调参归因校验失败，诊断未生成建议卡。", ["review","code"], ["event:36"]],
  [38, "回滚到首轮候选", "已回滚", "done", "操作者恢复首轮已评审的 C002 作为修订起点。右侧显示恢复后的候选。", ["event:37"], ["preview","review"]],
  [44, "登记最终轮候选", "已登记", "done", "第四轮选定 C001，已登记渲染图和 GLSL，等待独立评审。", ["event:40","sketches"], ["code","preview"]],
  [47, "门禁 B · 复核修订", "等待人工", "wait", "复评未见重大问题，仍有 1 项轻微差异。等待操作者决定是否接受。", ["preview","review","frozen"], [], "等待人工作出最终决定。"],
  [49, "接收并交付", "已交付", "done", "操作者接受左上高光略宽、略亮的差异。交付包保存了预览、GLSL、参数和决定。", ["review","event:48"], ["accepted","finalPng","finalCode","uniforms","baked"]]
].map(([index,title,status,tone,blurb,inputs,outputs,pending]) => ({index,title,status,tone,blurb,inputs,outputs,pending}));
const targets = {
  workflow: {label:"完整工作流", family:"工作流", entry:"shader-deep-workflow start", from:"参考 PNG 与要求", to:"着色器、预览和接收记录"},
  analysis: {label:"观察 Agent", family:"Agent", entry:"shader-deep-analyze", from:"参考 PNG 与观察要求", to:"元素、特征和关系（E/F/R）"},
  planning: {label:"规划 Agent", family:"Agent", entry:"shader-deep-plan", from:"观察包与规划要求", to:"实现方法和整图方案（M/S）"},
  generation: {label:"生成 Agent", family:"Agent", entry:"shader-deep", from:"参考 PNG 或规划包", to:"候选 GLSL 和渲染 PNG"},
  review: {label:"独立评审 Agent", family:"Agent", entry:"shader-deep-review", from:"参考 PNG、渲染 PNG 和任务 JSON", to:"逐项视觉评审报告"},
  render: {label:"WebGL2 渲染器", family:"程序模块", entry:"WebGL2Renderer.render", from:"GLSL、画布和时间", to:"单帧渲染 PNG"}
};
const taskMaterials = {analysis:["reference","request"],planning:["elements","features","relations","request"],generation:["reference","sketches"],review:["reference","preview","frozen"]};
function makeCatalog() {
  const pink={...archive, title:"粉色光泽球复现", kind:"workflow", target:"workflow", outcome:"已交付", defaultAt:19, stages:primaryStages, films:[19,36,47], gates:{a:[7],b:[19,47]}};
  const map=new Map([[pink.run,pink]]);
  for (const rec of archive.otherRecords) {
    rec.stages=rec.points.map(([index,title,status,tone,blurb,inputs,outputs])=>({index,title,status,tone,blurb,inputs,outputs}));
    map.set(rec.run,rec);
  }
  for (const child of archive.children) {
    const role=targets[child.target], inputs=taskMaterials[child.target];
    const stages=[
      {index:0,title:role.label + "开始",status:"运行中",tone:"active",blurb:`本次子任务读取${role.from}。`,inputs,outputs:[],pending:"等待此阶段发布制品。"},
      {index:1,title:"发布本阶段结果",status:"已完成",tone:"done",blurb:`已记录的输出为${role.to}。`,inputs,outputs:child.outputs}
    ];
    map.set(child.run,{...child, title:role.label + " · 粉色光泽球",kind:"task",parent:pink.run,outcome:"已完成",defaultAt:1,
      events:child.sourceIndices.map(i=>pink.events[i]),width:pink.width,height:pink.height,frame:pink.frame,stages,
      documents:pink.documents,candidates:pink.candidates});
  }
  return map;
}
function runPicker() {
  const all=[...records.values()];
  const groups=[["本地新建","draft"],["测试集模拟","batch"],["历史工作流","workflow"],["历史 Agent 子任务","task"]];
  const items=groups.map(([name,kind])=>{
    const rows=all.filter(r=>r.kind===kind);
    if (!rows.length) return "";
    if (kind==="draft" || kind==="batch") rows.reverse();
    return `<optgroup label="${name}">${rows.map(r=>`<option value="${esc(r.run)}" ${!missingRequested&&r.run===db.run?"selected":""}>${esc(r.title)} · ${r.local?"":"最终"}${esc(r.outcome)} · ${esc(r.run)}</option>`).join("")}</optgroup>`;
  }).join("");
  return `<section class="run-picker"><div class="picker-field"><label for="run-picker">选择运行或任务</label><select id="run-picker">${missingRequested?'<option selected disabled>请选择其他运行…</option>':""}${items}</select></div><button class="btn primary" data-page="new">＋ 新建运行</button></section>`;
}
function chooseRun(id,latest=false) {
  const next=records.get(id);
  if (!next) return;
  pause(); positions.set(db.run,cursor);
  db=next; cursor=latest?next.defaultAt:(positions.get(id) ?? next.defaultAt); page="run";missingRequested=false;
  logFilter="all";if(matchMedia("(max-width:820px)").matches)navCollapsed=true; addressUpdate();render();window.scrollTo(0,0);say("已选择"+next.title);
}

function eventTitle(row) {
  return row.label || (row.stage ? `${stageNames[row.stage] || row.stage} · ${events[row.event] || row.event}` : actions[row.action] || events[row.event] || row.event);
}
function inspectPoint(index) {
  const marked=db.stages.find(p=>p.index===index);
  if (marked) return marked;
  const row = db.events[index];
  const materials = {
    analysis:["reference","request"], planning:["request","elements","features","relations"],
    criteria:["reference","request","features","sketches"], generation:["reference","request","sketches"],
    review:["reference","preview","frozen"], diagnosis:["reference","code","preview","review"]
  };
  const linked = [row.observation && "features",row.planning && "sketches",row.criteria && "frozen",row.review && "review"].filter(Boolean);
  return {index, title:eventTitle(row), status:events[row.event], tone:row.event === "stage_error" ? "error" : "active",
    blurb:row.error || row.reason || `工作流记录了第 ${row.revision} 版快照对应的事件。`,
    inputs:materials[row.stage] || linked, inputLabel: row.stage ? "阶段输入" : "关联制品",
    outputs:[`event:${index}`], outputLabel:"事件记录"};
}

// 仅在内存中推进演示队列。查询参数用于共享某个回放布局与时刻。
const address = new URL(location.href);
const options = address.hash.startsWith("#view?") ? new URLSearchParams(address.hash.slice(6)) : address.searchParams;
let page = ["bench","new"].includes(options.get("page")) ? options.get("page") : "run";
let variant = Object.hasOwn(variantNames, options.get("variant")) ? options.get("variant") : "A";
const records=makeCatalog(), positions=new Map();
let unresolvedRun=options.get("run");
let missingRequested=options.has("run")&&!records.has(options.get("run"));
let db=records.get(options.get("run")) || records.get(archive.run);
const givenAt = options.get("at");
let cursor = (!options.has("run") || options.get("run")===db.run) && givenAt !== null && /^\d+$/.test(givenAt) && Number(givenAt) < db.events.length ? Number(givenAt) : db.defaultAt;
let logFilter = "all", playing = null;
let suite = options.get("suite") === "core" ? "core" : "smoke";
let scopeMode=options.has("scope")&&["single","smoke","core"].includes(options.get("scope"))?options.get("scope"):options.get("suite")==="core"?"core":"single";
if (scopeMode!=="single") suite=scopeMode;
let caseId=benchmark.suites[suite][0], selected=new Set(scopeMode==="single"?[caseId]:benchmark.suites[suite]), batch=null;
let customOpen=false, listOpen=false, workTimer=null;
function addressUpdate() {
  const url = new URL(location.href);
  const params = new URLSearchParams({page,variant,run:missingRequested?unresolvedRun:db.run,at:String(cursor),suite});
  if(!missingRequested && db.local && cursor===db.defaultAt)params.set("follow","latest");
  if(page==="bench"&&(viewedBatch||batch))params.set("batch",viewedBatch||batch.id);
  if (page==="new") {params.set("target",launchTarget);if(launchDraft().source)params.set("from",launchDraft().source);}
  if (page==="bench") params.set("scope",scopeMode);
  url.search = params.toString(); url.hash = "";
  try { history.replaceState(null,"",url); }
  catch { location.hash="view?" + params.toString(); }
}
function say(message) { byId("notice").textContent = message; }
function badge(label,tone="plain") { return `<span class="pill tone-${tone}">${esc(label)}</span>`; }
function candidate() { return db.candidates[db.events[cursor].candidate]; }
function nodeBelongsToRound(row) { return db.local ? "本页模拟" : row.round === 0 ? "前期准备" : `第 ${row.round} 轮`; }
function tracePath(index) {
  if (db.local) return "本页事件 #" + (index+1);
  const line=(db.sourceIndices?.[index] ?? index)+1;
  return (db.parent ? "父流程 / " : "") + "workflow-trace.jsonl #" + line;
}
function artifact(key) {
  if (key.startsWith("event:")) {
    const i = Number(key.slice(6)), row = db.events[i];
    return {title:eventTitle(row), path:tracePath(i), kind:db.local?"JSON":"JSONL", body:row};
  }
  if (["preview","code","review","diagnosis"].includes(key)) {
    const c = candidate(), row = db.events[cursor];
    if (!c || (key === "review" && !row.review) || (key === "diagnosis" && !row.diagnosis)) return null;
    return db.documents[c.prefix + key];
  }
  const doc = db.documents[key];
  return doc?.alias ? {...doc,body:db.documents[doc.alias].body} : doc;
}
function fileButton(key) {
  const doc = artifact(key);
  return doc ? `<button type="button" class="file" data-file="${esc(key)}"><span class="file-type">${esc(doc.kind)}</span><span class="file-title">${esc(doc.title)}</span><span class="open" aria-hidden="true">↗</span></button>` : "";
}
function ioBlock(point) {
  const col = (label,keys,empty) => {
    const files = keys.filter(k=>artifact(k));
    return `<section><h3>${label}<span>${files.length}</span></h3>${files.map(fileButton).join("") || `<p class="empty-note">${esc(empty)}</p>`}</section>`;
  };
  return `<div class="io">${col(point.inputLabel || "阶段输入",point.inputs,"当前事件没有单列输入。")}${col(point.outputLabel || "阶段输出",point.outputs,point.pending || "等待阶段产出。")}</div>`;
}

function pointHead(point) {
  const row = db.events[cursor];
  const version=db.local ? `本页事件 #${cursor+1}` : `REV ${row.revision}`;
  return `<div class="smallcap">${timeAt(cursor)} · ${version}</div><div class="spread"><h2>${esc(point.title)}</h2>${badge(point.status,point.tone)}</div><p class="detail-lead">${esc(point.blurb)}</p>`;
}
function sourceLine() {
  return `<div class="source-line"><span>${db.local?"本页模拟":"历史记录"} · 上海时间</span><button class="text-button mono" data-file="event:${cursor}">${esc(tracePath(cursor))} ↗</button></div>`;
}
function gateRoutes() {
  const plan=db.gates?.a.includes(cursor), review=db.gates?.b.includes(cursor);
  if (!plan && !review) return "";
  const routes=plan ? [
    ["生成整图","冻结标准后，用选定的 S 生成整图并独立评审。"],
    ["局部试验","指定一至两个高风险区域。每个片段经门禁 B 晋升后，才能进入后续试验或整图。"],
    ["比较方案","两条路线按同一标准生成与评审，再回门禁 A 选择要送往门禁 B 的候选。"]
  ] : [
    ["接收","整图候选进入交付。局部试验候选经人工晋升后可供后续整图复用。"],
    ["修订或改派","采纳诊断，或指定复核观察、更换方案、修改代码、调整参数、补充证据等路线。"],
    ["回滚或归档","有合适的历史候选时可以回滚。归档会保留停止原因与已产生的材料。"]
  ];
  return `<details class="gate-routes"><summary>门禁 ${plan?"A":"B"} 的流转选项</summary><dl>${routes.map(([name,desc])=>`<div><dt>${name}</dt><dd>${desc}</dd></div>`).join("")}</dl></details>`;
}

const filterNames = {all:"全部",stages:"阶段",gates:"人工决定",errors:"异常"};
function inFilter(row) {
  if (logFilter === "stages") return row.event.startsWith("stage_");
  if (logFilter === "gates") return row.event === "gate_submitted";
  if (logFilter === "errors") return row.event === "stage_error" || row.phase === "blocked";
  return true;
}
function ledgerLayout(point) {
  const rowList = db.events.map((r,i)=> {
    if (!inFilter(r)) return "";
    return `<tr data-ledger-row="${i}" class="${i===cursor?"selected":""}"><td class="mono">${timeAt(i)}</td><td><button class="row-btn ${r.event==="stage_error"?"tone-error":""}" data-log="${i}" aria-pressed="${i===cursor}">${esc(eventTitle(r))}</button></td><td class="mono">${r.phase}</td><td class="mono">${db.local?"#"+(i+1):"r"+r.revision}</td></tr>`;
  }).join("");
  const buttons = db.local ? "" : Object.entries(filterNames).map(([id,label])=>`<button data-filter="${id}" aria-pressed="${id===logFilter}">${label}</button>`).join("");
  return `<div class="ledger-layout"><section class="panel"><div class="panel-head"><h2>事件记录 <small class="mono quiet">${db.events.filter(inFilter).length} / ${db.events.length}</small></h2><div class="seg">${buttons}</div></div><div class="table-scroll"><table><thead><tr><th>上海时间</th><th>事件</th><th>${db.local?"模拟状态":db.parent?"父流程状态":"流程状态"}</th><th>${db.local?"序号":"版本"}</th></tr></thead><tbody>${rowList}</tbody></table></div></section><article class="panel detail">${pointHead(point)}${fileButton("event:"+cursor)}${ioBlock(point)}</article></div>`;
}
function runScreen() {
  if(missingRequested)return taskBoard()+runPicker()+'<section class="panel bench-setup"><h1>未找到这条运行记录</h1><p>链接中的任务在当前浏览器没有保存。旧版临时任务需要回到原标签页查看。</p><button class="btn" data-open-run="'+archive.run+'">打开内置历史示例</button></section>';
  const point=inspectPoint(cursor);
  return studioScreen(point);
}

const jobStates = {
  blocked:["运行受阻","error"], queued:["排队中","plain"], observe:["观察与规划中","active"], gate_a:["等待门禁 A","wait"],
  generate:["生成与评审中","active"], gate_b:["等待门禁 B","wait"],
  accepted:["已模拟接收","done"], archived:["已模拟归档","plain"], stopped:["已停止","plain"]
};
const demoSteps = {
  observe:["gate_a","推进到门禁 A"], gate_a:["generate","模拟确认方案"], generate:["gate_b","推进到门禁 B"], gate_b:["accepted","模拟接收"]
};
function currentJob() { return batch?.jobs.find(j=>j.state==="blocked" || Object.hasOwn(demoSteps,j.state)); }
function setJobState(job,state,note="") {
  job.state=state;
  const [label,tone]=jobStates[state], rec=records.get(job.run);
  localEvent(rec,label,note||"测试集界面记录的队列演示。题目输入使用脱敏后的 AgentBenchmarkInput。",tone,state);
}
function batchJob(id,batchId) {
  const t=benchmark.tasks[id], input=t.input;
  const rec=localRecord({batchId,reviewGuide:t.reviewGuide,title:id+" · "+t.title,target:"workflow",width:input.width,height:input.height,
    documents:{caseInput:{title:"题目输入",kind:"JSON",path:id+" · AgentBenchmarkInput",body:input}}},"batch");
  const job={id,run:rec.run};setJobState(job,"queued");return job;
}
function caseName(id) { return benchmark.tasks[id].title; }
const scopes={
  single:["先试一题","选一张参考图，体验完整流程。"],
  smoke:["快速回归","从 7 类视觉能力中各取一题。"],
  core:["完整回归","覆盖核心题单中的全部 26 题。"]
};
function benchTitle(label) {
  return `<div class="hero"><div><div class="crumb"><strong>测试集</strong><span>/</span><span>${label}</span></div><h1>${label}</h1></div></div>`;
}
function casePreview(id) {
  const t=benchmark.tasks[id], v=t.input;
  return `<article class="panel bench-preview"><img src="${benchmark.thumbs[v.asset_id]}" alt="${esc(t.title)}的参考图缩略图"><div><small class="quiet">参考图 · ${esc(id)}</small><h3>${esc(t.title)}</h3><p>${esc(v.generation_prompt)}</p><button class="text-button" data-input="${id}">查看完整题目输入 ↗</button></div></article>`;
}
function selectionRows(ids) {
  const rows=ids.map(id=>`<tr><td><label class="pick-label"><input type="checkbox" data-pick="${id}" ${selected.has(id)?"checked":""}>${esc(caseName(id))}</label></td><td>${modes[benchmark.tasks[id].mode]}</td><td><button class="text-button" data-input="${id}" aria-label="查看 ${esc(caseName(id))} 的输入">输入 ↗</button></td></tr>`).join("");
  return `<details id="custom-selection" ${customOpen?"open":""}><summary>自选题目（已选 ${selected.size} / ${ids.length}）</summary><label class="pick-label pick-all"><input id="pick-all" type="checkbox" ${selected.size===ids.length?"checked":""}>全选</label><div class="table-scroll"><table><tbody>${rows}</tbody></table></div></details>`;
}
function setupBench() {
  const choices=Object.entries(scopes).map(([id,[name,detail]])=>`<button class="bench-choice" data-suite="${id}" aria-pressed="${scopeMode===id}"><b>${name}</b><span>${detail}</span></button>`).join("");
  const single=scopeMode==="single";
  const menu=benchmark.suites.core.map(id=>`<option value="${id}" ${id===caseId?"selected":""}>${esc(caseName(id))} · ${id}</option>`).join("");
  const first=single?caseId:benchmark.suites[suite].find(id=>selected.has(id));
  return `${benchTitle("运行测试集")}<div class="bench-flow"><section class="panel bench-setup"><h2>想跑哪些题？</h2><div class="scope-grid">${choices}</div>
    ${single?`<label for="single-case">测试题目</label><select id="single-case">${menu}</select>`:selectionRows(benchmark.suites[suite])}
    <div class="bench-launch"><div><strong>本次将运行 ${selected.size} 题</strong><p>${selected.size?"草稿会模拟执行，在确认方案和接收结果时等你选择。":"勾选至少一道题即可开始。"}真实模型调用为 0。</p></div><button class="btn primary" data-start-batch ${selected.size?"":"disabled"}>开始模拟（${selected.size} 题） →</button></div></section>
    ${first?casePreview(first):""}</div>`;
}
function batchList(finished,b=batch) {
  const rows=b.jobs.map((j,i)=>`<tr><td class="mono">${i+1}</td><td>${esc(caseName(j.id))}<small class="job-id">${j.id}</small></td><td>${badge(...jobStates[j.state])}</td><td><button class="text-button" data-open-run="${j.run}" aria-label="查看 ${esc(caseName(j.id))} 的运行记录">运行记录 ↗</button></td></tr>`).join("");
  const table=`<div class="table-scroll"><table><thead><tr><th>顺序</th><th>题目</th><th>模拟状态</th><th>详情</th></tr></thead><tbody>${rows}</tbody></table></div>`;
  return finished?table:`<details id="batch-list" ${listOpen?"open":""}><summary>查看本批 ${batch.jobs.length} 题的进度</summary>${table}</details>`;
}
function benchScreen() {
  if(viewedBatch && viewedBatch!==batch?.id){
    const old=savedBatches.get(viewedBatch);
    return benchTitle(old?"历史批次结果":"未找到这次批次")+'<section class="panel bench-setup">'+(old?'<h2>'+esc(batchName(old))+'</h2><p>视觉质量尚未评测。</p>'+batchList(true,old):'<p>当前浏览器没有这次批次的记录。</p>')+'<button class="btn" data-live-batch>返回当前测试集</button></section>';
  }
  if (!batch) return setupBench();
  const job=currentJob(), total=batch.jobs.length;
  if (!job) {
    const count=s=>batch.jobs.filter(j=>j.state===s).length;
    return `${benchTitle("批次结果")}<div class="bench-flow"><section class="panel bench-setup"><div class="spread"><h2>${batch.stopped?"模拟已停止":"模拟已结束"}</h2><button class="btn primary" data-reset-batch>再开一批 →</button></div><div class="result-counts">${[["模拟接收","accepted"],["归档","archived"],["停止","stopped"]].map(([label,key])=>`<div><b>${count(key)}</b><span>${label}</span></div>`).join("")}</div><p class="quiet">本批共 ${total} 题。视觉质量尚未评测。</p>${batchList(true)}</section></div>`;
  }
  const ix=batch.jobs.indexOf(job);
  const phases=["observe","gate_a","generate","gate_b"], pos=phases.indexOf(job.state==="blocked"?job.resumeAt:job.state);
  const steps=["观察与规划","确认方案","生成与评审","处理结果"].map((name,i)=>`<li class="${i===pos?"now":i<pos?"past":""}" ${i===pos?'aria-current="step"':""}>${name}</li>`).join("");
  return `${benchTitle("批次进度")}<div class="bench-flow"><section class="panel bench-setup"><div class="spread"><h2>第 ${ix+1} / ${total} 题 · ${esc(caseName(job.id))}</h2><button class="btn secondary" data-stop-batch>停止本批</button></div><ol class="batch-steps">${steps}</ol>${decisionPanel(job,"bench")}${batchList(false)}</section>${casePreview(job.id)}</div>`;
}
function showDialog(title, kind, path, html) {
  byId("dialog-kind").textContent = kind; byId("dialog-title").textContent = title;
  byId("dialog-body").innerHTML = `<p class="tiny mono path">${esc(path)}</p>${html}`;
  byId("viewer").showModal();
}
function openDoc(key) {
  const doc = artifact(key);
  if (!doc) return;
  if (playing) { pause(); render(); }
  const body = doc.kind==="PNG" ? `<img class="dialog-img" src="${doc.body}" alt="${esc(doc.title)}">` :
    `<pre class="code">${esc(typeof doc.body==="string" ? doc.body : JSON.stringify(doc.body,null,2))}</pre>`;
  showDialog(doc.title, doc.kind + (doc.excerpt ? " · 字段摘录":""), doc.path, body);
}
function openInput(id) {
  const t = benchmark.tasks[id];
  showDialog(t.title,"题目输入 · AgentBenchmarkInput",id+" · 文件路径相对素材目录",`<pre class="code">${esc(JSON.stringify(t.input,null,2))}</pre>`);
}

function keepInPanel(item, panel) {
  if (!item || !panel) return;
  const a=item.getBoundingClientRect(), b=panel.getBoundingClientRect();
  if (panel.scrollHeight>panel.clientHeight+1) {
    if (a.top<b.top+32) panel.scrollTop-=b.top+32-a.top;
    else if (a.bottom>b.bottom-14) panel.scrollTop+=a.bottom-b.bottom+14;
  }
  if (panel.scrollWidth>panel.clientWidth+1) {
    if (a.left<b.left+10) panel.scrollLeft-=b.left+10-a.left;
    else if (a.right>b.right-10) panel.scrollLeft+=a.right-b.right+10;
  }
}
function focusKey() {
  const el=document.activeElement;
  if(el?.id==="decision-focus")return "#decision-focus";
  if (!el || !["BUTTON","SELECT","INPUT","TEXTAREA"].includes(el.tagName)) return null;
  if (el.id) return "#"+CSS.escape(el.id);
  const attr=Array.from(el.attributes).find(a=>a.name.startsWith("data-"));
  return attr ? `[${attr.name}="${CSS.escape(attr.value)}"]` : null;
}
function render() {
  const selector=focusKey(), oldTable=document.querySelector(".table-scroll")?.scrollTop || 0;
  const previousInspector=document.querySelector("shader-inspector");
  document.querySelectorAll(".top [data-page]").forEach(btn=>{
    if (btn.dataset.page===page) btn.setAttribute("aria-current","page"); else btn.removeAttribute("aria-current");
  });
  byId("main").innerHTML=page==="run"?runScreen():page==="new"?launchScreen():benchScreen();
  mountStudio(previousInspector);
  const scroll=document.querySelector(".table-scroll");
  if (scroll) scroll.scrollTop=oldTable;
  if (page==="run"&&variant==="C") keepInPanel(document.querySelector("tr.selected"),scroll);
  if (byId("pick-all")) byId("pick-all").indeterminate=selected.size>0 && selected.size<benchmark.suites[suite].length;
  if (selector) document.querySelector(selector)?.focus({preventScroll:true});
}
function setPoint(n) {
  if (variant==="C" && !inFilter(db.events[n])) logFilter="all";
  cursor=n; addressUpdate(); render(); say(`${timeAt(n)}，${inspectPoint(n).title}`);
}
function adjacent(direction) {
  const stages=db.stages;
  const choices=direction>0 ? stages : [...stages].reverse();
  return choices.find(p=> direction>0 ? p.index>cursor : p.index<cursor)?.index ?? cursor;
}
function pause() { if (playing!==null) clearInterval(playing); playing=null; }
function playback() {
  if (playing) { pause(); render(); return; }
  if (cursor===db.events.length-1) setPoint(0);
  playing=setInterval(()=>{
    const n=adjacent(1);
    if (n===db.events.length-1) pause();
    setPoint(n);
  },1700);
  render();
}
function changePage(next) {
  pause(); page=next; addressUpdate(); render(); window.scrollTo(0,0);
}
function chooseSuite(id) {
  if (batch || !Object.hasOwn(scopes,id) || id===scopeMode) return;
  scopeMode=id; suite=id==="core"?"core":"smoke"; customOpen=false;
  if(id!=="single") caseId=benchmark.suites[suite][0];
  selected=new Set(id==="single"?[caseId]:benchmark.suites[suite]);addressUpdate();render();
}
function scheduleAutomaticStage() {
  clearTimeout(workTimer);
  const job=currentJob();
  if (!job || !["observe","generate"].includes(job.state)) return;
  const state=job.state;
  workTimer=setTimeout(()=>{if (currentJob()===job && job.state===state) advanceBatch(false,true);},950);
}
function batchChanged(message) {
  scheduleAutomaticStage();
  saveLocal();
  if(page==="bench" || page==="run") {addressUpdate();render();say(message);}
}
function resetBatch() {
  if (currentJob()) return;
  if(batch)savedBatches.set(batch.id,batch);
  batch=null;viewedBatch="";listOpen=false;
  if (scopeMode==="single") selected=new Set([caseId]);
  saveLocal();addressUpdate();render();
}
function nextQueued() {
  const next=batch.jobs.find(job=>job.state==="queued");
  if (next) { setJobState(next,"observe"); caseId=next.id; }
}
function startBatch() {
  if (!selected.size || currentJob()) return;
  const ids=scopeMode==="single"?[caseId]:benchmark.suites[suite];
  const id="suite-"+pageKey+"-"+String(++serial);
  viewedBatch=id;batch={id,scope:scopeMode,jobs:ids.filter(task=>selected.has(task)).map(task=>batchJob(task,id)),stopped:false};
  nextQueued(); batchChanged("模拟队列已创建");
}
function advanceBatch(archive=false,automatic=false) {
  const job=currentJob();
  if (!job || automatic!==["observe","generate"].includes(job.state) || (archive && job.state!=="gate_b")) return;
  setJobState(job,archive?"archived":demoSteps[job.state][0],automatic?"":archive?"人工选择归档此题。":job.state==="gate_a"?"人工确认本题演示方案和预设检查项，继续模拟生成。":"人工模拟接收，视觉质量仍待真实评测。"); caseId=job.id;
  if (!Object.hasOwn(demoSteps,job.state)) nextQueued();
  batchChanged(`${job.id}，${jobStates[job.state][0]}`);
}
function stopBatch() {
  if (!currentJob()) return;
  batch.jobs.forEach(j=>{ if (j.state==="queued" || j.state==="blocked" || Object.hasOwn(demoSteps,j.state)) setJobState(j,"stopped"); });
  batch.stopped=true; batchChanged("队列模拟已停止");
}
document.addEventListener("toggle",e=>{
  if (!e.target.isConnected) return;
  if (e.target.id==="custom-selection") customOpen=e.target.open;
  if (e.target.id==="batch-list") listOpen=e.target.open;
},true);
document.addEventListener("click",event=>{
  const button=event.target.closest("button");
  if (!button || button.disabled) return;
  const d=button.dataset;
  if(restoring)return;
  if (d.page) {if(d.page==="bench")viewedBatch="";changePage(d.page);}
  else if(d.latest)goLatest(d.latest);
  else if(d.decision)decide(button,d.decision);
  else if(d.batchLink){viewedBatch=d.batchLink;changePage("bench");}
  else if("liveBatch" in d){viewedBatch="";changePage("bench");}
  else if (d.openRun) chooseRun(d.openRun);
  else if (d.step || d.point!==undefined || d.log!==undefined) {
    pause(); setPoint(d.step ? adjacent(Number(d.step)) : Number(d.point ?? d.log));
  } else if ("play" in d) playback();
  else if (d.cycle) cycle(Number(d.cycle));
  else if (d.file) openDoc(d.file);
  else if (d.filter) { logFilter=d.filter; pause(); const first=db.events.findIndex(inFilter); if (!inFilter(db.events[cursor]) && first>=0) setPoint(first); else render(); }
  else if (d.suite) chooseSuite(d.suite);
  else if ("resetBatch" in d) resetBatch();
  else if (d.input) openInput(d.input);
  else if ("startBatch" in d) startBatch();
  else if ("stopBatch" in d) stopBatch();
});
document.addEventListener("change",event=>{
  const el=event.target;
  if (el.id==="run-picker") { chooseRun(el.value); return; }
  if (currentJob() || page!=="bench") return;
  if (el.id==="single-case") {caseId=el.value;selected=new Set([caseId]);render();return;}
  if (el.id==="pick-all") selected=new Set(el.checked?benchmark.suites[suite]:[]);
  else if (el.dataset.pick) { if (el.checked) selected.add(el.dataset.pick); else selected.delete(el.dataset.pick); }
  else return;
  render();
});

byId("close-viewer").addEventListener("click",()=>byId("viewer").close());
byId("viewer").addEventListener("click",e=>{
  if(e.target===byId("viewer")) {
    const r=e.target.getBoundingClientRect();
    if (e.clientX<r.left || e.clientX>r.right || e.clientY<r.top || e.clientY>r.bottom) e.target.close();
  }
});
// 运行与批次在同一事务中落盘。只写本次变更的运行，避免重复保存其他任务的图像。
let updates=null, remoteRevision=0;
let disk=null, revision=0, writes=0, storageMessage="", restoring=false, saveEpoch=0;
const changedRuns=new Set(), savedBatches=new Map();
let viewedBatch=new URLSearchParams(options).get("batch") || "";
function storageStatus(text) {
  storageMessage=text;
  const el=byId("storage-status");
  if(el) el.textContent=text;
}
function showReady() {storageStatus(writes?"正在保存…":"已保存在此浏览器");}
function restoreAddress() {
  const url=new URL(location.href);
  const params=url.hash.startsWith("#view?")?new URLSearchParams(url.hash.slice(6)):url.searchParams;
  const id=params.get("run");
  unresolvedRun=id;missingRequested=!!id&&!records.has(id);
  db=records.get(id)||records.get(archive.run);
  const at=params.get("at");
  cursor=at!==null && /^\d+$/.test(at) && Number(at)<db.events.length?Number(at):db.defaultAt;
  if(db.local && params.get("follow")==="latest") cursor=db.defaultAt;
  viewedBatch=params.get("batch")||"";
}
async function loadLocal() {
  const {rows,saved}=await new Promise((resolve,reject)=>{
    const tx=disk.transaction(["runs","state"]);
    const runs=tx.objectStore("runs").getAll(), state=tx.objectStore("state").get("workspace");
    tx.onabort=()=>reject(tx.error);
    tx.oncomplete=()=>resolve({rows:runs.result,saved:state.result});
  });
  for(const r of rows)await recheckLegacyHandoffs(r);
  for(const [id,r] of records)if(r.local)records.delete(id);
  for(const r of rows)records.set(r.run,r);
  savedBatches.clear();changedRuns.clear();positions.clear();
  if(saved){
    revision=saved.revision;batch=saved.batch;scopeMode=saved.scopeMode;suite=saved.suite;
    caseId=saved.caseId;selected=new Set(saved.selected);
    for(const old of saved.history)savedBatches.set(old.id,old);
  }
  restoreAddress();
}
async function bootStorage() {
  if(!globalThis.indexedDB){storageStatus("本浏览器未提供本地存储，当前仅临时保存");restoreLaunchSource();render();return;}
  restoring=true;byId("main").innerHTML='<p class="empty-note" role="status">正在读取本地运行记录…</p>';
  try {
    disk=await new Promise((resolve,reject)=>{
      const req=indexedDB.open("shader-deep-workbench-v1:"+location.pathname,1);
      req.onupgradeneeded=()=>{req.result.createObjectStore("runs",{keyPath:"run"});req.result.createObjectStore("state");};
      req.onsuccess=()=>resolve(req.result);req.onerror=()=>reject(req.error);
    });
    await loadLocal();showReady();
    if(typeof BroadcastChannel==="function"){
      updates=new BroadcastChannel("shader-deep-workbench:"+location.pathname);
      updates.onmessage=e=>{remoteRevision=Math.max(remoteRevision,e.data);if(disk && !writes && !restoring && remoteRevision>revision)void recoverConflict();};
    }
  } catch {disk?.close();disk=null;storageStatus("本地存储不可用，关闭或刷新将丢失本页新增记录");}
  restoring=false;restoreLaunchSource();render();scheduleAutomaticStage();
}
async function recoverConflict() {
  if(restoring)return;
  restoring=true;saveEpoch++;writes=0;clearTimeout(workTimer);
  let loaded=false;
  try {await loadLocal();loaded=true;storageStatus("已保存在此浏览器 · 已同步其他页面");}
  catch {storageStatus("未能恢复本地记录，请重新打开工作台");}
  restoring=false;
  if(page==="new")refreshSourceChoices();else render();
  scheduleAutomaticStage();
  if(loaded&&remoteRevision>revision)void recoverConflict();
}
function saveLocal() {
  if(!disk || restoring)return;
  const epoch=saveEpoch, expected=revision++;
  const state={revision:revision,batch,history:[...savedBatches.values()],scopeMode,suite,caseId,selected:[...selected]};
  let tx,conflict=false;
  try {
    tx=disk.transaction(["runs","state"],"readwrite");
    const store=tx.objectStore("state"),check=store.get("workspace");
    check.onsuccess=()=>{if((check.result?.revision||0)!==expected){conflict=true;tx.abort();}};
    for(const id of changedRuns)tx.objectStore("runs").put(records.get(id));
    store.put(state,"workspace");
    changedRuns.clear();writes++;showReady();
    tx.oncomplete=()=>{if(epoch===saveEpoch){writes--;showReady();if(!writes)updates?.postMessage(revision);}};
    tx.onabort=()=>{
      if(epoch!==saveEpoch)return;
      if(conflict){void recoverConflict();return;}
      saveEpoch++;writes=0;disk?.close();disk=null;storageStatus("本地保存失败。当前改动仅在本页保留");render();
    };
  } catch {tx?.abort();disk?.close();disk=null;storageStatus("本地保存失败。当前改动仅在本页保留");}
}

function batchForRun(run) {
  const id=records.get(run)?.batchId;
  return id && (batch?.id===id?batch:savedBatches.get(id));
}
function batchName(b) { return `${scopes[b.scope][0]} · ${b.id}`; }
function jobLocation(b,job) { return `${scopes[b.scope][0]} · 第 ${b.jobs.indexOf(job)+1} / ${b.jobs.length} 题`; }
function taskBoard() {
  const jobs=(batch?.jobs||[]).filter(j=>["gate_a","gate_b","blocked"].includes(j.state));
  const rows=jobs.map(j=>`<div class="todo-row"><div>${badge(jobStates[j.state][0],jobStates[j.state][1])} <b>${esc(caseName(j.id))}</b><p>${esc(jobLocation(batch,j))} · ${esc(j.id)}${j.reason?" · "+esc(j.reason):""}</p></div><button class="btn" data-latest="${esc(j.run)}">${j.state==="blocked"?"查看受阻原因":j.state==="gate_a"?"查看方案与标准":"处理候选结果"} →</button></div>`).join("");
  return `<section class="panel todo-board" aria-label="待处理看板"><div class="spread"><h2>待处理</h2><span class="tiny">等待确认 ${jobs.filter(j=>j.state!=="blocked").length} · 受阻 ${jobs.filter(j=>j.state==="blocked").length}</span></div>${rows||'<p class="tiny">当前没有需要处理的测试任务。</p>'}</section>`;
}
function decisionPanel(job,origin) {
  const b=batchForRun(job.run), rec=records.get(job.run), state=job.state;
  const attr=`data-job="${esc(job.run)}" data-version="${rec.defaultAt}"`;
  const btn=(action,label,primary=false)=>`<button type="button" class="btn ${primary?"primary":"secondary"}" ${attr} data-decision="${action}">${label}</button>`;
  const guide=rec.reviewGuide||{}, checks=guide.must_have_checks||[], input=rec.documents.caseInput.body;
  const titles={gate_a:"确认本题方案与标准",gate_b:"处理本题结果",blocked:"本题已受阻",observe:"正在模拟观察与规划",generate:"正在模拟生成与评审"};
  let body="",buttons="";
  if(state==="gate_a") {
    body=`<div class="gate-materials"><section><h3>演示执行方案</h3><p>以 ${input.width} × ${input.height} 画布，在 ${input.eval_times.map(esc).join(" / ")} 秒生成并评审。</p><p>${esc(input.generation_prompt)}</p></section><section><h3>题单预设评审标准</h3><ul>${checks.map(c=>`<li>${esc(c)}</li>`).join("")}</ul></section></div>`;
    buttons=btn("confirm","确认方案，继续生成 →",true);
  } else if(state==="gate_b") {
    body='<p>本次模拟没有生成候选图和评审报告。可以演练接收、修订或归档，视觉结论保留为「未评测」。</p>';
    buttons=btn("accept","模拟接收",true)+btn("revise","模拟修订")+btn("archive","归档此题");
  } else if(state==="blocked") {
    body=`<p>记录的原因：${esc(job.reason)}</p>`;buttons=btn("resume","解除受阻，返回确认",true);
  } else body='<p>完成后会自动停在下一处人工确认。</p>';
  const block=["gate_a","gate_b"].includes(state)?`<details class="block-reason"><summary>登记受阻</summary><form data-block-form ${attr}><label for="block-note">受阻原因</label><input id="block-note" name="reason" required maxlength="500" placeholder="例如：需要补充一帧参考图"><button class="btn" type="submit">记录并暂停此题</button></form></details>`:"";
  const link=origin==="bench"?`<button class="text-button" data-latest="${job.run}">查看本题运行记录 ↗</button>`:`<button class="text-button" data-batch-link="${b.id}">返回所属批次 ↗</button>`;
  return `<section class="panel gate-card"><small>${esc(jobLocation(b,job))} · ${esc(job.id)} · 模拟</small><h2 id="decision-focus" tabindex="-1">${esc(titles[state])}</h2>${body}<div class="controls">${buttons}${link}</div>${block}</section>`;
}
function recordContext() {
  const b=batchForRun(db.run);if(!b)return "";
  const job=b.jobs.find(j=>j.run===db.run);
  if(job===currentJob() && cursor===db.defaultAt)return decisionPanel(job,"run");
  const live=job===currentJob()?`<button class="text-button" data-latest="${job.run}">前往当前处理点 →</button>`:"";
  return `<div class="record-origin"><span>${esc(jobLocation(b,job))} · ${esc(job.id)} · ${cursor===db.defaultAt?esc(jobStates[job.state][0]):"历史节点 · 只读"}</span>${live}<button class="text-button" data-batch-link="${b.id}">返回所属批次 ↗</button></div>`;
}
function goLatest(id) {
  if(!records.has(id))return;
  chooseRun(id,true); byId("decision-focus")?.focus();
}
function decide(el,action,reason="") {
  const job=currentJob(), r=records.get(el.dataset.job);
  if(restoring || !job || job.run!==el.dataset.job || r.defaultAt!==Number(el.dataset.version) ||
    (page==="run" && (db!==r || cursor!==r.defaultAt)) || (page==="bench"&&viewedBatch&&viewedBatch!==batch.id))return;
  const state=job.state;
  if(action==="block" && ["gate_a","gate_b"].includes(state)&&reason.trim()) {
    job.reason=reason.trim();job.resumeAt=state;setJobState(job,"blocked",job.reason);
  } else if(action==="resume" && state==="blocked") {
    const target=job.resumeAt;delete job.reason;delete job.resumeAt;setJobState(job,target,"已解除受阻，返回原确认点。");
  } else if(action==="revise" && state==="gate_b") setJobState(job,"generate","人工选择模拟修订，沿用本题输入并重新评审。");
  else if((action==="confirm"&&state==="gate_a") || (["accept","archive"].includes(action)&&state==="gate_b")) {
    advanceBatch(action==="archive"); focusDecision();return;
  } else return;
  batchChanged(jobStates[job.state][0]);focusDecision();
}
function focusDecision(){(byId("decision-focus")||document.querySelector(".record-origin button, [data-reset-batch]"))?.focus();}

document.addEventListener("submit",e=>{
  if(!e.target.hasAttribute("data-block-form"))return;
  e.preventDefault();const input=e.target.elements.reason;
  if(!input.value.trim()){input.setCustomValidity("请填写受阻原因");input.reportValidity();input.oninput=()=>input.setCustomValidity("");return;}
  decide(e.target,"block",input.value);
});
let launchTarget=Object.hasOwn(targets,options.get("target")) ? options.get("target") : "workflow";
const drafts=new Map(), library=new Map();
let serial=0;
const pageKey=globalThis.crypto?.randomUUID?.().slice(0,8) || Date.now().toString(36);
const packageSchemas={observation:"scene_observations_v1",planning:"scene_planning_v1"};
for (const r of records.values()) {
  if (r.kind!=="workflow") continue;
  const add=(key,a)=>{const id=r.run+"/"+key;library.set(id,{...a,id,run:r.run,display:r.title+" · "+a.label+" · "+r.run});};
  add("reference",{type:"png",role:"reference",label:"参考图",path:r.documents.reference.path,body:r.documents.reference.body,width:r.width,height:r.height});
  for (const c of Object.values(r.candidates)) {
    const doc=r.documents[c.prefix+"preview"];
    add(c.prefix+"preview",{type:"png",role:"rendered",label:`第 ${c.round} 轮 ${c.native}`,path:doc.path,body:doc.body,width:r.width,height:r.height});
  }
  for (const [type,pkg] of Object.entries(r.packages)) add(type,{...pkg,type,label:type==="planning"?"规划包":"观察包",width:r.width,height:r.height});
}
function launchDraft() {
  if (!drafts.has(launchTarget)) drafts.set(launchTarget,{values:{mode:"png"},materials:{},textFiles:{},reads:{},errors:{},details:false,message:""});
  return drafts.get(launchTarget);
}
function planningMode(d) { return launchTarget==="generation" && d.values.mode==="planning"; }
function runConditions(target,d) {
  const dims=target==="render" || target==="planning" || target==="generation";
  return [
    ...(dims?[["width","宽度","px",1,null,1],["height","高度","px",1,null,1]]:[]),
    ...(["workflow","planning","generation","render"].includes(target)?[["time","渲染时刻","秒",null,null,"any"]]:[]),
    ...(target==="workflow"?[["max_rounds","大轮上限","轮",1,5,1]]:[]),
    ...(target==="generation"?[["max_attempts","渲染尝试上限","次",1,null,1]]:[]),
    ...(target!=="render"?[["max_model_calls","模型调用上限","次",1,null,1]]:[])
  ];
}
function targetMenu() {
  return `<aside class="panel target-menu"><div class="panel-head"><h2>选择执行单元</h2></div>${["工作流","Agent","程序模块"].map(family=>
    `<div class="target-group"><h3>${family}</h3>${Object.entries(targets).filter(([,t])=>t.family===family).map(([key,t])=>
      `<button type="button" data-target="${key}" aria-pressed="${launchTarget===key}"><span>${t.label}</span><span class="target-sel" aria-hidden="true"></span></button>`).join("")}</div>`).join("")}</aside>`;
}
function txtField(key,label,placeholder,extra="") {
  const v=launchDraft().values[key] || "";
  return `<div class="form-field"><label for="f-${key}">${label}</label><input type="text" id="f-${key}" data-value="${key}" value="${esc(v)}" placeholder="${esc(placeholder)}" ${extra}></div>`;
}
function areaField(key,label,placeholder,rows,required=true) {
  const d=launchDraft(), v=d.values[key] || "";
  const spec={task:["JSON",".json,application/json"],code:["GLSL",".glsl,.frag,.fs,.txt"]}[key];
  const upload=spec?`<label class="text-file file-picker">导入 ${spec[0]}<input type="file" data-text-file="${key}" aria-label="导入${label}" accept="${spec[1]}"></label>`:"";
  return `<div class="form-field"><div class="field-title"><label for="f-${key}">${label}</label>${upload}</div><textarea id="f-${key}" data-value="${key}" rows="${rows}" placeholder="${esc(placeholder)}" ${required?"required":""} ${key==="request"?'maxlength="8000"':'class="mono" spellcheck="false"'}>${esc(v)}</textarea>${d.textFiles[key]?`<small class="muted">${esc(d.textFiles[key])}</small>`:""}${d.errors[key]?`<p class="form-error" role="alert">${esc(d.errors[key])}</p>`:""}</div>`;
}
function materialField(key,label,type) {
  const d=launchDraft(), current=d.materials[key];
  const png=type==="png", group=key==="rendered"?"rendered":"reference";
  const entries=[...library.values()].filter(a=>a.type===type && (!png||a.role===group));
  const history=entries.map(a=>`<option value="${esc(a.id)}" ${current?.id===a.id?"selected":""}>${esc(a.display)}</option>`).join("");
  const local=current && !current.id ? `<option value="local" selected>本地 · ${esc(current.label)}</option>` : "";
  const note=current ? `${esc(current.label)} · ${png ? `${current.width} × ${current.height} px` : esc(current.schema)}` :
    png?"可使用历史图像，或选择本机 PNG（12 MB 以内，每边最多 4096 px）。":"选择已发布的报告目录，目录内含 manifest.json。";
  return `<div class="form-field material"><label for="asset-${key}">${label}</label><div class="material-row"><select id="asset-${key}" data-material="${key}"><option value="">选择历史${png?"图像":"报告包"}…</option>${history}${local}</select><label class="btn file-picker">${png?"选择 PNG":"选择目录"}<input type="file" aria-label="上传${label}" data-upload="${key}" ${png?'accept="image/png,.png"':'webkitdirectory multiple'}></label></div>
    <div class="material-info">${current?.body?`<img src="${current.body}" alt="">`:""}<span>${d.reads[key]?"正在读取文件…":note}</span></div>${d.errors[key]?`<p class="form-error" role="alert">${esc(d.errors[key])}</p>`:""}</div>`;
}
function sketchField(d) {
  const list=d.materials.planning?.sketches || [], chosen=list.find(s=>s.id===d.values.sketch);
  return `<div class="form-field"><label for="f-sketch">整图方案 S</label><select id="f-sketch" data-value="sketch" required><option value="">选择规划包内的方案…</option>${list.map(s=>`<option value="${esc(s.id)}" ${chosen===s?"selected":""}>${esc(s.id+" · "+s.name)}</option>`).join("")}</select></div>`+
    (chosen?.alternatives?`<div class="form-field"><label for="f-alternative">方案备选</label><select id="f-alternative" data-value="alternative"><option value="">默认组合</option>${Array.from({length:chosen.alternatives},(_,n)=>`<option value="${n}" ${String(n)===d.values.alternative?"selected":""}>备选 ${n+1} · index ${n}</option>`).join("")}</select></div>`:"");
}
function moduleFields(d) {
  const ref=()=>materialField("reference","参考 PNG","png");
  const request=()=>areaField("request", launchTarget==="analysis"?"观察要求":launchTarget==="planning"?"规划要求":"生成要求","写下这次要观察或实现的内容",3);
  if (launchTarget==="workflow" || launchTarget==="analysis") return ref()+request();
  if (launchTarget==="planning") return materialField("observation","上游观察包","observation")+request();
  if (launchTarget==="generation") {
    const mode=`<div class="form-field"><label for="f-mode">生成来源</label><select id="f-mode" data-value="mode"><option value="png">从参考图和文字生成</option><option value="planning" ${planningMode(d)?"selected":""}>从规划包和选定方案生成</option></select></div>`;
    return mode+(planningMode(d)?materialField("planning","上游规划包","planning")+sketchField(d):ref()+request());
  }
  if (launchTarget==="review") return ref()+materialField("rendered","待评审的渲染 PNG","png")+areaField("task","评审任务 JSON","粘贴 ReviewRequest，或用上方示例填入可编辑的评审任务",6);
  return areaField("code","GLSL 源码","粘贴包含 mainImage 的单 Pass 着色器源码",7)+areaField("uniforms","外置参数 JSON（可选）",'{"uRadius": 0.35}',2,false);
}
function defaultHint(key,d) {
  const pkg=planningMode(d)?d.materials.planning:d.materials.observation;
  if (key==="width" || key==="height") {
    if (launchTarget==="render" || (launchTarget==="generation"&&!planningMode(d))) return "512";
    return String(pkg?.conditions?.[key] ?? pkg?.[key] ?? "沿用输入");
  }
  if (key==="time") return String(planningMode(d)?pkg?.conditions?.time ?? "沿用规划":0);
  return ({max_rounds:"4",max_attempts:"3"})[key] || "沿用模块配置";
}
function conditionsPanel(d) {
  const rows=runConditions(launchTarget,d);
  return `<details id="launch-options" class="options-panel" ${d.details?"open":""}><summary>运行参数 <span>${rows.map(r=>r[1]).join("、")}</span></summary><div class="number-grid">${rows.map(([key,label,unit,min,max,step])=>`<div class="form-field"><label for="f-${key}">${label}（${unit}）</label><input id="f-${key}" data-value="${key}" type="number" ${min!==null?`min="${min}"`:""} ${max!==null?`max="${max}"`:""} step="${step}" placeholder="${esc(defaultHint(key,d))}" value="${esc(d.values[key]??"")}"></div>`).join("")}</div></details>`;
}
function launchScreen() {
  const t=targets[launchTarget], d=launchDraft();
  return `<div class="hero"><div><div class="crumb"><strong>运行配置</strong><span>/</span><span>本地草稿</span></div><h1>新建运行</h1></div></div><div class="launch-layout">${targetMenu()}<form id="launch-form" class="panel launch-form"><div class="spread"><div><div class="smallcap">${t.entry}</div><h2>${t.label}</h2></div><button class="btn" type="button" data-example ${d.source?"hidden":""}>填入示例</button></div>
    <div class="contract-line"><div><small>输入</small><span>${t.from}</span></div><i aria-hidden="true">→</i><div><small>预期输出</small><span>${t.to}</span></div></div>
    ${sourceChoice(d)}${txtField("name","运行名称（可选）","例如：复核玻璃高光",'maxlength="100"')}${d.source?connectedFields(d):moduleFields(d)}${conditionsPanel(d)}
    <p id="launch-error" class="form-error" role="alert" ${d.message?"":"hidden"}>${esc(d.message)}</p><div class="submit-row"><p>提交后可在运行观察中核对输入。本地存储状态显示在页首。</p><button class="btn primary" type="submit" ${Object.keys(d.reads).length?"disabled":""}>创建模拟运行 →</button></div></form></div>`;
}
function applyMaterial(d,key,value) {
  if (value) d.materials[key]=value; else delete d.materials[key];
  if (key==="planning") {d.values.sketch=value?.sketches?.length===1?value.sketches[0].id:""; d.values.alternative="";}
  delete d.reads[key]; delete d.errors[key]; d.message="";
}
function fillExample() {
  const d=launchDraft();
  for (const key of ["task","code"]) {delete d.reads[key];delete d.errors[key];delete d.textFiles[key];}
  const item=key=>library.get(archive.run+"/"+key);
  if (["workflow","analysis","review"].includes(launchTarget) || (launchTarget==="generation"&&!planningMode(d))) applyMaterial(d,"reference",item("reference"));
  if (launchTarget==="planning") applyMaterial(d,"observation",item("observation"));
  if (planningMode(d)) applyMaterial(d,"planning",item("planning"));
  if (launchTarget==="review") {
    applyMaterial(d,"rendered",item("candidate1-preview"));
    d.values.task=JSON.stringify(archive.documents.frozen.body.request,null,2);
  } else if (launchTarget==="render") {
    d.values.code=archive.documents["candidate1-code"].body;
    d.values.width=String(archive.width); d.values.height=String(archive.height); d.values.time="0";d.values.uniforms="{}";
  } else if (!planningMode(d)) {
    d.values.request=launchTarget==="analysis"?"观察粉色球体的高光位置、底缘与投影。":archive.documents.request.body.request;
  }
  d.message=""; render();say("已填入当前执行单元的示例输入");
}
function readFile(file,mode) {
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();reader.onload=()=>resolve(reader.result);reader.onerror=()=>reject(new Error("文件读取失败，请重新选择。"));
    if (mode==="url") reader.readAsDataURL(file); else reader.readAsText(file);
  });
}
async function pngMaterial(file) {
  if (file.size>12*1024*1024) throw new Error("请选择不超过 12 MB 的 PNG。");
  const encoded=await readFile(file,"url"), payload=String(encoded).split(",")[1] || "";
  const bytes=Uint8Array.from(atob(payload.slice(0,44)),ch=>ch.charCodeAt(0));
  if (bytes.length<24 || ![137,80,78,71,13,10,26,10,0,0,0,13,73,72,68,82].every((v,i)=>bytes[i]===v)) throw new Error("文件内容不是有效的 PNG。");
  const header=new DataView(bytes.buffer), width=header.getUint32(16), height=header.getUint32(20);
  if (!width||!height||Math.max(width,height)>4096) throw new Error("PNG 的每条边需要在 1 至 4096 像素之间。");
  const body="data:image/png;base64,"+payload;
  const image=new Image();image.src=body;
  if (typeof image.decode==="function") {
    try {await image.decode();} catch {throw new Error("PNG 无法解码，请重新选择图像。");}
  }
  return {type:"png",label:file.name,path:file.name,width,height,body};
}
function parseObject(text,label) {
  let obj;
  try {obj=JSON.parse(text);} catch {throw new Error(label+" 的 JSON 语法有误。");}
  if (!obj || typeof obj!=="object" || Array.isArray(obj)) throw new Error(label+" 需要是 JSON 对象。");
  return obj;
}
async function packageMaterial(files,type) {
  const entries=new Map(files.map(file=>[file.webkitRelativePath.split("/").slice(1).join("/"),file]));
  const prefix=entries.has("manifest.json")?"":"report/";
  const label=files[0].webkitRelativePath.split("/")[0]+(prefix?"/report":"");
  return readPackageEntries(entries,prefix,label,type);
}
async function readPackageEntries(entries,prefix,label,type){
  const manifest=entries.get(prefix+"manifest.json");
  if (!manifest) throw new Error("所选目录缺少已发布报告的 manifest.json。");
  const meta=parseObject(await readFile(manifest),"清单");
  if (meta.schema_version!==packageSchemas[type]) throw new Error("当前模块需要 "+packageSchemas[type]+" 报告包。");
  const names=type==="observation"?["reference.png","elements.json","features.json","relations.json"]:["sketches.json","mechanisms.json","generation_constraints.json"];
  const missing=names.find(name=>!entries.has(prefix+name));if (missing) throw new Error("报告包缺少 "+missing+"。");
  const namesInPackage=[...entries.keys()].filter(k=>k.startsWith(prefix));
  const pack={type,label,path:label,schema:meta.schema_version,manifest:meta,files:namesInPackage.map(k=>k.slice(prefix.length)),localFiles:namesInPackage.map(k=>entries.get(k))};
  if (type==="planning") {
    let sketches;
    try {sketches=JSON.parse(await readFile(entries.get(prefix+"sketches.json")));} catch {throw new Error("规划包的 sketches.json 无法读取。");}
    if (!Array.isArray(sketches) || !sketches.length || !sketches.every(s=>typeof s?.id==="string" && s.id.trim() && typeof s.name==="string")) throw new Error("规划包缺少可选择的整图方案。");
    pack.sketches=sketches.map(s=>({id:s.id,name:s.name,alternatives:Array.isArray(s.alternatives)?s.alternatives.length:0}));
    pack.conditions=parseObject(await readFile(entries.get(prefix+"generation_constraints.json")),"生成约束");
    const c=pack.conditions;
    if (![c.width,c.height].every(n=>Number.isInteger(n)&&n>0)||!Number.isFinite(c.time)) throw new Error("规划包需要有效的画布宽高和固定渲染时刻。");
  } else {
    const header=await entries.get(prefix+"reference.png").slice(0,24).arrayBuffer();
    if (header.byteLength<24 || new DataView(header).getUint32(0)!==0x89504e47) throw new Error("观察包内的 reference.png 无法读取。");
    const view=new DataView(header);pack.width=view.getUint32(16);pack.height=view.getUint32(20);
  }
  return checkBundle(pack,entries,prefix);
}
async function importText(el) {
  const file=el.files[0];if (!file) return;
  const d=launchDraft(),key=el.dataset.textFile,ticket={};d.reads[key]=ticket;d.values[key]="";delete d.textFiles[key];render();
  try {
    const text=await readFile(file);
    if (d.reads[key]!==ticket) return;
    d.values[key]=text;d.textFiles[key]=file.name;delete d.errors[key];d.message="";
  } catch (error) {
    if (d.reads[key]!==ticket) return;
    d.errors[key]=error.message;
  }
  delete d.reads[key];if (page==="new"&&d===launchDraft()) render();
}
async function importMaterial(el) {
  const key=el.dataset.upload, files=Array.from(el.files);
  if (!files.length) return;
  const d=launchDraft(),ticket={};
  applyMaterial(d,key,null); d.reads[key]=ticket; render();
  try {
    const value=Object.hasOwn(packageSchemas,key)?await packageMaterial(files,key):await pngMaterial(files[0]);
    if (d.reads[key]!==ticket) return;
    applyMaterial(d,key,value);
  } catch(error) {
    if (d.reads[key]!==ticket) return;
    delete d.reads[key];d.errors[key]=error.message;
  }
  if (page==="new" && d===launchDraft()) render();
}
function reviewTask(text) {
  const req=parseObject(text,"评审任务");
  if (!["scene","local"].includes(req.scope) || ![req.target,req.requirements].every(x=>typeof x==="string"&&x.trim())) throw new Error("评审任务需要 scope、target 和 requirements。");
  const dims=Array.isArray(req.dimensions)?req.dimensions:[];
  if (!["content","layout","shape","color","surface","relations"].every(id=>dims.some(d=>d?.id===id)) || dims.length!==6 ||
      !dims.some(d=>Array.isArray(d.required_checks)&&d.required_checks.some(c=>typeof c==="string"&&c.trim()))) throw new Error("评审任务需要六个维度，并至少包含一项必查内容。");
  if (req.scope==="local" && !["feature","element"].includes(req.target_kind)) throw new Error("局部评审需要 feature 或 element 类型的 target_kind。");
  return req;
}
function prepareLaunch(d) {
  const t=targets[launchTarget], vals=d.values, docs={}, args={};
  const offer=d.source?offerById(d.source):historicalMaterialOffer(launchTarget,d.materials,planningMode(d));
  if(d.source && (!offer || offer.version!==d.sourceVersion || !supports(offer,launchTarget)))throw new Error("上游版本不可用，请重新选择产物。");
  const field=(key,title,kind,body,path)=>{docs[key]={title,kind,path,body};};
  const needed={workflow:["reference"],analysis:["reference"],planning:["observation"],generation:planningMode(d)?["planning"]:["reference"],review:["reference","rendered"],render:[]}[launchTarget];
  for (const key of needed) {
    const a=d.materials[key], title=({reference:"参考 PNG",rendered:"待评审的渲染 PNG",observation:"上游观察包",planning:"上游规划包"})[key];
    if (!a) throw new Error("请先选择"+title+"。");
    const origin={path:a.path,...(a.run?{run:a.run}:{})};
    if(offer && (d.boundKeys?.includes(key) || primarySourceField(launchTarget,planningMode(d))===key)){origin.producer=offer.producer;origin.output=offer.id;}
    args[key]=origin;
    if (a.type==="png") docs[key==="rendered"?"renderedInput":key]={title,path:a.path,kind:"PNG",body:a.body,width:a.width,height:a.height};
    else field(key,title,"JSON",{...origin,schema_version:a.schema,...(a.manifest?{manifest:a.manifest}:{}),...(a.sketches?{sketches:a.sketches}:{}),...(a.files?{files:a.files}:{})},a.path+"/manifest.json");
  }
  if (planningMode(d)) {
    const s=d.materials.planning.sketches.find(s=>s.id===vals.sketch);
    if (!s) throw new Error("请从当前规划包选择整图方案 S。");
    args.sketch_id=s.id;
    if (vals.alternative!==undefined && vals.alternative!=="") {
      const i=Number(vals.alternative);if (!Number.isInteger(i)||i<0||i>=s.alternatives) throw new Error("请选择当前方案内的有效备选。");
      args.alternative_index=i;
    }
  } else if (["workflow","analysis","planning","generation"].includes(launchTarget)) {
    const request=(vals.request||"").trim();if (!request) throw new Error("请填写本次运行的文字要求。");
    args.request=request;field("request","文字要求","TEXT",request,"本次输入");
  }
  if (launchTarget==="review") {
    args.task=reviewTask(vals.task||"");field("reviewTask","评审任务","JSON",args.task,d.textFiles.task || "task.json");
  }
  if (launchTarget==="render") {
    if (!(vals.code||"").trim()) throw new Error("请填写 GLSL 源码。");
    args.glsl_code=d.textFiles.code || "source.glsl";field("shaderSource","输入着色器","GLSL",vals.code,args.glsl_code);
    if ((vals.uniforms||"").trim()) {
      args.uniforms=parseObject(vals.uniforms,"外置参数");
      const validFloat=n=>Number.isFinite(n)&&Math.abs(n)<=3.4028234663852886e38;
      for (const [name,v] of Object.entries(args.uniforms)) {
        if (!/^[A-Za-z_][A-Za-z_0-9]*$/.test(name)||name.startsWith("gl_")||name.includes("__")||["iTime","iResolution"].includes(name)) throw new Error("参数名 "+name+" 不是可用的外置 uniform。");
        if (!(validFloat(v)||(Array.isArray(v)&&[2,3,4].includes(v.length)&&v.every(validFloat)))) throw new Error("外置参数需要 float32 标量或 2 至 4 个分量的向量。");
      }
    }
  }
  for (const [key,,unit,min,max,step] of runConditions(launchTarget,d)) {
    if (vals[key]===undefined || vals[key]==="") continue;
    const n=Number(vals[key]);
    if (!Number.isFinite(n)||(step===1&&!Number.isInteger(n))||(min!==null&&n<min)||(max!==null&&n>max)) throw new Error("请核对运行参数 "+key+"（"+unit+"）。");
    args[key]=n;
  }
  if (launchTarget==="render") {args.width??=512;args.height??=512;args.time??=0;}
  const upstream=offer?originSnapshot(offer,launchTarget,args.task):null;
  field("configuration","运行配置","JSON",{target:launchTarget,entry:t.entry,arguments:args,...(upstream?{upstream}:{})},"本页配置快照");
  const plan=planningMode(d);
  const pkg=plan?d.materials.planning.conditions:d.materials.observation;
  const dims=plan||launchTarget==="planning" ? (pkg || {}) : ["render","generation"].includes(launchTarget) ? {width:512,height:512} : (d.materials.reference || {});
  return {documents:docs,upstream, title:(vals.name||"").trim() || t.label+" · "+(d.materials[needed[0]]?.label || "自定义输入"),target:launchTarget,
    attachments:Object.fromEntries(needed.map(key=>[key,d.materials[key]])),width:args.width??dims.width,height:args.height??dims.height,
    frame:args.time??(plan?pkg?.time:["workflow","generation","planning","render"].includes(launchTarget)?0:undefined)};
}
function localEvent(record,status,description,tone="plain",state="configured") {
  const index=record.events.length;
  record.events.push({time:new Date().toISOString(),event:"local_state",label:status,phase:state,round:null,simulation:true});
  record.stages.push({index,title:status,status,tone,blurb:description,inputs:Object.keys(record.documents),outputs:[],pending:"真实执行接入后，产物会出现在这里。"});
  changedRuns.add(record.run);record.defaultAt=index;record.outcome=status;positions.delete(record.run);
  if (record===db && cursor===index-1) cursor=index;
}
function localRecord(fields,kind) {
  const run=(kind==="batch"?"batch-":"draft-")+pageKey+"-"+String(++serial).padStart(3,"0");
  const record={...fields,run,kind,local:true,events:[],stages:[],candidates:{},defaultAt:0};
  records.set(run,record);return record;
}
function submitLaunch(event) {
  event.preventDefault();
  const d=launchDraft();if (Object.keys(d.reads).length) return;
  try {
    const rec=localRecord(prepareLaunch(d),"draft");
    localEvent(rec,"已登记输入","保存本次选择的执行单元和输入。","done","configured");
    localEvent(rec,"待接执行器",`已建立 ${targets[rec.target].label} 的模拟运行。可核对材料和参数，再从选择框切换到其他运行。`,"wait","awaiting_executor");
    saveLocal();chooseRun(rec.run);
  } catch(error) {
    d.message=error.message;const hint=byId("launch-error");hint.hidden=false;hint.textContent=d.message;
  }
}
document.addEventListener("submit",e=>{if(e.target.id==="launch-form") submitLaunch(e);});
document.addEventListener("toggle",e=>{if (e.target.id==="launch-options" && e.target.isConnected) launchDraft().details=e.target.open;},true);
document.addEventListener("input",e=>{
  const key=e.target.dataset.value;if (!key || page!=="new") return;
  launchDraft().values[key]=e.target.value;
  if (e.target.tagName==="TEXTAREA") {
    const d=launchDraft();delete d.reads[key];delete d.errors[key];
    byId("launch-form").querySelector('button[type="submit"]').disabled=Object.keys(d.reads).length>0;
  }
});
document.addEventListener("change",e=>{
  if (page!=="new") return;
  const el=e.target,d=launchDraft();
  if (el.dataset.upload) {void importMaterial(el);return;}
  if (el.dataset.textFile) {void importText(el);return;}
  if (el.dataset.material) {
    if (el.value!=="local") applyMaterial(d,el.dataset.material,library.get(el.value));
    render();return;
  }
  if (el.dataset.value) {
    d.values[el.dataset.value]=el.value;
    if (el.dataset.value==="sketch") d.values.alternative="";
    if (["mode","sketch"].includes(el.dataset.value)) render();
  }
});
document.addEventListener("click",e=>{
  const btn=e.target.closest("button");if (!btn || btn.disabled || page!=="new") return;
  if (btn.dataset.target) {launchTarget=btn.dataset.target;addressUpdate();render();}
  else if ("example" in btn.dataset) fillExample();
});

const transfers={observation:["planning"],planning:["generation"],candidate:["render","review"],shader:["render"],image:["review"]};
const transferNames={observation:"观察包",planning:"规划包",candidate:"候选 GLSL 与 PNG",shader:"候选 GLSL",image:"渲染 PNG"};
const consumers={planning:"进入规划",generation:"选择方案并生成",render:"调整条件并渲染",review:"进入独立评审"};
function offeredOutputs(){
  const offers=[];
  for(const r of records.values()){
    if(r.kind==="workflow"){
      const reference=library.get(r.run+"/reference"),request=r.documents.request.body.request;
      for(const [kind,pkg] of Object.entries(r.packages)){
        const producer=pkg.path.split("/")[1];
        offers.push({id:r.run+"/"+kind,kind,producer,root:r.run,available:r.events.findIndex(e=>e[kind]===pkg.path),label:r.title+" · "+transferNames[kind],
          path:pkg.path,version:pkg.identity,pack:library.get(r.run+"/"+kind),reference,request});
      }
      for(const [candidate,c] of Object.entries(r.candidates)){
        const code=r.documents[c.prefix+"code"],preview=library.get(r.run+"/"+c.prefix+"preview");
        offers.push({id:r.run+"/"+candidate,kind:"candidate",producer:c.producer,root:r.run,candidate,available:r.events.findIndex(e=>e.candidate===candidate),
          label:r.title+` · 第 ${c.round} 轮 ${c.native}`,path:code.path+" + "+preview.path,version:c.codeHash+"/"+c.previewHash,
          reference,request,code,preview,width:preview.width,height:preview.height,time:c.time,criteria:r.documents.frozen.body.request,criteriaPath:c.criteriaPath,criteriaHash:c.criteriaHash});
      }
    } else if(r.kind==="draft"){
      for(const item of r.registeredOutputs||[])if(!item.validationError)offers.push({...item,producer:r.run,root:r.run,label:r.title+" · "+item.label});
    }
  }
  return offers;
}
function offerById(id){return offeredOutputs().find(a=>a.id===id);}
function supports(o,target){return transfers[o.kind]?.includes(target);}
function primarySourceField(target,fromPlan) {
  if(target==="planning")return "observation";
  if(target==="generation" && fromPlan)return "planning";
  if(target==="review")return "rendered";
  return null;
}
function historicalMaterialOffer(target,materials,fromPlan) {
  const key=primarySourceField(target,fromPlan), material=materials?.[key];
  if(!material?.id || !library.has(material.id))return null;
  return offeredOutputs().find(o=>supports(o,target) && (key==="rendered"?o.preview:o.pack)?.id===material.id) || null;
}
function refreshSourceChoices() {
  const current=byId("from-run");
  if(!current)return;
  const template=document.createElement("template");template.innerHTML=sourceChoice(launchDraft());
  const panel=current.closest(".source-choice");
  current.replaceChildren(...template.content.querySelector("select").children);
  for(const selector of [".flow-file",".missing-source"]){
    const previous=panel.querySelector(selector), next=template.content.querySelector(selector);
    if(previous && next){if(previous.open)next.open=true;previous.replaceWith(next);}
    else if(next)panel.append(next);
    else previous?.remove();
  }
}
function sourceChoice(d) {
  if(!Object.hasOwn(consumers,launchTarget))return "";
  const all=offeredOutputs(),compatible=all.filter(a=>supports(a,launchTarget));
  const expected={planning:["analysis"],generation:["planning"],review:["generation","render"],render:["generation"]}[launchTarget];
  const pending=[...records.values()].filter(r=>r.kind==="draft" && expected.includes(r.target) && !compatible.some(a=>a.producer===r.run)).reverse();
  const o=d.source&&compatible.find(a=>a.id===d.source && a.version===d.sourceVersion);
  const options=[["本地任务登记的产物",true],["历史运行的产物",false]].map(([label,local])=>{
    const rows=compatible.filter(a=>!!records.get(a.root)?.local===local);
    return rows.length?`<optgroup label="${label}">${rows.map(a=>`<option value="${esc(a.id)}" ${o?.id===a.id?"selected":""}>${esc(a.label)} · ${esc(a.producer)}</option>`).join("")}</optgroup>`:"";
  }).join("");
  const middle={planning:"选观察包 → 核对规划要求 → 产出整图方案",generation:"选规划包 → 确认方案 S 和可选备选 → 生成候选",render:"选候选 GLSL → 设置尺寸、时刻和参数 → 得到渲染 PNG",review:"选候选 PNG → 核对原图与评审标准 → 生成独立报告"}[launchTarget];
  const link=o?`<p class="flow-file"><span>已绑定</span> ${esc(transferNames[o.kind])} · <code>${esc(o.path)}</code>${o.pack?.status==="partial"?" · 部分完成，请核对缺口":""} · 版本 ${esc(o.version.slice(0,10))}　<button type="button" class="text-button" data-source-record="${esc(o.id)}">查看来源记录 ↗</button></p>`:"";
  const waiting=pending.length?`<details class="missing-source"><summary>还有 ${pending.length} 个上游任务缺少可用产物</summary>${pending.map(r=>{
    const code=launchTarget==="review"&&all.find(a=>a.producer===r.run&&a.kind==="shader");
    return `<div><span>${esc(r.title)} · ${code?"只有 GLSL，评审需要 PNG":"尚未登记所需输出"}</span> ${code?`<button type="button" class="text-button" data-via-render="${esc(code.id)}">先渲染 →</button>`:`<button type="button" class="text-button" data-latest="${esc(r.run)}">打开上游记录 ↗</button>`}</div>`;}).join("")}</details>`:"";
  return `<section class="source-choice"><label for="from-run">从哪个上游任务继续？</label><p class="tiny">${middle}</p><select id="from-run">${d.source&&!o?'<option selected disabled>上游产物不可用</option>':""}<option value="">手动配置输入</option>${options}</select>${link}${waiting}</section>`;
}
function materialFromDoc(doc,role) {
  return doc?{type:"png",role,label:doc.title,path:doc.path,body:doc.body,width:doc.width,height:doc.height}:null;
}
function clearConnection(d){
  if(!d.source)return;
  for(const key of d.boundKeys||[])delete d.materials[key];
  for(const key of ["code","task","uniforms","width","height","time","alternative","sketch"])delete d.values[key];
  d.source="";d.boundKeys=[];d.reads={};d.errors={};d.textFiles={};d.message="";
}
function connectOffer(id,target){
  const o=offerById(id);if(!o || !supports(o,target))return;
  launchTarget=target;const d=launchDraft();clearConnection(d);
  // 完整替换上游相关输入。只有独立的任务名称和预算可以跨选材保留。
  d.source=o.id;d.sourceVersion=o.version;d.materials={};d.boundKeys=[];d.reads={};d.errors={};d.textFiles={};d.message="";
  for(const k of ["width","height","time","uniforms","code","task","alternative","sketch"])delete d.values[k];
  const bind=(key,item)=>{if(item){applyMaterial(d,key,item);d.boundKeys.push(key);}};
  if(target==="planning"){bind("observation",o.pack);d.values.request=o.request||"";}
  if(target==="generation"){d.values.mode="planning";bind("planning",o.pack);d.values.sketch="";}
  if(target==="render"){
    d.values.code=o.code.body;d.textFiles.code=o.code.path.split("/").at(-1);d.values.width=String(o.width);d.values.height=String(o.height);d.values.time=String(o.time??0);
    if(o.uniforms)d.values.uniforms=JSON.stringify(o.uniforms,null,2);
  }
  if(target==="review"){
    bind("reference",o.reference);bind("rendered",o.preview);d.values.task=o.criteria?JSON.stringify(o.criteria,null,2):"";
  }
}
function restoreLaunchSource(){
  const id=options.get("from");if(page!=="new"||!id)return;
  const o=offerById(id);
  if(o&&supports(o,launchTarget))connectOffer(id,launchTarget);
  else {launchDraft().source=id;launchDraft().message="此链接绑定的上游产物不可用，请重新选择。";}
}
function connectedFields(d){
  const o=offerById(d.source);
  if(!o || o.version!==d.sourceVersion)return '<p class="form-error">这份上游产物不可用，请重新选择。</p>';
  if(launchTarget==="planning")return areaField("request","本次规划要求","填写希望规划 Agent 解决的问题",3);
  if(launchTarget==="generation")return sketchField(d)+'<p class="tiny">方案绑定后按规划包的尺寸和时刻生成。可以在运行参数里覆盖。</p>';
  if(launchTarget==="render")return `<details class="options-panel"><summary>查看带入的 GLSL</summary><pre class="code">${esc(o.code.body)}</pre></details>`+areaField("uniforms","外置参数 JSON（可选）","{}",2,false);
  const ref=o.reference?`<div class="bound-images"><figure><img src="${o.reference.body}" alt="上游固定参考图"><figcaption>参考图</figcaption></figure><figure><img src="${o.preview.body}" alt="上游候选渲染图"><figcaption>待评审的候选图</figcaption></figure></div>`:materialField("reference","补充固定参考 PNG","png");
  return ref+(o.criteria?'<p class="tiny">已带入此候选在原运行中绑定的评审任务，可在下面核对或另拟标准。</p>':'<p class="tiny">这份输出没有绑定可复用的评审标准。请填写或导入本次任务 JSON。</p>')+areaField("task","评审任务 JSON","填写或导入本次独立评审使用的标准",5);
}
function originSnapshot(o,target,task) {
  const source={producer:o.producer,container:o.root,output:o.id,path:o.path,version:o.version,kind:o.kind};
  if(o.criteria && target==="review"){
    source.criteria=JSON.stringify(task)===JSON.stringify(o.criteria)?{origin:o.criteriaPath,hash:o.criteriaHash}: {origin:"本次重新配置"};
  }
  return source;
}
function visibleOutputs(r,point) {
  const row=r.events[cursor], all=offeredOutputs();
  if(r.kind==="draft")return all.filter(o=>o.root===r.run && o.available<=cursor);
  if(r.kind==="task")return cursor===r.defaultAt?all.filter(o=>o.producer===r.run):[];
  if(r.kind!=="workflow")return [];
  return all.filter(o=>o.root===r.run && o.available>=0 && o.available<=cursor && (o.candidate?o.candidate===row.candidate:
    o.kind==="planning"?point.outputs.includes("sketches")||r.gates?.a.includes(cursor):point.outputs.includes("elements")));
}
function routesPanel(point) {
  const offers=visibleOutputs(db,point),up=db.upstream;
  const downstream=[...records.values()].filter(r=>r.upstream?.producer===db.run || (r.upstream?.container===db.run && db.kind==="workflow"));
  const parent=db.parent&&records.get(db.parent);
  const gate=db.target==="review" && cursor===db.defaultAt && parent ? parent.gates?.b.find(i=>parent.events[i].review?.includes("/"+db.run+"/")) : undefined;
  const reviewEnd=db.target==="review"?`<p class="tiny">独立评审交付报告。接收、修订或回滚属于工作流的门禁 B。 ${gate!==undefined?`<button class="text-button" data-review-gate="${gate}">查看对应门禁 B ↗</button>`:""}</p>`:"";
  if(!offers.length&&!up&&!downstream.length&&!reviewEnd&&!(db.kind==="draft"&&regTypes[db.target]))return "";
  const line=up?`<div class="flow-origin"><span>本次使用的上游</span> <button class="text-button" data-source-record="${esc(up.output)}">${esc(up.producer)} ↗</button> · ${esc(transferNames[up.kind])}<small>${esc(up.path)}</small></div>`:"";
  const outputs=offers.map(o=>`<div class="flow-row"><div><b>${esc(o.label)}</b><small>${esc(o.producer)} · ${esc(o.path)}</small></div><div class="controls">${transfers[o.kind].map(t=>`<button class="btn" data-transfer="${esc(o.id)}" data-into="${t}">${consumers[t]} →</button>`).join("")}</div></div>`).join("");
  const children=downstream.length?`<details><summary>已创建的下游任务（${downstream.length}）</summary>${downstream.map(r=>`<button class="text-button" data-open-run="${esc(r.run)}">${esc(r.title)} · ${esc(r.run)} ↗</button>`).join("　")}</details>`:"";
  return `<section class="panel flow-panel"><h2>任务衔接</h2>${line}${outputs}${registerUI()}${children}${reviewEnd}</section>`;
}
document.addEventListener("change",e=>{
  if(e.target.id!=="from-run")return;
  if(e.target.value)connectOffer(e.target.value,launchTarget);else clearConnection(launchDraft());
  addressUpdate();render();
});
document.addEventListener("click",e=>{
  const el=e.target.closest("button");if(!el)return;
  if(el.dataset.reviewGate && db.parent){const i=Number(el.dataset.reviewGate);chooseRun(db.parent,true);setPoint(i);}
  if(el.dataset.viaRender){connectOffer(el.dataset.viaRender,"render");changePage("new");}
  if(el.dataset.transfer){const o=visibleOutputs(db,inspectPoint(cursor)).find(x=>x.id===el.dataset.transfer);if(o){connectOffer(o.id,el.dataset.into);changePage("new");}}
  if(el.dataset.sourceRecord){
    const o=offerById(el.dataset.sourceRecord);if(!o)return;
    const target=records.has(o.producer)?o.producer:o.root;
    chooseRun(target,true);if(target===o.root && o.available>=0)setPoint(o.available);
  }
});

const regTypes={analysis:"observation",planning:"planning",generation:"shader",render:"image"};
const obsNames=["manifest.json","elements.json","features.json","relations.json","reference.png"];
async function sha(data){const hash=await crypto.subtle.digest("SHA-256",data);return Array.from(new Uint8Array(hash),b=>b.toString(16).padStart(2,"0")).join("");}
async function contentsHash(files) {
  const chunks=[];
  for(const name of Object.keys(files).sort()){
    const data=files[name],length=new DataView(new ArrayBuffer(8));length.setBigUint64(0,BigInt(data.byteLength));
    chunks.push(new TextEncoder().encode(name+"\0"),length.buffer,data);
  }
  return sha(await new Blob(chunks).arrayBuffer());
}
function checkObservationContent(manifest,obs,reference){
  const fail=(where,why)=>{throw Error(where+"："+why);};
  const list=(value,where)=>Array.isArray(value)?value:fail(where,"需要列表");
  const text=(value,where)=>{if(typeof value!=="string"||!value.trim())fail(where,"需要非空文本");};
  function fields(row,allowed,where){
    if(!row||typeof row!=="object"||Array.isArray(row))fail(where,"需要对象");
    for(const k of Object.keys(row))if(!allowed.includes(k))fail(where,"未知字段 "+k);
  }
  function refs(values,min,where){
    const ids=list(values,where);
    if(ids.length<min||new Set(ids).size!==ids.length)fail(where,"引用数不足或存在重复引用");
    return ids;
  }
  fields(manifest,["schema_version","reference","status","context_notes","open_questions","gaps","reference_measurements"],"manifest.json");
  fields(manifest.reference,["path","sha256"],"reference");
  const measures=list(manifest.reference_measurements===undefined?[]:manifest.reference_measurements,"reference_measurements");
  const ids=new Set(),regions=new Set();
  if(measures.length>12)fail("reference_measurements","测量数量超出观察包合同");
  for(const m of measures){
    fields(m,["id","kind","region","question","image_sha256","mean_rgb","mean_luma"],"reference_measurements");
    text(m.id,"measurement.id");text(m.question,"measurement.question");
    const bounds=["left","top","right","bottom"];
    fields(m.region,bounds,"measurement.region");
    const [left,top,right,bottom]=bounds.map(k=>m.region[k]),regionKey=JSON.stringify([m.kind,left,top,right,bottom]);
    if(![left,top,right,bottom].every(n=>Number.isInteger(n)&&n>=0)||left>=right||top>=bottom||right>reference.width||bottom>reference.height)fail(m.id,"测量区域无效");
    if(ids.has(m.id)||regions.has(regionKey)||m.image_sha256!==manifest.reference.sha256)fail(m.id,"测量标识、区域重复或原图不匹配");
    ids.add(m.id);regions.add(regionKey);
    const channel=value=>{
      if(typeof value==="string" && !/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(value.trim()))return false;
      const n=Number(value);
      return ["number","boolean","string"].includes(typeof value)&&Number.isFinite(n)&&n>=0&&n<=255;
    };
    if(m.kind==="crop" && m.mean_rgb==null && m.mean_luma==null)continue;
    if(m.kind!=="region_stats"||!Array.isArray(m.mean_rgb)||m.mean_rgb.length!==3||!m.mean_rgb.every(channel)||!channel(m.mean_luma))fail(m.id,"测量类型与数值不一致");
  }
  const sets={};
  for(const [group,prefix,keys] of [
    ["elements","E",["id","name","region","feature_ids"]],
    ["features","F",["id","description"]],
    ["relations","R",["id","description","participants"]]
  ]){
    const path=group+".json";
    let rows;
    try {rows=JSON.parse(new TextDecoder("utf-8",{fatal:true}).decode(obs[path]));}
    catch {fail(path,"无法解析 JSON");}
    const entries=new Map(), pattern=new RegExp("^"+prefix+"[1-9][0-9]*$");
    for(const [i,row] of list(rows,path).entries()){
      const field=path+"["+i+"]"; fields(row,keys,field);
      if(typeof row.id!=="string"||!pattern.test(row.id)||entries.has(row.id))fail(field,"ID 无效或重复");
      for(const k of keys.filter(k=>["name","region","description"].includes(k)))text(row[k],field+"."+k);
      entries.set(row.id,row);
    }
    sets[group]=entries;
  }
  const notes=list(manifest.context_notes===undefined?[]:manifest.context_notes,"context_notes");
  for(const note of notes)text(note,"context_notes");
  if(!sets.elements.size && !notes.length)fail("context_notes","无元素时需要背景观察");
  const owned=new Set();
  for(const e of sets.elements.values())for(const id of refs(e.feature_ids,1,e.id+".feature_ids")){
    if(!sets.features.has(id)||owned.has(id))fail(e.id+".feature_ids","特征不存在或有多个主归属："+id);
    owned.add(id);
  }
  if(owned.size!==sets.features.size)fail("features.json","存在未归属的特征");
  for(const r of sets.relations.values())for(const id of refs(r.participants,2,r.id+".participants")){
    if(!sets.elements.has(id)&&!sets.features.has(id))fail(r.id+".participants","未知元素或特征："+id);
  }
  for(const key of ["gaps","open_questions"]){
    const issues=list(manifest[key]===undefined?[]:manifest[key],key);
    if(key==="gaps" && (manifest.status==="partial")!==Boolean(issues.length))fail(key,"缺口与报告状态不一致");
    for(const issue of issues){
      fields(issue,["refs","description"],key);text(issue.description,key+".description");
      for(const id of refs(issue.refs===undefined?[]:issue.refs,0,key+".refs")){
        if(!Object.values(sets).some(entries=>entries.has(id)))fail(key+".refs","未知引用："+id);
      }
    }
  }
}
async function checkBundle(pack,entries,prefix){
  const m=pack.manifest, planning=pack.type==="planning", base=planning?"observation/":"";
  const file=name=>{const f=entries.get(prefix+name);if(!f)throw Error("目录缺少 "+name);return f;};
  if(!["partial","completed"].includes(m.status))throw Error("请选择已发布的完整或部分完成报告包。");
  const obs={};
  for(const name of obsNames)obs[name]=await file(base+name).arrayBuffer();
  const manifest=JSON.parse(new TextDecoder().decode(obs["manifest.json"]));
  const obsHash=await contentsHash(obs);
  if(manifest.schema_version!==packageSchemas.observation || await sha(obs["reference.png"])!==manifest.reference?.sha256)throw Error("观察包的参考图与清单不匹配。");
  if(!["partial","completed"].includes(manifest.status)||(manifest.reference.path!==undefined&&manifest.reference.path!=="reference.png"))throw Error("观察清单的状态或参考图路径无效。");
  new TextDecoder("utf-8",{fatal:true}).decode(await file(base+"README.md").arrayBuffer());
  pack.reference=await pngMaterial(file(base+"reference.png"));pack.status=m.status;pack.manifestHash=await sha(await file("manifest.json").arrayBuffer());
  checkObservationContent(manifest,obs,pack.reference);
  if(!planning){pack.identity=obsHash;return pack;}
  const expected=[...obsNames,"README.md"].map(n=>"observation/"+n).concat(["request.txt","generation_constraints.json","mechanisms.json","sketches.json","extra_candidates.json","candidates.json","README.md"]);
  if(!m.files || Object.keys(m.files).length!==expected.length || obsHash!==m.observation_sha256)throw Error("规划包没有绑定到目录中的观察版本。");
  const payload={};
  for(const name of expected){
    const bytes=await file(name).arrayBuffer();
    if(await sha(bytes)!==m.files[name])throw Error("规划清单校验未通过："+name);
    payload[name]=bytes;
  }
  pack.identity=await contentsHash(payload);
  if(pack.identity!==m.content_sha256)throw Error("规划包内容与清单版本不匹配。");
  pack.request=new TextDecoder().decode(payload["request.txt"]);pack.observationIdentity=obsHash;return pack;
}
async function checkPlanningBinding(rec,pack){
  const input=rec.attachments?.observation;
  const known=input?.run&&library.get(input.run+"/observation");
  let identity=input?.identity || (known?.path===input?.path && known?.identity);
  if(!identity && input?.localFiles?.length)identity=(await readPackageEntries(storedEntries(input),"",input.path,"observation")).identity;
  if(!identity || identity!==pack.observationIdentity)throw Error("此规划包使用了另一版观察输入，或原任务缺少可核对的观察版本。");
  const args=rec.documents.configuration.body.arguments;
  const expected={width:args.width??rec.width??input.width??pack.reference.width,height:args.height??rec.height??input.height??pack.reference.height,time:args.time??rec.frame??0};
  const diffs=[];
  if(args.request!==pack.request)diffs.push("规划要求不同");
  for(const [key,label] of [["width","宽度"],["height","高度"],["time","时刻"]]){
    if(expected[key]!==pack.conditions[key])diffs.push(label+"：任务 "+expected[key]+"，包内 "+pack.conditions[key]);
  }
  if(diffs.length)throw Error("规划包与本次任务不匹配。"+diffs.join("；")+"。请选择使用本次要求和渲染条件发布的规划包。");
}
function storedEntries(pack){
  const files=pack?.localFiles||[],names=pack?.files||[];
  if(files.length===names.length && files.every((f,i)=>f.name===names[i].split("/").at(-1)))return new Map(names.map((name,i)=>[name,files[i]]));
  const entries=new Map(files.map(f=>[f.webkitRelativePath?.split("/").slice(1).join("/"),f]));
  const prefix=entries.has("manifest.json")?"":"report/";
  const result=new Map(names.map(name=>[name,entries.get(prefix+name)]));
  if([...result.values()].some(f=>!f))throw Error("旧记录缺少可回读的文件，请重新选择报告目录。");
  return result;
}
async function recheckLegacyHandoffs(rec){
  if(rec.kind!=="draft")return;
  const config=rec.documents?.configuration?.body,args=config?.arguments;
  if(args && !rec.upstream){
    const o=historicalMaterialOffer(rec.target,rec.attachments,!!args.planning);
    if(o){
      rec.upstream=config.upstream=originSnapshot(o,rec.target,args.task);
      Object.assign(args[primarySourceField(rec.target,!!args.planning)],{producer:o.producer,output:o.id});
    }
  }
  for(const item of rec.registeredOutputs||[]){
    if(!item.pack || item.handoffChecked===1)continue;
    try {
      const pack=await readPackageEntries(storedEntries(item.pack),"",item.pack.path,item.kind);
      if(item.version!==pack.identity)throw Error("保存的文件与原产物版本不符");
      if(item.kind==="planning")await checkPlanningBinding(rec,pack);
      item.pack=pack;item.handoffChecked=1;delete item.validationError;
    }catch(error){item.validationError=error.message;}
  }
}
function registerUI(){
  if(db.kind!=="draft" || !regTypes[db.target] || cursor!==db.defaultAt)return "";
  const file=(key,title,attrs,optional=false)=>`<label>${title}<input name="${key}" type="file" ${attrs} ${optional?"":"required"}></label>`;
  const target=db.target, pkg=["analysis","planning"].includes(target);
  const fields=pkg?file("pack","选择已发布的"+(target==="analysis"?"观察包":"规划包")+"目录","webkitdirectory multiple"):
    target==="generation"?file("shader","候选 GLSL",'accept=".glsl,.frag,.fs,.txt"')+file("png","同一候选的渲染 PNG（可选）",'accept="image/png,.png"',true):file("png","本次渲染 PNG",'accept="image/png,.png"');
  const warnings=(db.registeredOutputs||[]).filter(o=>o.validationError).map(o=>`<p class="form-error">旧产物 ${esc(o.label)} 暂不可用于下游。 ${esc(o.validationError)}</p>`).join("");
  return `${warnings}<details class="register"><summary>登记已有的外部产物</summary><p class="tiny">此草稿尚未连接执行器。可关联实际产物供下一步使用，每次登记都会新增一个版本。</p><form data-register="${esc(db.run)}">${fields}<button type="submit" class="btn">登记并显示下一步</button><span role="status" class="registration-note"></span></form></details>`;
}
async function registerOutput(form){
  const rec=records.get(form.dataset.register);if(!rec || rec!==db || rec.kind!=="draft" || cursor!==rec.defaultAt || restoring)return;
  const button=form.querySelector("button"),note=form.querySelector(".registration-note");
  if(button.disabled)return;
  button.disabled=true;note.textContent="正在核对材料…";
  try {
    const get=k=>Array.from(form.elements.namedItem(k)?.files||[]);
    const previous=rec.upstream&&offerById(rec.upstream.output);
    const plan=rec.attachments?.planning;
    const ref=rec.attachments?.reference || plan?.reference || previous?.reference || (plan?.run&&library.get(plan.run+"/reference")) || null;
    let item={reference:ref,request:rec.documents.request?.body||previous?.request||"",width:rec.width,height:rec.height,time:rec.frame??0};
    const documents={};
    if(rec.target==="analysis" || rec.target==="planning"){
      const kind=regTypes[rec.target],pack=await packageMaterial(get("pack"),kind);
      if(rec.target==="analysis"&&ref&&pack.reference.body!==ref.body)throw Error("此观察包的固定参考图与本次输入不同。");
      if(rec.target==="planning")await checkPlanningBinding(rec,pack);
      item={...item,kind,reference:pack.reference,request:pack.request||item.request,path:pack.path,pack,version:pack.identity,handoffChecked:1};
      documents.package={title:transferNames[kind],path:pack.path+"/manifest.json",kind:"JSON",body:pack.manifest};
    } else {
      const codeFile=get("shader")[0],pngFile=get("png")[0];
      if(rec.target==="render"&&!pngFile || rec.target==="generation"&&!codeFile)throw Error("请先选择本次要登记的文件。");
      if(codeFile){
        const body=await readFile(codeFile);if(!body.trim())throw Error("GLSL 文件为空。");
        item.code={title:"登记的候选 GLSL",kind:"GLSL",path:codeFile.name,body};documents.shader=item.code;
      }
      if(pngFile){
        item.preview=await pngMaterial(pngFile);
        if((rec.width&&item.preview.width!==rec.width)||(rec.height&&item.preview.height!==rec.height))throw Error("PNG 尺寸与本次运行画布不同。");
        item.width=item.preview.width;item.height=item.preview.height;
        documents.png={title:"登记的渲染图",kind:"PNG",path:pngFile.name,body:item.preview.body};
      }
      item.kind=codeFile?(pngFile?"candidate":"shader"):"image";
      item.path=[codeFile?.name,pngFile?.name].filter(Boolean).join(" + ");
      item.version=(await Promise.all([codeFile,pngFile].filter(Boolean).map(async f=>sha(await f.arrayBuffer())))).join("/");
      item.uniforms=rec.documents.configuration?.body.arguments.uniforms;
    }
    if(records.get(rec.run)!==rec || restoring)throw Error("任务已在另一页面更新，请重新登记。");
    const registered=rec.registeredOutputs||[];
    if(registered.some(a=>!a.validationError&&a.kind===item.kind&&a.version===item.version))throw Error("相同的产物版本已经登记。");
    const n=registered.length+1, prefix="out"+n+"-";
    Object.assign(item,{id:rec.run+"/out"+n,label:transferNames[item.kind]+" v"+n,available:rec.events.length});
    rec.registeredOutputs=[...registered,item];localEvent(rec,"已登记外部产物","外部文件已关联到本次任务，可按产物类型创建独立的下一步。","done","output_registered");
    const step=rec.stages.at(-1);
    step.inputs=Object.keys(rec.documents).filter(k=>!/^out\d+-/.test(k));
    for(const [key,doc] of Object.entries(documents)){rec.documents[prefix+key]=doc;step.outputs.push(prefix+key);}
    saveLocal();if(page==="run" && db===rec){cursor=rec.defaultAt;addressUpdate();render();}say("已登记 "+item.label);
  } catch(error){button.disabled=false;note.textContent=error.message;}
}
document.addEventListener("submit",e=>{if(e.target.hasAttribute("data-register")){e.preventDefault();void registerOutput(e.target);}});
