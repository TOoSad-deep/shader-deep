// 新建运行只提交用户选定的材料。服务端校验正式包、固定图片与门禁版本。
(() => {
  "use strict";
  const live = () => window.SDLive;
  const defaultWorkflowPrompt = "按参考图复刻整张图";
  const modes = {
    workflow: "完整工作流", analyze: "全图观察", plan: "从观察包规划",
    planned: "从规划方案生成", report: "从历史五库任务生成", generate: "从 PNG 直接生成", review: "独立视觉评审",
    import: "导入 CLI 报告包", glsl: "打开 GLSL 文件",
  };
  const dimensions = [
    ["content", "画面中的元素及数量与参考一致"], ["layout", "位置、比例和层次与参考一致"],
    ["shape", "轮廓、曲率与边缘过渡符合参考"], ["color", "色相、亮度与渐变符合参考"],
    ["surface", "高光、透明与表面纹理符合参考"], ["relations", "元素之间的遮挡与衔接符合参考"],
  ];
  const packageLimit = 24 * 1024 * 1024;
  const imageLimit = 12 * 1024 * 1024;
  let dialog;
  let selectedPackages = [];
  let packageListKey = "";
  let submitting = false;
  let requestId = "";
  const previews = new Map();
  function releasePreviews() {
    for (const url of previews.values()) URL.revokeObjectURL(url);
    previews.clear();
  }
  const el = id => dialog.querySelector("#" + id);

  function option(value, text) { return new Option(text, value); }
  function field(id, label, control) {
    return '<div class="field"><label for="' + id + '">' + label + '</label>' + control + '</div>';
  }
  function promptField(mode) {
    if (["import", "glsl", "planned", "review"].includes(mode)) return "";
    const workflow = mode === "workflow";
    const hint = workflow ? "留空即" + defaultWorkflowPrompt + "。例如：优先还原边缘高光。" : "例如：复刻参考图中玻璃球的轮廓与粉色边缘光。";
    return field("nr-prompt", workflow ? "补充要求（可选）" : "本次要求",
      '<textarea id="nr-prompt" rows="3" maxlength="8000"' + (workflow ? "" : " required") + ' placeholder="' + hint + '"></textarea>');
  }
  function num(id, title, min, max, step = "1", hint = "沿用任务默认") {
    return field(id, title, '<input type="number" id="' + id + '" min="' + min + '" max="' + max + '" step="' + step + '" placeholder="' + hint + '">');
  }
  const packageMode = mode => ["plan", "planned", "report"].includes(mode);
  const sketchMode = mode => mode === "planned" || mode === "report";
  const canUseLegacyReport = job => job.analysis_protocol === "five_libraries_v1" && Boolean(job.sketches?.length);
  const selectedPackage = () => selectedPackages[el("nr-source")?.value];
  function error(message) {
    el("nr-error").textContent = message;
    el("nr-error").hidden = !message;
  }
  function markChanged() { requestId = ""; error(""); }

  function imageFields(prefix, label) {
    const fileId = prefix === "reference" ? "nr-file-input" : "nr-rendered-file";
    return field("nr-" + prefix + "-source", label,
      '<select id="nr-' + prefix + '-source"></select><div class="dropzone" id="nr-' + prefix + '-drop">' +
      '<div class="dropzone-preview"><img id="nr-' + prefix + '-thumb" alt="所选' + label + '" hidden></div>' +
      '<input id="' + fileId + '" aria-label="上传' + label + '" type="file" accept="image/png,.png"></div>');
  }
  function populateImages(prefix) {
    const select = el("nr-" + prefix + "-source");
    if (!select) return;
    refreshImages(prefix);
    const input = el(prefix === "reference" ? "nr-file-input" : "nr-rendered-file");
    const preview = el("nr-" + prefix + "-thumb");
    const drop = el("nr-" + prefix + "-drop");
    function update() {
      const old = previews.get(prefix);
      if (old) URL.revokeObjectURL(old);
      previews.delete(prefix);
      input.hidden = !!select.value;
      const file = input.files[0];
      if (!select.value && file && file.size <= imageLimit) previews.set(prefix, URL.createObjectURL(file));
      const url = select.value || previews.get(prefix);
      preview.hidden = !url;
      if (url) preview.src = url; else preview.removeAttribute("src");
    }
    select.onchange = input.onchange = update;
    drop.ondragover = e => { e.preventDefault(); drop.classList.add("dragover"); };
    drop.ondragleave = () => drop.classList.remove("dragover");
    drop.ondrop = e => {
      e.preventDefault();
      drop.classList.remove("dragover");
      if (e.dataTransfer.files.length !== 1) return error("每次请选择一张 PNG。");
      select.value = "";
      input.files = e.dataTransfer.files;
      markChanged();
      update();
    };
  }

  function refreshImages(prefix) {
    const select = el("nr-" + prefix + "-source");
    if (!select) return;
    const rows = [["", "上传 PNG · 最大 12 MB"]];
    for (const job of live().jobs) {
      for (const file of job.files || []) {
        if (file.name.endsWith(".png") && file.url.startsWith("/files/")) {
          rows.push([file.url, (job.name || job.id) + " · " + file.name]);
        }
      }
    }
    const previous = select.selectedOptions[0];
    if (previous?.value.startsWith("/canvas-files/")) rows.push([previous.value, previous.text]);
    if (rows.length === select.length && rows.every(([value,text],i) => select.options[i].value === value && select.options[i].text === text)) return;
    select.replaceChildren(...rows.map(([value,text]) => option(value, text)));
    if (previous && rows.some(([value]) => previous.value === value)) select.value = previous.value;
    else select.onchange?.();
  }

  function renderFields(upstream = {}) {
    releasePreviews();
    selectedPackages = [];
    packageListKey = "";
    const mode = el("nr-mode").value;
    const hasImage = ["workflow", "generate", "analyze", "review"].includes(mode);
    const hasBudget = mode === "workflow" || mode === "generate" || packageMode(mode);
    const sizeHint = mode === "report" ? "沿用报告原图" : "沿用任务默认";
    const template = [
      hasImage ? imageFields("reference", "参考 PNG") : "",
      mode === "review" ? imageFields("rendered", "待评审的渲染 PNG") : "",
      packageMode(mode) ? field("nr-source", mode === "report" ? "历史五库任务" : "上游已发布报告包", '<select id="nr-source"></select>') : "",
      sketchMode(mode) ? field("nr-sketch", mode === "report" ? "草图方案" : "整图方案", '<select id="nr-sketch"></select>') +
        field("nr-alt", "局部备选", '<select id="nr-alt"></select><p id="nr-composition" class="tiny"></p>') : "",
      mode === "report" ? field("nr-background", "背景要求", '<input id="nr-background" maxlength="1000" value="透明" required>') : "",
      mode === "import" ? field("nr-import-dir", "已发布报告目录", '<input id="nr-import-dir" type="file" webkitdirectory multiple><p class="tiny">选择包含 manifest.json 的观察包或规划包。文件保存在本机；整体上限为 24 MB。</p>') : "",
      mode === "glsl" ? field("nr-glsl", "Shader 源文件", '<input id="nr-glsl" type="file" accept=".glsl,.frag,.fs,text/plain">') : "",
      promptField(mode),
      mode === "review" ? field("nr-review", "评审任务 JSON", '<textarea id="nr-review" rows="14" spellcheck="false" required></textarea><p class="tiny">可编辑范围、目标、六维检查项和局部像素区域。两张图片按这份标准独立评审。</p>') : "",
      mode === "glsl" ? "" : field("nr-name", "运行名称（可选）", '<input id="nr-name" maxlength="160">'),
      mode === "workflow" ? '<details class="accordion"><summary>门禁设置（可选）</summary><div class="accordion-body">' +
        '<label><input id="nr-strict-adoption" type="checkbox"> 严格采用。有差异、回归或缺证时填写人工采用理由。</label>' +
        '<label><input id="nr-autonomous" type="checkbox"> 自主推进。在本次预算内执行可自动判断的步骤，交付仍由人确认。</label>' +
        '</div></details>' : "",
      hasBudget ? '<details class="accordion"><summary>渲染条件与预算</summary><div class="accordion-body">' +
        (mode === "workflow" ? '<div class="field-grid-2">' +
          num("nr-scene-attempts", "每轮整图最多渲染次数", 1, "", "1", "默认 64") +
          num("nr-model-calls", "工作流模型调用总额度", 1, "", "1", "默认 100") +
          num("nr-rounds", "最多工作流轮数", 1, 5) + num("nr-tokens", "输出 token 总预算", 1, "") + '</div>' : '') +
        (mode !== "workflow" ? '<div class="field-grid-2">' + num("nr-width", "宽度", 1, 2048, "1", sizeHint) + num("nr-height", "高度", 1, 2048, "1", sizeHint) + '</div>' : '') +
        num("nr-time", "渲染时刻（秒）", "", "", "any") +
        (mode === "generate" || sketchMode(mode) ? num("nr-attempts", "最多渲染次数", 1, 10) : "") +
        (mode !== "plan" ? '<label><input id="nr-memory" type="checkbox"' + (mode === "workflow" ? " checked" : "") + '> 启用按需视觉记忆</label>' : '') +
        '</div></details>' : "",
    ];
    el("nr-fields").innerHTML = template.join("");
    const hints = {
      workflow: "观察和规划完成后，工作流停在门禁 A 等待确认。",
      import: "校验包内文件后登记到运行历史。",
      planned: "生成继承上游包中的参考图、用户要求和渲染条件。",
      review: "参考与渲染只提交给独立评审。",
      glsl: "源文件在当前浏览器的 GLSL 沙盒打开。",
    };
    el("nr-hint").textContent = hints[mode] || "";
    el("nr-submit").textContent = mode === "import" ? "导入报告包" : mode === "glsl" ? "打开 GLSL 沙盒" : "启动运行";
    el("nr-submit").disabled = false;
    if (hasImage) populateImages("reference");
    if (mode === "review") {
      populateImages("rendered");
      el("nr-review").value = JSON.stringify({
        protocol: "visual_review_v2", scope: "scene", target: "整张参考图", requirements: "核对整图复现效果",
        dimensions: dimensions.map(([id, check]) => ({id, required_checks: [check]})),
      }, null, 2);
    }
    if (packageMode(mode)) populatePackages(mode, upstream);
  }

  function packageSources(mode) {
    if (mode === "report") {
      // 历史任务已有校验过的草图索引，按任务 ID 绑定旧报告。
      return live().jobs.filter(canUseLegacyReport).map(job => ({job, pkg:{path:"", sketches:job.sketches}}));
    }
    const protocol = mode === "plan" ? "scene_observations_v1" : "scene_planning_v1";
    return live().jobs.flatMap(job => (job.packages || []).filter(pkg => pkg.protocol === protocol).map(pkg => ({job, pkg})));
  }

  function populatePackages(mode, upstream) {
    const packages = packageSources(mode);
    const key = JSON.stringify(packages.map(({job,pkg}) => [job.id, job.name, pkg.path, pkg.sketches]));
    if (key === packageListKey) return;
    packageListKey = key;
    const previous = selectedPackage();
    const previousSketch = el("nr-sketch")?.value;
    const previousAlt = el("nr-alt")?.value;
    selectedPackages = packages;
    const select = el("nr-source");
    select.replaceChildren();
    if (mode === "report" && packages.length) select.add(option("", "请选择历史五库任务"));
    for (const [i, {job, pkg}] of packages.entries()) {
      select.add(option(String(i), [job.name || job.id, pkg.path].filter(Boolean).join(" · ")));
      if ((upstream?.source === job.id && (!upstream.source_package || upstream.source_package === pkg.path)) ||
          (previous?.job.id === job.id && previous.pkg.path === pkg.path)) select.value = String(i);
    }
    if (!packages.length) {
      select.add(option("", "暂无可用报告包"));
      el("nr-hint").textContent = mode === "report" ? "此工作台暂无可用的历史五库任务。独立报告目录可使用命令行 --report。" :
        "先运行" + (mode === "plan" ? "全图观察" : "规划") + "，或从本机导入已发布的报告包。";
      el("nr-submit").disabled = true;
      if (sketchMode(mode)) populateSketches();
      return;
    }
    el("nr-submit").disabled = submitting;
    el("nr-hint").textContent = mode === "report" ? "使用历史报告保存的参考图，选择草图后填写本次生成要求。" :
      mode === "planned" ? "生成继承上游包中的参考图、用户要求和渲染条件。" : "";
    if (sketchMode(mode)) {
      select.onchange = () => populateSketches();
      const preserve = previous && selectedPackage()?.job.id === previous.job.id && selectedPackage()?.pkg.path === previous.pkg.path;
      populateSketches(preserve ? previousSketch : "", preserve ? previousAlt : "");
    }
  }

  function populateSketches(previousSketch = "", previousAlt = "") {
    const sketches = selectedPackage()?.pkg.sketches || [];
    const select = el("nr-sketch");
    select.replaceChildren(...sketches.map(s => option(s.id, s.id + " · " + s.name)));
    if (sketches.some(s => s.id === previousSketch)) select.value = previousSketch;
    const update = () => {
      const s = sketches[select.selectedIndex];
      el("nr-alt").replaceChildren(option("", "默认方案"), ...(s?.alternatives || []).map((a, i) => option(String(i), a.reason || "备选 " + (i + 1))));
      el("nr-composition").textContent = [s?.composition, ...(s?.gaps || []).map(g => g.description)].filter(Boolean).join(" · ");
      el("nr-submit").disabled = !s;
    };
    select.onchange = update;
    update();
    if ([...el("nr-alt").options].some(o => o.value === previousAlt)) el("nr-alt").value = previousAlt;
  }

  function refreshSources() {
    if (!dialog?.open || submitting) return;
    const mode = el("nr-mode").value;
    if (packageMode(mode)) populatePackages(mode);
    else {
      refreshImages("reference");
      refreshImages("rendered");
    }
  }

  function encode(blob) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(new Error("文件读取失败，请重新选择。"));
      reader.onload = () => resolve(reader.result.slice(reader.result.indexOf(",") + 1));
      reader.readAsDataURL(blob);
    });
  }
  async function imageInput(prefix) {
    const select = el("nr-" + prefix + "-source");
    let file = el(prefix === "reference" ? "nr-file-input" : "nr-rendered-file").files[0];
    if (select.value) {
      const response = await fetch(select.value);
      if (!response.ok) throw new Error("所选历史 PNG 无法读取，请刷新运行列表。");
      file = await response.blob();
    }
    if (!file || file.size > imageLimit) throw new Error("请选择不超过 12 MB 的 PNG 图片。");
    return encode(file);
  }

  async function packageInput() {
    const files = Array.from(el("nr-import-dir").files);
    if (!files.length) throw new Error("请选择一个已发布的报告包目录。");
    const content = files.filter(f => !f.webkitRelativePath.split("/").some(part => part.startsWith(".")));
    if (content.length > 32 || content.reduce((n, f) => n + f.size, 0) > packageLimit) throw new Error("请选择不超过 24 MB 的单个报告包。");
    const entries = [];
    for (const file of content) entries.push([file.webkitRelativePath.split("/").slice(1).join("/"), await encode(file)]);
    return Object.fromEntries(entries);
  }

  async function payload(mode) {
    const input = el("nr-prompt");
    const prompt = input?.value.trim();
    if (input?.required && !prompt) throw new Error("请填写本次运行要求。");
    const body = {mode, name: el("nr-name")?.value.trim() || "", prompt: prompt || (mode === "workflow" ? defaultWorkflowPrompt : modes[mode])};
    if (el("nr-reference-source")) body.image = await imageInput("reference");
    if (mode === "review") {
      try { body.review_task = JSON.parse(el("nr-review").value); }
      catch { throw new Error("评审任务 JSON 格式有误。"); }
      body.prompt = body.review_task?.requirements || body.prompt;
      body.rendered = await imageInput("rendered");
    }
    if (packageMode(mode)) {
      const source = selectedPackage();
      if (!source) throw new Error("请选择可用的上游报告。");
      const {job, pkg} = source;
      body.source = job.id;
      if (pkg.path) body.source_package = pkg.path;
      if (sketchMode(mode)) {
        body.sketch = el("nr-sketch").value;
        if (!body.sketch) throw new Error("请选择草图方案。");
        if (el("nr-alt").value !== "") body.alternative = Number(el("nr-alt").value);
      }
      if (mode === "planned") body.prompt = pkg.prompt || body.prompt;
      if (mode === "report") {
        body.background = el("nr-background").value.trim();
        if (!body.background) throw new Error("请填写背景要求。");
      }
    }
    for (const [id, key] of [["scene-attempts", "max_scene_attempts"], ["model-calls", "max_model_calls"], ["rounds", "max_rounds"], ["tokens", "max_output_tokens"], ["time", "time"], ["width", "width"], ["height", "height"], ["attempts", "attempts"]]) {
      const input = el("nr-" + id);
      if (input && input.value !== "") body[key] = input.valueAsNumber;
    }
    if (el("nr-memory")) body.visual_memory = el("nr-memory").checked;
    if (el("nr-strict-adoption")?.checked) body.strict_adoption = true;
    if (el("nr-autonomous")?.checked) body.autonomous = true;
    if (mode === "import") body.package_files = await packageInput();
    body.client_request_id = requestId ||= crypto.randomUUID();
    return body;
  }

  async function submit(event) {
    event.preventDefault();
    if (submitting) return;
    const mode = el("nr-mode").value;
    submitting = true;
    el("nr-submit").disabled = true;
    try {
      if (mode === "glsl") {
        const file = el("nr-glsl").files[0];
        if (!file || file.size > 1024 * 1024) throw new Error("请选择不超过 1 MB 的 GLSL 源文件。");
        window.SDLAB.openSource(await file.text(), file.name);
        dialog.close();
        return;
      }
      const job = await live().post("/api/jobs", await payload(mode));
      dialog.close();
      live().navigate("studio");
      live().select(job.id);
      try { await live().refresh(); live().select(job.id); }
      catch { live().toast("任务已提交，正在等待运行列表刷新。"); }
    } catch (err) {
      error(err.message || String(err));
      if (packageMode(mode)) {
        try { await live().refresh(); }
        catch { /* 保留提交错误与表单，后台轮询会重试任务目录。 */ }
      }
    } finally {
      submitting = false;
      if (dialog.open) {
        refreshSources();
        const currentMode = el("nr-mode").value;
        el("nr-submit").disabled = packageMode(currentMode) &&
          (!selectedPackage() || (sketchMode(currentMode) && !el("nr-sketch").value));
      }
    }
  }

  function init(node) {
    dialog = node;
    dialog.innerHTML = '<form class="dialog-shell" id="nr-form">' +
      '<header class="dialog-head"><h2 id="new-run-title">新建运行</h2><button type="button" class="icon-btn" data-close-new aria-label="关闭">×</button></header>' +
      '<div class="dialog-body">' + field("nr-mode", "运行方式", '<select id="nr-mode"></select>') +
      '<p id="nr-hint" class="tiny"></p><div id="nr-fields"></div><p class="form-error" id="nr-error" role="alert" hidden></p></div>' +
      '<footer class="dialog-foot"><span class="tiny">模型运行沿用服务端配置与预算</span><button type="button" class="btn secondary" data-close-new>取消</button>' +
      '<button type="submit" class="btn primary" id="nr-submit">启动运行</button></footer></form>';
    el("nr-mode").replaceChildren(...Object.entries(modes).map(([value, text]) => option(value, text)));
    el("nr-form").onsubmit = submit;
    window.addEventListener("studio:update", refreshSources);
    dialog.addEventListener("input", markChanged);
    dialog.addEventListener("close", releasePreviews);
    el("nr-mode").onchange = () => { markChanged(); renderFields(); };
    for (const close of dialog.querySelectorAll("[data-close-new]")) close.onclick = () => { if (!submitting) dialog.close(); };
    dialog.addEventListener("cancel", e => { if (submitting) e.preventDefault(); });
  }

  function open(upstream = {}) {
    if (submitting || !dialog) return;
    el("nr-mode").value = modes[upstream.mode] ? upstream.mode : "workflow";
    markChanged();
    renderFields(upstream);
    if (!dialog.open) dialog.showModal();
  }
  function openReview({referenceUrl, candidateUrl, title, reviewTask} = {}) {
    if (submitting || !dialog) return;
    open({mode: "review"});
    for (const [prefix, raw] of [["reference", referenceUrl], ["rendered", candidateUrl]]) {
      if (!raw) continue;
      const url = new URL(raw, location.origin);
      if (url.origin !== location.origin || !/^\/(?:files|canvas-files)\//.test(url.pathname)) continue;
      const select = el("nr-" + prefix + "-source");
      if (!Array.from(select.options).some(o => o.value === url.pathname)) {
        select.add(option(url.pathname, (title || "画布") + (prefix === "reference" ? " · 参考图" : " · 渲染图")));
      }
      select.value = url.pathname;
      select.onchange();
    }
    el("nr-name").value = title || "";
    if (reviewTask) el("nr-review").value = JSON.stringify(reviewTask, null, 2);
  }
  window.SDNEWRUN = {init, open, openReview, canUseLegacyReport};
})();
