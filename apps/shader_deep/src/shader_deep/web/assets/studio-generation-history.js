"use strict";

// 只读查看一次生成的内部版本，送评身份来自工作流登记，浏览历史不会改变门禁候选。
window.SDGenerationHistory = function({episodes, initial, files, published, browsing, preferredId, preview, read, viewFile, compare, node, button}) {
  const root = node("section",undefined,"gen-history");
  const body = node("div");
  const indexed = new Map(files.map(f=>[f.name,f]));
  const heading = node("div",undefined,"gen-history-heading");
  heading.append(node("h3","生成迭代历史"));
  root.append(heading,body);
  let version = 0;
  const basename = path => path?.split("/").pop();
  const control = (text,fn) => button(text,"btn xs secondary",fn);
  function disclosure(title,content) {
    const part = node("details"); part.append(node("summary",title),content); return part;
  }
  function badge(id) { return id?.match(/-c(\d+(?:-e\d+)?)$/)?.[1] || id; }
  function budget(run) {
    const summary = node("div",undefined,"gen-budget");
    summary.append(node("strong",`渲染尝试 ${run.attempts ?? "—"} / ${run.max_attempts ?? "—"} · 模型调用 ${run.model_calls ?? "—"} / ${run.max_model_calls ?? "—"}`));
    if (run.selected_candidate_id) {
      const exhausted = run.attempts >= run.max_attempts ? "选定时渲染额度已用尽" :
        run.selection_check?.remaining_targets?.length && run.selection_check?.model_calls_remaining < 2 ? "选定时剩余调用不足以再试改并回看" : "生成角色自检选定";
      summary.append(node("p",`生成选定 ${badge(run.selected_candidate_id)} · ${exhausted}`));
      const choice = Object.values(run.blackboard?.results || {}).find(r=>r.id.endsWith("-selection"));
      if (choice?.summary) summary.append(disclosure("选择理由 · 模型自述",node("p",choice.summary)));
      const pending = run.selection_check?.remaining_targets;
      if (pending?.length) summary.append(node("small","待解决目标　" + pending.join("、")));
    } else if (run.stop_reason === "keep_baseline") {
      summary.append(node("p","生成角色保留修订起点　"+(run.keep_reason || "未记录原因")));
    } else summary.append(node("p","生成状态　"+(run.stop_reason || run.phase)));
    return summary;
  }
  async function planData(dir, binding) {
    if (!binding) return null;
    const base = dir+"/inputs/planning/";
    const assets = ["sketches","mechanisms","observation/features","observation/relations"];
    const data = await Promise.all(assets.map(key=>{
      const file=indexed.get(base+key+".json");
      if (!file) throw new Error("缺少已固定的规划材料");
      return read(file);
    }));
    const sketch = data[0].find(s=>s.id===binding.sketch_id);
    if (!sketch) throw new Error("固定方案无法定位");
    const i = binding.alternative_index;
    const alt = i == null ? null : sketch.alternatives?.[i];
    if (i != null && !alt) throw new Error("固定备选无法定位");
    return {name:sketch.id+" · "+sketch.name+(alt?" · 备选 "+(i+1):" · 默认方案"),choices:{...sketch.default,...alt?.choices},
      methods:new Map(data[1].map(x=>[x.id,x])), targets:new Map([...data[2],...data[3]].map(x=>[x.id,x]))};
  }
  function mapping(plan, selected, review) {
    const box=node("div",undefined,"gen-mapping");
    box.append(node("b","规划与观察依据　"+plan.name));
    const picker=node("select");
    picker.setAttribute("aria-label","查看生成依据的观察目标");
    for(const id of Object.keys(plan.choices)) picker.add(new Option(id+" · "+(plan.targets.get(id)?.description || id),id));
    const target = selected || review?.submission?.issues?.find(issue=>issue.severity==="major" && Object.hasOwn(plan.choices,issue.source_ref))?.source_ref;
    if(target && Object.hasOwn(plan.choices,target)) picker.value=target;
    const detail=node("div");
    function inspect() {
      const id=picker.value, observation=plan.targets.get(id);
      detail.replaceChildren(node("p","观察　"+(observation?.description || "无记录")));
      for (const m of plan.choices[id] || []) {
        const method=plan.methods.get(m);
        detail.append(disclosure(m+" · "+(method?.name || "实现方法"),node("p",method?.method || "方法正文缺失")));
      }
      for (const issue of review?.submission?.issues?.filter(i=>i.source_ref===id) || []) {
        const evidence=node("div",undefined,"gen-finding");
        evidence.append(node("strong","独立评审 · "+issue.region),node("p","参考图　"+issue.reference_observation),node("p","送评图　"+issue.rendered_observation));
        detail.append(evidence);
      }
    }
    picker.onchange=inspect; box.append(picker,detail); inspect();return box;
  }
  function comparisonText(name, before, after) {
    return name+"　白底 RGB MAE "+before.rgb_mae+" → "+after.rgb_mae+" · Alpha MAE "+before.alpha_mae+" → "+after.alpha_mae;
  }
  function originalScale(run, evidence) {
    const group = node("div");
    const metric = n => Number.isFinite(n) ? n.toFixed(3) : "未测";
    const roles = [["起点 B", "baseline"], ["父稿 P","parent"], ["试稿 C","candidate"]];
    const describe = error => "白底 RGB MAE "+metric(error?.white_rgb_mae)+" · Alpha MAE "+metric(error?.alpha_mae);
    for(const [role, key] of roles) {
      const id=evidence[key+"_id"], error=evidence[key+"_error"];
      if (!id) continue;
      const sample=run.candidate_pixel_comparisons?.[id];
      group.append(node("p",role+"　"+id+" · "+describe(error)+(sample?" · 缩略 RGB MAE "+sample.white_rgb_mae:"")));
      for(const [target,value] of Object.entries(error?.targets || {})) group.append(node("small",target+"　"+describe(value)));
    }
    for(const [name,delta] of [["本次 P → C",evidence.direct],["整轮 B → C",evidence.cumulative]]) {
      if(!delta) continue;
      group.append(node("p",name+" · 目标并集 "+(delta.target_union_changed_pixels ?? "未测")+
        " · 框外 "+(delta.outside_target_changed_pixels ?? "未测")+" · 变化范围 "+(delta.bbox?.join(", ") || "无")));
    }
    if (evidence.target_effects && Object.keys(evidence.target_effects).length) {
      group.append(node("small","区域变化只说明像素有差异。属性是否改善仍须独立评审。"));
    }
    if (run.selection_check?.candidate_id === evidence.candidate_id && run.selection_check.comparison_request != null)
      group.append(node("p","选稿请求 #"+run.selection_check.comparison_request+" 已提供同轮对照"));
    return disclosure("原尺寸对照 · 各稿与参考图的差异", group);
  }
  function attempts(dir, run, plan, official, review, optimizations) {
    const entries=Object.values(run.blackboard?.candidates || {});
    const number = id=>Number(id?.match(/-c(\d+)/)?.[1] || 0);
    entries.sort((a,b)=>number(a.id)-number(b.id) || a.id.localeCompare(b.id,undefined,{numeric:true}));
    const reference=indexed.get(dir+"/inputs/planning/observation/reference.png") || indexed.get(dir+"/inputs/reference.png");
    const strip=node("div",undefined,"gen-frames"), details=node("div",undefined,"gen-frame-detail");
    body.replaceChildren(budget(run),strip,details);
    const optById=new Map();
    for(const opt of optimizations) {
      if(opt.candidate_id) optById.set(opt.candidate_id,opt);
      for(const point of opt.turning_points || []) optById.set(point.candidate_id,opt);
    }
    const buttons=new Map();
    function select(c, follow = true) {
      const png=indexed.get(dir+"/"+basename(c.preview_path)), code=indexed.get(dir+"/"+basename(c.code_path));
      const patch=run.patch_history?.[c.id], opt=optById.get(c.id);
      const selected=c.id===run.selected_candidate_id;
      for (const [id,btn] of buttons) btn.setAttribute("aria-pressed",String(id===c.id));
      const candidate=official.find(x=>x.native_id===c.id), accepted=candidate?.review_path;
      const status=accepted?"已独立评审":selected?"生成选定":c.preview_path?"内部试稿":"渲染失败";
      const label="版本 "+badge(c.id)+" · "+status;
      details.replaceChildren(node("strong",label));
      if (follow) preview({id:c.id, label, file:png, reference, candidateId:candidate?.id, region:patch?.region,
        message:png?"":c.preview_path?"预览文件缺失":"无渲染图"});
      if(c.limitations?.length) details.append(node("p",c.limitations.join(" · ")));
      const evidence = run.revision_evidence?.[c.id];
      if (evidence) {
        details.append(node("p",window.SDGates.changeSummary(evidence)));
        if (evidence.candidate_error) details.append(originalScale(run,evidence));
        if (evidence.reason) details.append(node("p",evidence.reason));
        if (evidence.pending_targets?.length) details.append(node("small","待核实目标　"+evidence.pending_targets.join("、")));
        details.append(disclosure("本次与整轮变化、锁定区域检查",node("pre",JSON.stringify(evidence,null,2),"live-code")));
      }
      if(patch) {
        details.append(node("p",`基线 ${badge(patch.baseline_id)} → ${patch.target_ref} · ${patch.mechanisms.join("、")}　${patch.expected_change}`));
        const r=patch.region;
        details.append(node("small",`目标框　(${r.left}, ${r.top}) 至 (${r.right}, ${r.bottom})`));
        for (const [key,name] of [["inside","目标区域"],["outside","目标框外"]]) {
          if(patch.baseline_errors?.[key] && patch.candidate_errors?.[key])
            details.append(node("p",comparisonText(name,patch.baseline_errors[key],patch.candidate_errors[key])));
        }
        details.append(disclosure("本次源码替换",node("pre","− "+patch.old_text+"\n+ "+patch.new_text,"live-code")));
      } else if(opt) {
        details.append(node("p","调参基线 "+badge(opt.baseline_candidate_id)+(opt.target_ref?" · 目标 "+opt.target_ref:"")+
          (opt.parameter_names?.length?" · "+opt.parameter_names.join("、"):"")));
      } else if(plan) details.append(node("small",number(c.id)===1?"整图提交 · 本次未记录单项目标":"运行记录未指定这版的单项目标"));
      const controls=node("div",undefined,"sg-links");
      if(png && reference) controls.append(control("与参考图对照",()=>compare(reference,png,"版本 "+badge(c.id),patch?.region)));
      if(code) controls.append(control("查看此版 GLSL",()=>viewFile(code)));
      details.append(controls);
      if(plan) {
        const target=run.revision_policy?.targets?.find(item=>item.key===patch?.target_key);
        details.append(mapping(plan,target?.approved_refs?.[0] || target?.source_ref || patch?.target_ref || opt?.target_ref,accepted?review:null));
      }
      if(accepted) details.append(node("small","独立评审结论　"+(candidate.verdict || review?.verdict || "已归档")));
    }
    for(const c of entries) {
      const btn=button("","gen-frame",()=>{
        browsing.run=indexed.get(dir+"/run.json").url;
        browsing.frames.set(dir,c.id);
        select(c);
      }); buttons.set(c.id,btn);
      const png=c.preview_path && indexed.get(dir+"/"+basename(c.preview_path));
      const candidate=png && official.find(item=>item.native_id===c.id && item.previewUrl===png.url);
      if(candidate) btn.dataset.candidateId=candidate.id;
      if(png) {const image=node("img");image.src=png.url;image.alt="渲染版本 "+badge(c.id);image.loading="lazy";btn.append(image);}
      else btn.append(node("span",c.preview_path?"预览缺失":"渲染失败","gen-no-frame"));
      const metric=run.candidate_pixel_comparisons?.[c.id]?.white_rgb_mae;
      btn.append(node("b",badge(c.id)+(c.id===run.selected_candidate_id?" · 生成选定":"")),node("small",metric==null?(png?"未记录误差":"无渲染图"):"缩略 RGB MAE "+metric));strip.append(btn);
    }
    const preferred = entries.find(c=>c.id===(browsing.frames.get(dir) || preferredId));
    if(entries.length) select(preferred || entries.find(c=>c.id===run.selected_candidate_id)||entries.at(-1),
      Boolean(preferred || browsing.run || !preferredId));
    else details.append(node("p","该次生成尚无已登记的渲染版本。"));
    for (const opt of optimizations.filter(o=>!o.candidate_id)) details.after(node("small","调参记录 · "+opt.status+" · 基线 "+badge(opt.baseline_candidate_id)));
  }
  async function show(file) {
    const serial=++version;
    if(root.isConnected) preview(null);
    body.replaceChildren(node("p","正在读取生成记录…","tiny"));
    try {
      const dir=file.name.slice(0,-"/run.json".length), run=await read(file);
      const official=published.filter(c=>c.ledger===file.url);
      const reviewed=official.find(c=>c.native_id===run.selected_candidate_id && c.reviewFile);
      const optFiles=files.filter(f=>f.name.startsWith(dir+"/") && /^optimization-\d+\.json$/.test(f.name.slice(dir.length+1)));
      const [plan,review,opts]=await Promise.allSettled([planData(dir,run.inputs?.planning),
        reviewed?read(reviewed.reviewFile):null,Promise.all(optFiles.map(read))]);
      if(serial!==version || !root.isConnected) return;
      attempts(dir,run,plan.value,official,review.value,opts.value||[]);
      for(const result of [plan,review,opts]) if(result.status==="rejected") body.append(node("p","部分材料未加载："+result.reason.message,"error"));
    } catch(error) {if(serial===version)body.replaceChildren(node("p",error.message,"error"),control("重新读取",()=>show(file)));}
  }
  if(episodes.length>1) {
    const picker=node("select");picker.setAttribute("aria-label","选择生成会话");
    for(const f of episodes) picker.add(new Option(f.name.slice(0,-9),f.url));
    picker.value=initial.url;picker.onchange=()=>{browsing.run=picker.value;show(episodes.find(f=>f.url===picker.value));};heading.append(picker);
  }
  show(initial); return root;
};
