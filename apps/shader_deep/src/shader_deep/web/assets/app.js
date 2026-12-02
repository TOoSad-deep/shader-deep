"use strict";
const $ = (id) => document.getElementById(id);
const token = document.querySelector('meta[name="shader-token"]').content;
const labels = {running:"运行中",settling:"旧服务任务仍在执行",interrupted:"运行中断",completed:"已完成",partial:"部分完成",failed:"分析失败",error:"运行失败",cancelled:"已停止",blocked:"需要补充输入 / 更换方案",attempt_limit:"渲染次数已用尽",model_limit:"模型调用次数已用尽",gate_a:"待确认路线",gate_b:"待验收"};
const modes = {generate:"直接生成",analyze:"全图观察",report:"方案生成",workflow:"分阶段生成"};
let jobs = [], selected = "", uploadDataUrl = "", currentPreview = "", shownCandidate = "", shown = "", submitting = false;
let lastCurrentCandidate = "", refreshVersion = 0;
const {workflowFile, candidateLabel, reviewedCandidates} = window.SDGates;

function error(message = "") { $("error").textContent = message; $("error").hidden = !message; }
async function api(path, payload) {
  const options = payload === undefined ? {} : {method:"POST",headers:{"Content-Type":"application/json","X-Shader-Token":token},body:JSON.stringify(payload)};
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "请求失败");
  return result;
}
function setImageSource(element, url) {
  if (!url) element.removeAttribute("src");
  else if (element.getAttribute("src") !== url) element.src = url;
}
function image(id, url, empty) {
  $(id).hidden = !url; $(empty).hidden = !!url;
  setImageSource($(id), url);
}
function isShowing(id, file) {
  const element = $(id);
  return Boolean(file && !element.hidden && element.complete && element.naturalWidth &&
    element.getAttribute("src") === file.url && element.currentSrc === new URL(file.url, document.baseURI).href);
}
function option(value, text) { const node = document.createElement("option"); node.value = value; node.textContent = text; return node; }
function syncOptions(id, entries) {
  const element = $(id), previous = element.value;
  const signature = JSON.stringify(entries);
  if (element.dataset.signature === signature) return;
  element.dataset.signature = signature;
  element.replaceChildren(...entries.map(([value,text]) => option(value,text)));
  if (entries.some(([value]) => value === previous)) element.value = previous;
}
function setMode() {
  const mode = $("mode").value;
  $("upload-fields").hidden = mode === "report";
  $("report-fields").hidden = mode !== "report";
  $("generation-fields").hidden = mode === "analyze" || mode === "workflow";
  $("analysis-fields").hidden = mode !== "analyze";
  $("workflow-fields").hidden = mode !== "workflow";
  for (const id of ["width","height","attempts"]) $(id).disabled = mode === "analyze" || mode === "workflow";
  for (const id of ["workflow-rounds","workflow-tokens","workflow-time"]) $(id).disabled = mode !== "workflow";
  $("submit").replaceChildren(document.createTextNode(mode === "analyze" || mode === "workflow" ? "开始观察" : "开始生成"), Object.assign(document.createElement("span"), {textContent:"↗"}));
  updateSketches();
}
function updateSketches() {
  const source = jobs.find(job => job.id === $("source").value);
  syncOptions("sketch", [["","请选择草图方案"], ...(source?.sketches || []).map(item => [item.id, `${item.id} · ${item.name}`])]);
  const sketch = source?.sketches.find(item => item.id === $("sketch").value);
  syncOptions("alternative", [["","默认方案"], ...(sketch?.alternatives || []).map((item,index) => [String(index), `备选 ${index + 1} · ${item.reason}`])]);
  const draft = $("mode").value === "report" ? source?.files.find(file => file.name === "reference.png")?.url : uploadDataUrl;
  $("draft-preview").hidden = !draft;
  setImageSource($("draft-image"), draft);
}
function link(file, title) {
  const anchor = document.createElement("a"); anchor.href = file.url; anchor.textContent = title; anchor.download = file.name.split("/").pop(); return anchor;
}
function previewOptions(job) {
  if (job.mode !== "workflow") return job.files.filter(file => /\/candidate-[^/]+\.png$/.test(file.name)).map(file => ({key:file.url,file}));
  const state = job.details, current = state.current_candidate;
  const candidates = [current, ...reviewedCandidates(state).filter(candidate => candidate.id !== current?.id)];
  const previews = candidates.flatMap(candidate => {
    const file = workflowFile(job,candidate?.preview_path);
    return file ? [{key:candidate.id,file,candidate}] : [];
  });
  if (job.status === "gate_b" && !current && previews.length) previews.unshift({key:"",file:null,candidate:null});
  return previews;
}
function renderJob(job) {
  if (!job) return;
  const currentId = job.mode === "workflow" ? job.details.current_candidate?.id || "" : "";
  if (shown !== job.id || currentId !== lastCurrentCandidate) currentPreview = "";
  shown = job.id; lastCurrentCandidate = currentId;
  $("status").textContent = labels[job.status] || job.status; $("status").dataset.state = job.status;
  $("stop").hidden = job.status !== "running";
  $("task-prompt").textContent = job.prompt;
  $("directory").textContent = job.directory;
  $("log").textContent = job.log || (job.status === "running" ? "模型正在处理；生成过程可能暂时没有日志，可在预览区查看已渲染的候选。" : "本任务没有控制台日志。");
  const workflow = job.mode === "workflow";
  const reference = workflow ? workflowFile(job,job.details.reference_path) : job.files.find(file => file.name === "reference.png");
  image("reference", reference?.url, "reference-empty");
  const candidates = previewOptions(job);
  const selectedId = job.details.selected_candidate_id;
  const chosenPath = job.details.blackboard?.candidates?.[selectedId]?.preview_path;
  const chosenOption = workflow ? candidates.find(item => item.key === job.details.current_candidate?.id)
    : candidates.find(item => `${job.directory}/${item.file.name}` === chosenPath);
  const selectedOption = candidates.find(item => item.key === currentPreview) || chosenOption || (workflow ? candidates[0] : candidates.at(-1));
  const chosen = chosenOption?.file, preview = selectedOption?.file;
  shownCandidate = selectedOption?.candidate?.id || "";
  image("preview", preview?.url, "preview-empty");
  $("preview-empty").querySelector("p").textContent = workflow && job.status === "gate_b" && !currentId ? "本轮暂无候选" : "等待第一次渲染";
  const historical = workflow && selectedOption !== chosenOption;
  $("render-label").textContent = !preview ? "生成预览" : historical ? `${candidateLabel(job.details,selectedOption.candidate)}预览` :
    workflow && job.status === "completed" ? "人工已验收" : selectedOption === chosenOption ? "模型选定 · 待你验收" : "候选预览 · 未选定";
  $("candidates").replaceChildren(...candidates.map((item,index) => {
    const button = document.createElement("button"); button.type = "button";
    button.textContent = workflow ? candidateLabel(job.details,item.candidate) : `候选 ${index + 1}${item === chosenOption ? " · 已选定" : ""}`;
    button.setAttribute("aria-pressed", String(item === selectedOption));
    button.onclick = () => { currentPreview = item.key; renderJob(job); }; return button;
  }));
  const links = [];
  if (workflow && job.details.delivery_path) {
    const delivery = job.details.delivery_path;
    for (const [name,title] of [["shader.baked.glsl","下载单文件 GLSL"],["shader.glsl","下载基线 GLSL"],["uniforms.json","下载生效参数"],["preview.png","下载验收预览"]]) {
      const file = workflowFile(job,`${delivery}/${name}`); if (file) links.push(link(file,title));
    }
  }
  else if (preview && workflow) {
    const candidate = selectedOption.candidate;
    for (const [path,title] of [[candidate.baked_code_path,"下载单文件 GLSL"],[candidate.code_path,"下载基线 GLSL"],[candidate.render_record_path,"下载渲染参数"]]) {
      const file = workflowFile(job,path); if (file) links.push(link(file,title));
    }
    links.push(link(preview,"下载候选预览"));
  }
  else if (chosen) { const code = job.files.find(file => file.name === chosen.name.replace(/\.png$/, ".glsl")); if (code) links.push(link(code,"下载最终 GLSL")); links.push(link(chosen,"下载最终预览")); }
  else if (preview) { const code = job.files.find(file => file.name === preview.name.replace(/\.png$/, ".glsl")); if (code) links.push(link(code,"下载当前候选 GLSL")); }
  const run = job.files.find(file => /\/run.json$/.test(file.name)); if (run) links.push(link(run,"运行记录"));
  for (const file of job.files.filter(file => /\/report\/[^/]+\.(json|md)$/.test(file.name))) links.push(link(file,file.name.split("/").pop()));
  $("file-links").replaceChildren(...links);
  $("report-result").hidden = !job.report; $("report-text").textContent = job.report || "";
  $("use-report").hidden = !job.sketches.length;
  gates.render(job,job.status === "gate_b" ? selectedOption?.candidate : null);
}
async function refresh() {
  const version = ++refreshVersion;
  try {
    const latest = await api("/api/jobs");
    if (version !== refreshVersion) return;
    jobs = latest;
    if (!selected && jobs.length) selected = jobs[0].id;
    syncOptions("history", jobs.length ? jobs.map(job => [job.id, `${modes[job.mode]} · ${labels[job.status] || job.status} · ${job.id}`]) : [["","尚未开始任务"]]);
    $("history").value = selected;
    syncOptions("source", [["","请选择分析报告"], ...jobs.filter(job => job.sketches.length).map(job => [job.id, `${labels[job.status] || job.status} · ${job.prompt.slice(0,28)}`])]);
    updateSketches(); renderJob(jobs.find(job => job.id === selected));
    $("submit").disabled = submitting || jobs.some(job => ["running","settling"].includes(job.status));
  } catch (failure) { if (version === refreshVersion) error(`无法连接本地服务：${failure.message}。请确认终端中的服务仍在运行。`); }
}
$("image").addEventListener("change", async () => {
  uploadDataUrl = "";
  $("upload-label").textContent = "选择一张参考图";
  updateSketches();
  error(); const file = $("image").files[0]; if (!file) return;
  if (file.size > 12 * 1024 * 1024 || !file.name.toLowerCase().endsWith(".png")) { error("请选择不超过 12 MB 的 PNG 图片。"); return; }
  try {
    const data = await new Promise((resolve,reject) => { const reader = new FileReader(); reader.onload = () => resolve(String(reader.result)); reader.onerror = () => reject(new Error("图片读取失败")); reader.readAsDataURL(file); });
    if ($("image").files[0] !== file) return;
    uploadDataUrl = data;
    $("upload-label").textContent = file.name;
    updateSketches();
  } catch (failure) { if ($("image").files[0] === file) error(failure.message); }
});
$("task-form").addEventListener("submit", async (event) => {
  event.preventDefault(); error(); const mode = $("mode").value;
  if (mode !== "report" && !uploadDataUrl) { error("请先选择参考 PNG 图片。"); return; }
  if (mode === "report" && !$("sketch").value) { error("请先运行分析，再选择报告和草图方案。"); return; }
  submitting = true; $("submit").disabled = true;
  try {
    const payload = {mode,prompt:$("prompt").value,image:mode === "report" ? "" : uploadDataUrl.split(",")[1]};
    if (mode === "workflow") {
      for (const [id,key] of [["workflow-rounds","max_rounds"],["workflow-tokens","max_output_tokens"],["workflow-time","time"]]) {
        if ($(id).value !== "") payload[key] = Number($(id).value);
      }
    } else if (mode !== "analyze") {
      Object.assign(payload,{width:Number($("width").value),height:Number($("height").value),attempts:Number($("attempts").value)});
    }
    if (mode === "report") Object.assign(payload,{source:$("source").value,sketch:$("sketch").value,alternative:$("alternative").value === "" ? null : Number($("alternative").value),background:$("background").value});
    const result = await api("/api/jobs", payload);
    selected = result.id; currentPreview = "";
    await refresh();
  } catch (failure) { error(failure.message); }
  finally { submitting = false; $("submit").disabled = jobs.some(job => ["running","settling"].includes(job.status)); }
});
$("stop").onclick = async () => { $("stop").disabled = true; try { await api(`/api/stop/${selected}`, {}); await refresh(); } catch (failure) { error(failure.message); } finally { $("stop").disabled = false; } };
$("history").onchange = () => { selected = $("history").value; renderJob(jobs.find(job => job.id === selected)); };
$("mode").onchange = setMode; $("source").onchange = updateSketches; $("sketch").onchange = updateSketches;
$("use-report").onclick = () => { $("mode").value = "report"; $("source").value = selected; setMode(); $("prompt").value = ""; $("prompt").focus(); };
const gates = window.SDGates.mount($("classic-gates"), {
  getJob: () => jobs.find(job => job.id === selected),
  getViewedId: () => shownCandidate,
  isBusy: () => jobs.some(job => ["running","settling"].includes(job.status)),
  isShowing, post: api, refresh,
});
async function poll() { await refresh(); window.setTimeout(poll,1500); }
setMode(); poll();
