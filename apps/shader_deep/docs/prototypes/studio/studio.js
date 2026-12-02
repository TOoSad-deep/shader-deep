// 观察页共享已有运行索引和门禁动作。画布内操作直接更新检视组件。
let navCollapsed=matchMedia("(max-width:820px)").matches, runSearch="", drawerTab=variant==="C"?"events":"io", baselineId="";
let previousRun="", previousCursor=-1;

const dimensionLabels={content:"内容",layout:"布局",shape:"形状",color:"颜色",surface:"材质",relations:"关系"};
const routeLabels={observation_error:"复核观察",planning_limit:"调整方案",code_structure:"修订 GLSL 结构",numeric_tuning:"数值调参",evidence_gap:"补充证据"};
function navigationOptions(query){
  const all=[...records.values()], contains=r=>(r.title+" "+r.run+" "+r.outcome).toLowerCase().includes(query.trim().toLowerCase());
  const option=(r,indent=false)=>`<option value="${esc(r.run)}" ${db.run===r.run?"selected":""}>${indent?"　↳ ":""}${esc(r.title)} · ${esc(r.outcome)}</option>`;
  const group=(label,items)=>items?`<optgroup label="${esc(label)}">${items}</optgroup>`:"";
  const roots=all.filter(r=>r.kind==="workflow");
  const workflows=roots.map(r=>{
    const children=all.filter(c=>c.parent===r.run && (contains(c)||contains(r)));
    if(!contains(r)&&!children.length)return "";
    return group(r.run,option(r)+children.map(c=>option(c,true)).join(""));
  }).join("");
  const batches=new Map();
  for(const r of all.filter(r=>r.kind==="batch"&&contains(r))){
    const key=r.batchId||"早期批次";batches.set(key,(batches.get(key)||"")+option(r));
  }
  return group("独立运行",all.filter(r=>r.kind==="draft"&&contains(r)).reverse().map(r=>option(r)).join(""))+workflows+
    [...batches].reverse().map(([name,items])=>group(name,items)).join("");
}
function studioNav(){
  const pending=currentJob(),todo=pending&&["gate_a","gate_b","blocked"].includes(pending.state)?taskBoard():"";
  return `<aside class="studio-nav" ${navCollapsed?"hidden":""}><div class="nav-cap"><h2>运行列表</h2><button class="text-button" data-page="new">＋ 新建</button></div>${todo}
    <label class="tiny" for="run-search">搜索任务、状态或 ID</label><input id="run-search" type="search" value="${esc(runSearch)}" placeholder="搜索运行"><label class="visually-hidden" for="run-picker">选择运行或任务</label>
    <select id="run-picker" size="15">${navigationOptions(runSearch)}</select><p id="no-runs" class="tiny" hidden>没有匹配的运行</p></aside>`;
}
function studioHeader(point){
  const row=db.events[cursor], end=db.events.length-1;
  const replay=!db.local||cursor!==end;
  const meta=[db.run,targets[db.target].label,db.width&&db.height?`${db.width} × ${db.height}`:"",db.frame!=null?"t = "+db.frame+" s":""].filter(Boolean).join("　·　");
  const budget=db.local?"模拟":`第 ${row.round} 轮　剩余 ${row.remaining_model_calls} 次调用 / ${fmt(row.remaining_output_tokens)} token`;
  const jump=cursor!==end?`<button class="text-button" data-point="${end}">${db.local?"回到当前节点":"查看最终记录"} →</button>`:"";
  const nearest=db.stages.filter(s=>s.index<=cursor).at(-1);
  const steps=db.stages.map(s=>`<button data-point="${s.index}" class="stop ${s.tone==="error"?"error":""}" aria-current="${s===nearest?"step":"false"}" title="${timeAt(s.index)} · ${esc(s.title)}">${esc(s.title)}</button>`).join("");
  return `<header class="studio-head"><div class="studio-ident"><button class="btn" data-toggle-nav aria-expanded="${!navCollapsed}">${navCollapsed?"显示列表":"收起列表"}</button><div><h1>${esc(db.title)}</h1><div class="hero-meta">${esc(meta)} ${db.parent?`<button class="text-button" data-open-run="${esc(db.parent)}">父工作流 ↗</button>`:""}</div></div><div class="studio-budget">${badge(point.status,point.tone)}<small>${esc(budget)}</small></div></div>
    <div class="stage-line"><nav aria-label="阶段与轮次" id="stage-scroll">${steps}</nav><button class="btn" data-play ${db.stages.length<2?"disabled":""}>${playing?"暂停":"回放"}</button></div>
    <div class="as-of"><span>${replay?"只读回放":"当前模拟节点"} · ${row.revision!=null?"REV "+row.revision:"事件 "+(cursor+1)} · ${timeAt(cursor)}</span>${jump}</div></header>`;
}
function imageSources(){
  const results=[];
  const add=(doc,label)=>{if(doc?.body&&doc.kind==="PNG")results.push({src:doc.body,label});};
  if(!db.local){
    const first=baselineId&&db.candidates[baselineId];
    add(first?db.documents[first.prefix+"preview"]:artifact("reference"),first?"基线 R"+first.round+" · "+first.native:"固定参考图");
    const c=candidate();if(c)add(artifact("preview"),"当前 R"+c.round+" · "+c.native);
  }else{
    add(db.documents.reference,"固定参考图");
    const item=(db.registeredOutputs||[]).filter(o=>o.available<=cursor&&o.preview).at(-1);
    if(item)results.push({src:item.preview.body,label:item.label});
    else add(db.documents.renderedInput,"待评审的渲染图");
  }
  return results;
}
function canvasSection(){
  const sources=imageSources(), row=db.events[cursor], current=candidate();
  const prior=[...new Set(db.events.slice(0,cursor+1).map(e=>e.candidate).filter(id=>id&&db.candidates[id]&&id!==row.candidate))];
  const baselines=prior.length&&current?`<label>对照基线 <select id="compare-base"><option value="">固定参考图</option>${prior.map(id=>{const c=db.candidates[id];return `<option value="${esc(id)}" ${baselineId===id?"selected":""}>R${c.round} · ${c.native}${row.best===id?" · 当时最佳":""}</option>`;}).join("")}</select></label>`:"";
  const films=(db.films||[]).map(i=>{const c=db.candidates[db.events[i].candidate];return `<button data-point="${i}" aria-pressed="${current===c}"><img src="${db.documents[c.prefix+"preview"].body}" alt=""><span>R${c.round} · ${c.native}</span></button>`;}).join("");
  const job=db.kind==="batch"&&batchForRun(db.run)?.jobs.find(j=>j.run===db.run);
  return `<section class="panel visual-lab"><div class="lab-head"><h2>视觉检验台</h2>${baselines}</div>${sources.length?'<shader-inspector></shader-inspector>':job?casePreview(job.id):'<p class="empty-note">此节点尚无可查看的图像。可在下方查看已记录的输入。</p>'}
  ${films?`<div class="candidate-strip"><small>历史候选</small>${films}</div>`:""}</section>`;
}
function dimensionCards(task){
  if(!task)return "";
  return (task.dimensions||[]).map(d=>`<details class="evidence-item"><summary>${esc(dimensionLabels[d.id]||d.id)} · ${d.required_checks?.length||0} 项必查</summary><ul>${(d.required_checks||[]).map(x=>`<li>${esc(x)}</li>`).join("")}</ul>${(d.excluded_checks||[]).map(x=>`<p>排除 · ${esc(x)}</p>`).join("")}</details>`).join("");
}
function markers(repo){
  const row=db.events[cursor], result=[];
  if(!db.local && row.observation)for(const a of repo.anchors||[]) result.push({label:a.question,rect:a.region,kind:"参考锚点"});
  for(const s of artifact("review")?.body.evidence?.samples||[]){
    if(s.reference?.region&&s.rendered?.region)result.push({label:s.label,rect:s.reference.region,other:s.rendered.region,kind:"成对采样",value:(s.rendered.mean_luma-s.reference.mean_luma).toFixed(2)});
  }
  for(const p of artifact("diagnosis")?.body.protected_regions||[])result.push({label:"容差 "+p.tolerance,rect:p.region,kind:"保护区"});
  return result;
}
function issueSampleButton(issue,marks){
  // 仅关联含有报告明示坐标的唯一实测框；文字方位继续呈现原文。
  if(baselineId)return "";
  const match=String(issue.region||"").match(/[（(]\s*(\d+)\s*[,，]\s*(\d+)\s*[)）]/);
  if(!match)return "";
  const x=Number(match[1]),y=Number(match[2]);
  const hits=marks.filter(m=>m.kind==="成对采样" && m.rect.left<=x && x<m.rect.right && m.rect.top<=y && y<m.rect.bottom);
  if(hits.length!==1)return "";
  return `<button class="text-button" data-anchor="${marks.indexOf(hits[0])}">定位包含 (${x}, ${y}) 的实测样区 ↗</button>`;
}
function cockpit(point){
  const gate=db.gates?.a.includes(cursor);
  const repo=db.parent?records.get(db.parent):db, review=artifact("review")?.body, diagnosis=artifact("diagnosis")?.body;
  const rec=recordContext(), c=candidate();
  const numbered=markers(repo);
  const marks=numbered.length&&!baselineId?`<details class="evidence-item" ${review?"open":""}><summary>画布定位 · ${numbered.length} 处</summary>${numbered.map((x,i)=>`<button class="anchor-row" data-anchor="${i}"><span>${esc(x.kind)} · ${esc(x.label)}</span><small>${x.value!==undefined?"ΔL "+x.value:"定位"} ↗</small></button>`).join("")}</details>`:"";
  let content="";
  if(review && c) {
    const sub=review.submission;
    const sections=[["major","重大问题"],["minor","轻微差异"]].map(([level,name])=>{
      const issues=(sub.issues||[]).filter(x=>x.severity===level);
      return issues.length?`<details class="evidence-item" ${level==="major"?"open":""}><summary>${name} · ${issues.length}</summary>${issues.map(x=>`<details class="finding"><summary><b>${esc(x.source_ref||dimensionLabels[x.dimension]||"检查项")}</b> ${esc(x.region||x.check)}</summary><p>${esc(x.impact)}</p><dl><dt>参考图</dt><dd>${esc(x.reference_observation)}</dd><dt>候选图</dt><dd>${esc(x.rendered_observation)}</dd></dl>${issueSampleButton(x,numbered)}</details>`).join("")}</details>`:"";
    }).join("");
    content=`<h3>${esc(verdicts[review.verdict]||review.verdict)}</h3><div class="quality-summary"><span>${c.major} 重大</span><span>${c.minor} 轻微</span><span class="${c.regressions?"tone-error":""}">${c.regressions} 回归</span></div>${c.regressionKeys?.length?`<p class="tone-error">回归项 · ${c.regressionKeys.map(esc).join("、")}</p>`:""}${sections}
    ${sub.unassessed?.length?`<details class="evidence-item"><summary>待补证 · ${sub.unassessed.length}</summary>${sub.unassessed.map(u=>`<p>${esc(u.reason||u.check||u.id)}</p>`).join("")}</details>`:""}
    ${diagnosis?.items?.length?`<details class="evidence-item"><summary>修订建议 · ${diagnosis.items.length}</summary>${diagnosis.items.map(i=>`<article><b>${esc(i.source_ref)} · ${esc(routeLabels[i.route]||i.route)}</b><p>${esc(i.target)}</p></article>`).join("")}</details>`:""}`;
  } else if(gate){
    content=`<h3>选择方案与冻结标准</h3>${(artifact("sketches")?.body||[]).map(s=>`<details class="evidence-item"><summary>${esc(s.id)} · ${esc(s.name)}</summary><p>${esc(s.composition)}</p></details>`).join("")}${dimensionCards(artifact("draft")?.body)}${gateRoutes()}`;
  } else if(!rec)content=`<h3>${esc(point.title)}</h3><p>${esc(point.blurb)}</p>`;
  let nextDecision="";
  if(!db.local && (gate || db.gates?.b.includes(cursor))){
    const next=db.events.findIndex((e,i)=>i>cursor && e.event==="gate_submitted");
    if(next>=0)nextDecision=`<button class="btn next-decision" data-point="${next}">回看随后记录的决定 →</button>`;
  }
  const event=db.events[cursor];
  if(event.event==="gate_submitted" && event.decision){
    const d=event.decision;
    content=`<h3>${esc(actions[d.action]||d.action)}</h3><p>${esc(d.reason||"已记录人工决定。")}</p>${d.route?`<p>改派方向 · ${esc(routeLabels[d.route]||d.route)}</p>`:""}`+content;
  }
  return `<aside class="studio-right"><section class="panel evidence-panel"><div class="lab-head"><h2>${db.gates?.b.includes(cursor)?"门禁 B · 候选审核":gate?"门禁 A · 方案确认":db.kind==="batch"?"本题处理":"阶段证据"}</h2><small>${db.local&&cursor===db.defaultAt?"当前节点":"只读"}</small></div>${content}${nextDecision}${marks}${rec}</section>${routesPanel(point)}</aside>`;
}
function drawer(point){
  const tabs=[["io","阶段输入 / 输出"],["code","GLSL"],["events","事件记录"]];
  const doc=artifact("code")||db.documents.shaderSource;
  const contents=drawerTab==="io"?ioBlock(point):drawerTab==="events"?ledgerLayout(point):doc?`<pre class="code">${esc(doc.body)}</pre>`:'<p class="empty-note">这个节点尚无候选 GLSL。</p>';
  return `<section class="panel studio-drawer"><div class="drawer-tabs">${tabs.map(([k,v])=>`<button data-drawer="${k}" aria-pressed="${drawerTab===k}">${v}</button>`).join("")}</div>${contents}${sourceLine()}</section>`;
}
function studioScreen(point){
  if(db.run!==previousRun||cursor!==previousCursor){baselineId="";previousRun=db.run;previousCursor=cursor;}
  return `<div class="studio-shell ${navCollapsed?"no-sidebar":""}">${studioNav()}<div class="studio-center">${studioHeader(point)}<div class="studio-body"><div class="studio-primary">${canvasSection()}${drawer(point)}</div>${cockpit(point)}</div></div></div>`;
}
function mountStudio(previousInspector){
  byId("main").classList.toggle("studio-main",page==="run");
  let el=document.querySelector("shader-inspector");
  if(el){
    const key=JSON.stringify([db.run,cursor,baselineId,db.registeredOutputs?.length||0]);
    if(previousInspector?.dataset.owner===db.run){el.replaceWith(previousInspector);el=previousInspector;}
    el.dataset.owner=db.run;el.load(imageSources(),key);
  }
  const nav=byId("stage-scroll");
  if(nav){const button=nav.querySelector('[aria-current="step"]');if(button)nav.scrollLeft=button.offsetLeft-nav.offsetLeft-nav.clientWidth/2+button.offsetWidth/2;}
}
document.addEventListener("click",e=>{
  const button=e.target.closest("button");if(!button||page!=="run")return;
  if(button.hasAttribute("data-toggle-nav")){navCollapsed=!navCollapsed;render();}
  if(button.dataset.drawer){
    drawerTab=button.dataset.drawer;variant=drawerTab==="events"?"C":"A";addressUpdate();
    button.closest(".studio-drawer").outerHTML=drawer(inspectPoint(cursor));
    document.querySelector('.studio-drawer [aria-pressed="true"]')?.focus({preventScroll:true});
  }
  if(button.dataset.anchor!==undefined){const repo=db.parent?records.get(db.parent):db,a=markers(repo)[Number(button.dataset.anchor)];if(a)document.querySelector("shader-inspector")?.locate(a.rect,a.label,a.other);}
});
document.addEventListener("input",e=>{
  if(e.target.id==="run-search"){
    runSearch=e.target.value;byId("run-picker").innerHTML=navigationOptions(runSearch);
    byId("run-picker").value=db.run;
    byId("no-runs").hidden=byId("run-picker").options.length>0;
  }
});
document.addEventListener("change",e=>{if(e.target.id==="compare-base"){baselineId=e.target.value;render();}});
document.addEventListener("keydown",e=>{
  if(!e.target.closest("#stage-scroll")||!["ArrowLeft","ArrowRight"].includes(e.key))return;
  e.preventDefault();pause();setPoint(adjacent(e.key==="ArrowRight"?1:-1));byId("stage-scroll").querySelector('[aria-current="step"]')?.focus();
});
bootStorage();
