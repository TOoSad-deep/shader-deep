"use strict";

window.SDLAB = (function () {
  const example = `uniform float uStrength; // min=0 max=1 default=0.85
void mainImage(out vec4 fragColor, in vec2 fragCoord) {
    vec2 uv = fragCoord / iResolution.xy;
    fragColor = vec4(uv.x * uStrength, uv.y * uStrength, 0.6, 1.0);
}`;
  const state = {
    labCode: example, labTitle: "渐变示例", labWidth: 512, labHeight: 512,
    referenceUrl: "", labCompareMode: "side", labBg: "grid", labOrigin: null,
  };
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
  const toast = (message) => window.SDLive.toast(message);

  let baseline = null; // 保留候选实际参数与原始代码, 供回传门禁时核对.
  let compiledCode = null;
  let openSequence = 0;
  let referenceSequence = 0;
  let uploadedReference = null;
  let sourcesKey = null;
  let frameReady = false;
  let root = null;
  let gl = null;
  let glCanvas = null;
  let diffCanvas = null;
  let wipeCanvas = null;
  let program = null;
  let resolutionLocation = null;
  let timeLocation = null;
  let uniformLocations = new Map();
  let uniforms = [];
  let refImage = null;
  let refOffCanvas = null;
  let refOffCtx = null;
  let cachedRefPixels = null; // { src, w, h, data }
  let lastMetricsTs = 0;
  let tabTrapped = true;
  let animPlaying = false;
  let rafId = null;
  let currentTime = 0.0;
  let wipeSplit = 0.5;
  let lastTs = 0;
  let compileTimer = null;
  let errorLine = null;
  let latestMetrics = null; // { mae, dLuma }

  const VERTEX_SRC = `#version 300 es
void main() {
    vec2 position = vec2(float((gl_VertexID << 1) & 2), float(gl_VertexID & 2));
    gl_Position = vec4(position * 2.0 - 1.0, 0.0, 1.0);
}`;

  function wrapFragment(code) {
    return `#version 300 es
precision highp float;
precision highp int;
uniform vec3 iResolution;
uniform float iTime;
out vec4 rendererFragColor;
#line 1
${code}
void main() {
    mainImage(rendererFragColor, gl_FragCoord.xy);
}`;
  }

  // 跳过注释与预处理指令, 保留源文件偏移以便烘焙时只替换真实声明.
  function declarations(code) {
    const mask = code.replace(/\/\*[\s\S]*?\*\/|\/\/[^\r\n]*|^[ \t]*#[^\r\n]*(?:\\\r?\n[^\r\n]*)*/gm,
      (part) => part.replace(/[^\r\n]/g, " "));
    const re = /\buniform\s+(?:(lowp|mediump|highp)\s+)?(float|vec[234])\s+([a-zA-Z_]\w*)\s*;/g;
    return Array.from(mask.matchAll(re), (match) => {
      const [text, precision, type, name] = match;
      const end = match.index + text.length;
      const comment = code.slice(end).match(/^[ \t]*\/\/([^\r\n]*)/)?.[1] || "";
      return {type, name, precision, start: match.index, end, comment};
    }).filter(({name}) => name !== "iResolution" && name !== "iTime");
  }

  function annotation(comment, key) {
    const raw = comment.match(new RegExp("\\b" + key + "\\s*=\\s*([-+0-9.eE]+(?:\\s*,\\s*[-+0-9.eE]+)*)"))?.[1];
    if (raw === undefined) return null;
    const parts = raw.split(",").map(Number);
    return parts.every(Number.isFinite) ? parts : null;
  }

  function components(value, length) {
    const parts = Array.isArray(value) ? value : [value];
    return parts.length === length && parts.every(Number.isFinite) ? parts : null;
  }

  function parseUniforms(code) {
    const record = baseline?.record;
    return declarations(code).map(({name, type, comment}) => {
      const count = type === "float" ? 1 : Number(type.slice(3));
      const spec = record?.parameter_specs?.find((item) => item.name === name && item.type === type);
      const component = (k, fallback) => components(spec?.[k], count) ?? annotation(comment, k) ?? Array(count).fill(fallback);
      const expand = (arr) => Array.from({length: count}, (_, i) => arr[i] ?? arr[0]);
      const rendered = components(record?.render?.uniforms?.[name], count);
      const initial = rendered ?? expand(component("default", 0));
      const lows = expand(component("min", 0));
      const highs = expand(component("max", 1));
      // 未提供范围的手写代码仍允许编辑起始值超出 0..1 的参数.
      const lower = lows.map((n, i) => Math.min(n, initial[i]));
      const upper = highs.map((n, i) => Math.max(n, initial[i]));
      const value = count === 1 ? initial[0] : initial;
      return {name, type, count, min: count === 1 ? lower[0] : lower,
        max: count === 1 ? upper[0] : upper, value: structuredClone(value), defaultValue: structuredClone(value)};
    });
  }

  function bakeUniformsToGlsl(code, specs) {
    const byName = new Map(specs.map((u) => [u.name, u]));
    const literal = (v) => {
      const text = String(v);
      return /[e.]/i.test(text) ? text : text + ".0";
    };
    for (const declaration of declarations(code).reverse()) {
      const {type, name, precision, start, end} = declaration;
      const u = byName.get(name);
      const rhs = u.count === 1 ? literal(u.value) : type + "(" + u.value.map(literal).join(", ") + ")";
      code = code.slice(0, start) + `const ${precision ? precision + " " : ""}${type} ${name} = ${rhs};` + code.slice(end);
    }
    return code;
  }

  function download(blob, name) {
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = name;
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function rgbToHex(arr) {
    return "#" + arr.slice(0, 3).map((v) => Math.round(Math.min(1, Math.max(0, v)) * 255).toString(16).padStart(2, "0")).join("");
  }
  function hexToRgb(hex) {
    const n = parseInt(hex.slice(1), 16);
    return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
  }

  function modifiedUniforms() {
    return uniforms.filter((u) => JSON.stringify(u.value) !== JSON.stringify(u.defaultValue));
  }

  function handBack(route) {
    const org = state.labOrigin;
    if (!org || !frameReady || compiledCode !== state.labCode) return;
    stopPlay();
    drawFrame();
    const changed = modifiedUniforms();
    const parameterNames = route === "numeric_tuning" ? changed.map((u) => u.name) : [];
    const measurements = latestMetrics
      ? `参考图对比 RGB MAE ${latestMetrics.mae}/255、平均绝对亮度差 ${latestMetrics.dLuma}/255、平均透明度差 ${latestMetrics.dAlpha}/255`
      : "未测量参考图误差";
    const changes = changed.map((u) => `${u.name}=${JSON.stringify(u.value)}`).join(", ");
    const notes = [`沙盒试调 ${org.candidateId}，${glCanvas.width}×${glCanvas.height}，t=${currentTime.toFixed(2)} 秒`,
      measurements, changes, state.labCode === baseline.code ? "" : "沙盒中已手动编辑该候选代码",
      route === "code_structure" ? "请求复核着色器结构" : "请求针对上述参数执行数值调优"].filter(Boolean);
    try {
      window.SDSTUDIO.prefillRevision({...org, route, parameterNames, reason: notes.join("。")});
    } catch (error) { toast(error.message || "无法回填当前门禁，请核对任务状态"); }
  }

  function renderOriginBanner() {
    if (!root) return;
    const host = root.querySelector("#lab-origin-slot");
    const org = state.labOrigin;
    if (!org) { host.replaceChildren(); return; }
    const returnDraft = org.jobId && org.candidateId && Number.isInteger(org.expectedRevision);
    host.innerHTML = `
      <div class="lab-origin-banner">
        <div><strong>${esc(state.labTitle)}</strong>
          <span class="tiny mono">${modifiedUniforms().length} 项参数已调</span></div>
        <div class="inspector-toolbar-group">
          ${returnDraft ? `<button type="button" class="btn xs primary" id="lab-return-tuning">带回调参建议</button>
          <button type="button" class="btn xs secondary" id="lab-return-structure">带回结构修订建议</button>` : ""}
          <button type="button" class="btn xs secondary" id="lab-return-plain">${org.fromCanvas ? "返回画布" : "返回运行"}</button>
        </div>
      </div>`;
    if (returnDraft) {
      const ready = frameReady && compiledCode === state.labCode && state.referenceUrl === org.referenceUrl;
      const tuning = host.querySelector("#lab-return-tuning");
      tuning.disabled = !ready || !modifiedUniforms().length || state.labCode !== baseline.code;
      tuning.onclick = () => handBack("numeric_tuning");
      const structure = host.querySelector("#lab-return-structure");
      structure.disabled = !ready;
      structure.onclick = () => handBack("code_structure");
    }
    host.querySelector("#lab-return-plain").onclick = () => {
      if (org.jobId) window.SDLive.select(org.jobId);
      window.SDLive.navigate(org.fromCanvas ? "canvas" : "studio");
    };
  }

  function updateGutter() {
    if (!root) return;
    const codeEl = root.querySelector("#lab-code");
    const gutter = root.querySelector("#lab-gutter");
    const count = Math.max(1, codeEl.value.split("\n").length);
    let html = "";
    for (let i = 1; i <= count; i++) {
      html += `<div class="${errorLine === i ? "err-line" : ""}">${i}</div>`;
    }
    gutter.innerHTML = html;
    gutter.scrollTop = codeEl.scrollTop;
  }

  // 草稿仅供同一标签页刷新恢复。PNG 独立存储, 编辑代码不需要重复写入图片。
  const draftKey = "shader-deep-lab-draft-v1";
  const refCache = "shader-deep-lab-references-v1";
  function saveDraft() {
    if (!root) return;
    const usesUpload = uploadedReference && state.referenceUrl === uploadedReference.url;
    try {
      sessionStorage.setItem(draftKey, JSON.stringify({
        code: state.labCode, title: state.labTitle, origin: state.labOrigin, baseline,
        reference: usesUpload ? null : state.referenceUrl,
        localReference: usesUpload ? {name: uploadedReference.name, stamp: uploadedReference.stamp} : null,
        width: state.labWidth, height: state.labHeight, sizeMode: root.querySelector("#lab-size-select").value,
        time: currentTime, values: uniforms.map(({name,type,value}) => ({name,type,value})),
        compare: state.labCompareMode, background: state.labBg, split: wipeSplit,
      }));
    } catch { toast("浏览器未能保存沙盒草稿, 请导出需要的 GLSL。"); }
  }

  function referenceKey() {
    let key = sessionStorage.getItem(draftKey + "-ref");
    if (!key) {
      key = crypto.randomUUID();
      sessionStorage.setItem(draftKey + "-ref", key);
    }
    return new URL("/lab-local-ref/" + encodeURIComponent(key), location.origin).href;
  }

  function readDraft() {
    try {
      const draft = JSON.parse(sessionStorage.getItem(draftKey));
      if (!draft || typeof draft.code !== "string" || typeof draft.title !== "string") return null;
      if (![draft.width,draft.height].every(n => Number.isInteger(n) && n > 0 && n <= 4096)) return null;
      if (draft.reference && new URL(draft.reference, location.origin).origin !== location.origin) return null;
      return draft;
    } catch { return null; }
  }

  async function restoreReference({name, stamp}) {
    const generation = referenceSequence;
    try {
      const cache = await caches.open(refCache);
      const response = await cache.match(referenceKey());
      if (!response || response.headers.get("X-Studio-Reference") !== stamp) throw new Error();
      const file = await response.blob();
      if (generation !== referenceSequence) return;
      uploadedReference = {name, stamp, url: URL.createObjectURL(file)};
      state.referenceUrl = uploadedReference.url;
      render();
      await loadRefImage(state.referenceUrl);
    } catch {
      if (generation === referenceSequence) toast("已恢复 GLSL 草稿, 请重新选择本地参考图。");
    }
  }

  function restoreDraft(draft) {
    state.labCode = draft.code;
    state.labTitle = draft.title;
    state.labOrigin = draft.origin;
    state.referenceUrl = draft.reference || "";
    baseline = draft.baseline;
    uniforms = Array.isArray(draft.values) ? draft.values : [];
    currentTime = Number.isFinite(draft.time) ? draft.time : 0;
    setNativeSize(draft.width, draft.height);
    root.querySelector("#lab-code").value = state.labCode;
    const slider = root.querySelector("#lab-time-slider");
    slider.min = String(Math.min(0, currentTime));
    slider.max = String(Math.max(10, currentTime));
    slider.value = String(currentTime);
    root.querySelector("#lab-time-val").textContent = currentTime.toFixed(2) + " s";
    if (["512x512", "640x360"].includes(draft.sizeMode)) {
      root.querySelector("#lab-size-select").value = draft.sizeMode;
      resizeCanvas(...draft.sizeMode.split("x").map(Number));
    }
    if (["single", "side", "wipe", "diff4"].includes(draft.compare)) {
      state.labCompareMode = draft.compare;
      root.querySelectorAll("[data-lab-cmp]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.labCmp === draft.compare)));
    }
    if (["grid", "dark", "black", "white"].includes(draft.background)) {
      root.querySelector(`[data-lab-bg="${draft.background}"]`).click();
    }
    if (Number.isFinite(draft.split)) {
      wipeSplit = Math.min(1, Math.max(0, draft.split));
      root.querySelector("#lab-wipe-slider").value = String(Math.round(wipeSplit * 100));
    }
  }

  function initDom(container) {
    if (root === container) return;
    root = container;
    root.innerHTML = `
      <div style="display:flex;flex-direction:column;height:100%;overflow:hidden">
        <div id="lab-origin-slot"></div>
        <div class="lab-shell" style="flex:1;min-height:0">
          <section class="lab-editor-col">
            <div class="lab-toolbar">
              <div class="inspector-toolbar-group">
                <strong style="font-size:13px">GLSL ES 3.00</strong>
                <strong class="tiny" id="lab-source-title"></strong>
                <button type="button" class="btn xs secondary" id="lab-choose-file">导入 GLSL</button>
                <input type="file" id="lab-file" accept=".glsl,.frag,.fs,text/plain" hidden>
              </div>
              <div class="inspector-toolbar-group">
                <button type="button" class="btn xs primary" id="lab-compile">编译并渲染</button>
                <button type="button" class="btn xs secondary" id="lab-export-baked">烘焙 const 单文件</button>
                <button type="button" class="btn xs secondary" id="lab-export-uniforms">导出 uniforms.json</button>
              </div>
            </div>
            <div class="lab-code-wrap">
              <div class="lab-gutter" id="lab-gutter" aria-hidden="true"></div>
              <textarea id="lab-code" class="lab-textarea" spellcheck="false" aria-label="GLSL 源码编辑器">${esc(state.labCode)}</textarea>
            </div>
            <div id="lab-compile-status" class="lab-compile-bar ok">
              <span id="lab-compile-msg" role="status">等待编译…</span>
              <button type="button" class="text-btn" id="lab-jump-err" hidden>定位错误行</button>
              <span class="tiny mono">Tab 缩进（Esc 后按 Tab 移出） · #line 1</span>
            </div>
          </section>

          <section class="lab-preview-col">
            <div class="lab-stage">
              <div class="card-head">
                <div class="inspector-toolbar-group">
                  <h2>实时 WebGL2 画布 <span class="tiny mono" id="lab-res-label">${state.labWidth} × ${state.labHeight}</span></h2>
                  <span class="lab-metric-pill" id="lab-metric-pill" title="与参考图的实时全图像素平均绝对误差">MAE — · |ΔL| —</span>
                </div>
                <div class="inspector-toolbar-group">
                  <div class="seg" id="lab-compare-seg" role="group" aria-label="对比模式">
                    <button type="button" data-lab-cmp="single" aria-pressed="${state.labCompareMode === "single"}">仅画布</button>
                    <button type="button" data-lab-cmp="side" aria-pressed="${state.labCompareMode === "side"}">并排</button>
                    <button type="button" data-lab-cmp="wipe" aria-pressed="${state.labCompareMode === "wipe"}">卷帘</button>
                    <button type="button" data-lab-cmp="diff4" aria-pressed="${state.labCompareMode === "diff4"}">Diff ×4</button>
                  </div>
                  <select id="lab-ref-select" aria-label="对照参考图">
                    <option value="">无参考图</option>

                  </select>
                  <button type="button" class="btn xs secondary" id="lab-choose-ref">选择参考 PNG</button>
                  <input type="file" id="lab-local-ref" accept="image/png" hidden>
                  <div class="bg-pills" role="group" aria-label="沙盒底板">
                    <button type="button" class="bg-swatch-grid" data-lab-bg="grid" aria-pressed="true" title="棋盘格"></button>
                    <button type="button" class="bg-swatch-dark" data-lab-bg="dark" aria-pressed="false" title="暗房"></button>
                    <button type="button" class="bg-swatch-black" data-lab-bg="black" aria-pressed="false" title="纯黑"></button>
                    <button type="button" class="bg-swatch-white" data-lab-bg="white" aria-pressed="false" title="纯白"></button>
                  </div>
                  <button type="button" class="btn xs secondary" id="lab-download-png">导出 PNG</button>
                </div>
              </div>

              <div class="lab-canvas-grid" id="lab-canvas-grid" style="--lab-cols:2">
                <div class="lab-canvas-box" id="lab-ref-box" data-bg="grid">
                  <span class="lab-canvas-badge">固定参考图</span>
                  <img id="lab-ref-img" alt="对照参考图">
                </div>
                <div class="lab-canvas-box" id="lab-gl-box" data-bg="grid">
                  <span class="lab-canvas-badge">实时 WebGL2 输出</span>
                  <canvas id="lab-gl-canvas" width="${state.labWidth}" height="${state.labHeight}"></canvas>
                </div>
                <div class="lab-canvas-box" id="lab-wipe-box" data-bg="grid" hidden>
                  <span class="lab-canvas-badge">左：参考图 ｜ 右：实时 WebGL2</span>
                  <canvas id="lab-wipe-canvas" width="${state.labWidth}" height="${state.labHeight}"></canvas>
                </div>
                <div class="lab-canvas-box" id="lab-diff-box" data-bg="black" hidden>
                  <span class="lab-canvas-badge">实时绝对差 ×4（参考 vs WebGL2）</span>
                  <canvas id="lab-diff-canvas" width="${state.labWidth}" height="${state.labHeight}"></canvas>
                </div>
              </div>

              <div class="wipe-bar" id="lab-wipe-bar" style="padding:4px 12px" hidden>
                <span>左 · 参考图</span>
                <input type="range" id="lab-wipe-slider" min="0" max="100" value="50" aria-label="沙盒卷帘对比">
                <span>右 · WebGL2</span>
              </div>

              <div class="inspector-status-bar" style="margin:0 10px 8px">
                <output class="pixel-read" id="lab-pixel-read">悬停画布读取图像坐标 (top-down) / fragCoord (bottom-up) 及实时像素差</output>
              </div>

              <div class="lab-time-bar">
                <button type="button" class="btn xs secondary" id="lab-play-btn">▷ 播放</button>
                <div class="keyframe-pills" role="group" aria-label="eval_times 关键帧跳点">
                  ${[0, 0.5, 1.0, 2.0].map((t) => `<button type="button" class="btn xs secondary" data-keyframe="${t}">${t.toFixed(1)}s</button>`).join("")}
                </div>
                <input type="range" id="lab-time-slider" min="0" max="10" step="0.02" value="0" aria-label="渲染时刻 iTime">
                <span class="mono" id="lab-time-val" style="min-width:60px;text-align:right">0.00 s</span>
                <select id="lab-size-select" aria-label="画布尺寸">
                  <option value="native">原图尺寸 (${state.labWidth}×${state.labHeight})</option>
                  <option value="512x512">512 × 512</option>
                  <option value="640x360">640 × 360</option>
                </select>
              </div>
            </div>

            <div class="card">
              <div class="card-head">
                <h2>外置 Uniforms 实时调参 <span class="tiny" id="lab-uniform-count">0 项</span></h2>
                <div class="inspector-toolbar-group">
                  <button type="button" class="btn xs secondary" id="lab-reset-uniforms">恢复初始参数</button>
                </div>
              </div>
              <div class="uniforms-panel" id="lab-uniforms-panel"></div>
            </div>
          </section>
        </div>
      </div>
    `;

    glCanvas = root.querySelector("#lab-gl-canvas");
    diffCanvas = root.querySelector("#lab-diff-canvas");
    wipeCanvas = root.querySelector("#lab-wipe-canvas");
    gl = glCanvas.getContext("webgl2", {
      alpha: true, premultipliedAlpha: false, antialias: false, depth: false, stencil: false, preserveDrawingBuffer: true,
    });

    document.addEventListener("keydown", (event) => {
      if (root.hidden || event.isComposing || event.altKey || event.ctrlKey || event.metaKey || document.querySelector("dialog[open]") ||
          event.target.closest("input,textarea,select,[contenteditable=true]")) return;
      const modes = ["single", "side", "wipe", "diff4"];
      const backgrounds = ["grid", "dark", "black", "white"];
      if (/^[1-4]$/.test(event.key)) root.querySelector(`[data-lab-cmp="${modes[Number(event.key) - 1]}"]`).click();
      else if (event.key.toLowerCase() === "b") {
        const next = backgrounds[(backgrounds.indexOf(state.labBg) + 1) % backgrounds.length];
        root.querySelector(`[data-lab-bg="${next}"]`).click();
      } else return;
      event.preventDefault();
    });
    glCanvas.addEventListener("webglcontextlost", (event) => {
      event.preventDefault();
      program = null;
      stopPlay();
      setStatus(false, "WebGL2 上下文已丢失，正在等待恢复");
    });
    glCanvas.addEventListener("webglcontextrestored", () => compileAndRender());
    bindEvents();
    const draft = openSequence === 0 ? readDraft() : null;
    if (draft) restoreDraft(draft);
    window.addEventListener("pagehide", saveDraft);
    renderOriginBanner();
    updateGutter();
    render();
    loadRefImage(state.referenceUrl);
    compileAndRender(!draft);
    if (draft?.localReference) void restoreReference(draft.localReference);
  }

  function bindEvents() {
    const codeEl = root.querySelector("#lab-code");
    const gutter = root.querySelector("#lab-gutter");

    codeEl.addEventListener("scroll", () => { gutter.scrollTop = codeEl.scrollTop; });
    codeEl.addEventListener("focus", () => { tabTrapped = true; });
    codeEl.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        tabTrapped = false;
        toast("已临时解锁 Tab 键，再按一次 Tab 可移出编辑器焦点");
        return;
      }
      if (e.key === "Tab" && tabTrapped) {
        e.preventDefault();
        const start = codeEl.selectionStart;
        const end = codeEl.selectionEnd;
        codeEl.value = codeEl.value.slice(0, start) + "    " + codeEl.value.slice(end);
        codeEl.selectionStart = codeEl.selectionEnd = start + 4;
        codeEdited();
        return;
      }
      if (e.key !== "Tab" && e.key !== "Shift") tabTrapped = true;
    });
    function codeEdited() {
      state.labCode = codeEl.value;
      setStatus(false, "等待编译…");
      clearTimeout(compileTimer);
      compileTimer = setTimeout(() => compileAndRender(), 300);
    }
    codeEl.addEventListener("input", codeEdited);

    root.querySelector("#lab-jump-err").addEventListener("click", () => {
      if (!errorLine) return;
      const lines = codeEl.value.split("\n");
      let offset = 0;
      for (let i = 0; i < Math.min(errorLine - 1, lines.length); i++) offset += lines[i].length + 1;
      codeEl.focus();
      codeEl.setSelectionRange(offset, offset + (lines[errorLine - 1]?.length || 0));
      codeEl.scrollTop = Math.max(0, (errorLine - 5) * 20);
    });

    root.querySelector("#lab-compile").addEventListener("click", () => compileAndRender());

    root.querySelector("#lab-choose-file").onclick = () => root.querySelector("#lab-file").click();
    root.querySelector("#lab-choose-ref").onclick = () => root.querySelector("#lab-local-ref").click();
    root.querySelector("#lab-file").addEventListener("change", async (event) => {
      const file = event.target.files[0];
      event.target.value = "";
      if (!file) return;
      if (file.size > 512 * 1024) { toast("GLSL 源文件最大为 512 KB"); return; }
      const sequence = ++openSequence;
      try {
        const code = await file.text();
        if (sequence === openSequence) openSource(code, file.name);
      } catch { toast("无法读取所选 GLSL 文件"); }
    });
    root.querySelector("#lab-local-ref").addEventListener("change", async (event) => {
      const file = event.target.files[0];
      event.target.value = "";
      if (!file) return;
      if (file.type !== "image/png" || file.size > 12 * 1024 * 1024) { toast("请选择 12 MB 以内的 PNG 文件"); return; }
      if (uploadedReference) URL.revokeObjectURL(uploadedReference.url);
      const stamp = crypto.randomUUID();
      uploadedReference = {name: file.name, stamp, url: URL.createObjectURL(file)};
      state.referenceUrl = uploadedReference.url;
      render();
      loadRefImage(state.referenceUrl, true);
      try {
        const cache = await caches.open(refCache);
        if (uploadedReference?.stamp === stamp) {
          await cache.put(referenceKey(), new Response(file, {headers: {"Content-Type":"image/png", "X-Studio-Reference":stamp}}));
        }
      } catch { toast("本机暂不能保存参考图, 刷新后需重新选择图片。"); }
    });
    root.querySelector("#lab-ref-select").addEventListener("change", (e) => {
      state.referenceUrl = e.target.value;
      loadRefImage(state.referenceUrl, !baseline);
    });

    root.querySelector("#lab-compare-seg").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-lab-cmp]");
      if (!btn) return;
      state.labCompareMode = btn.dataset.labCmp;
      root.querySelectorAll("[data-lab-cmp]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.labCmp === state.labCompareMode)));
      updateCompareLayout();
      drawFrame();
    });

    root.querySelector("#lab-wipe-slider").addEventListener("input", (e) => {
      wipeSplit = Number(e.target.value) / 100;
      drawFrame();
    });

    root.querySelectorAll("[data-lab-bg]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.labBg = btn.dataset.labBg;
        root.querySelectorAll("[data-lab-bg]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.labBg === state.labBg)));
        for (const id of ["#lab-ref-box", "#lab-gl-box", "#lab-wipe-box"]) {
          root.querySelector(id).dataset.bg = state.labBg;
        }
      });
    });

    const timeSlider = root.querySelector("#lab-time-slider");
    timeSlider.addEventListener("input", () => {
      currentTime = Number(timeSlider.value);
      root.querySelector("#lab-time-val").textContent = `${currentTime.toFixed(2)} s`;
      drawFrame();
    });

    root.querySelectorAll("[data-keyframe]").forEach((btn) => {
      btn.addEventListener("click", () => {
        stopPlay();
        currentTime = Number(btn.dataset.keyframe);
        timeSlider.value = String(currentTime);
        root.querySelector("#lab-time-val").textContent = `${currentTime.toFixed(2)} s`;
        drawFrame();
      });
    });

    root.querySelector("#lab-play-btn").addEventListener("click", () => togglePlay());

    root.querySelector("#lab-size-select").addEventListener("change", (e) => {
      const v = e.target.value;
      if (v === "native") resizeCanvas(state.labWidth, state.labHeight);
      else {
        const [w, h] = v.split("x").map(Number);
        resizeCanvas(w, h);
      }
      drawFrame();
    });

    // 悬停读取双坐标系与实时像素差
    for (const cEl of [glCanvas, wipeCanvas, diffCanvas]) {
      cEl.addEventListener("pointermove", (e) => inspectHoverPixel(e, cEl));
    }

    root.querySelector("#lab-reset-uniforms").addEventListener("click", () => {
      uniforms = parseUniforms(state.labCode);
      renderUniformControls();
      renderOriginBanner();
      drawFrame();
      toast(baseline?.record ? "已恢复候选渲染记录中的参数值" : "已恢复外置参数初始值");
    });

    root.querySelector("#lab-export-uniforms").addEventListener("click", () => {
      const obj = Object.fromEntries(uniforms.map((u) => [u.name, u.value]));
      download(new Blob([JSON.stringify(obj, null, 2) + "\n"], {type: "application/json"}), "uniforms.json");
    });

    root.querySelector("#lab-export-baked").addEventListener("click", () => {
      const baked = bakeUniformsToGlsl(state.labCode, uniforms);
      download(new Blob([baked], {type: "text/plain"}), "shader.baked.glsl");
    });

    root.querySelector("#lab-download-png").addEventListener("click", () => {
      if (!frameReady || compiledCode !== state.labCode) return;
      drawFrame();
      if (!frameReady) return;
      const name = `shader-deep-t${currentTime.toFixed(2)}.png`;
      glCanvas.toBlob((blob) => blob ? download(blob, name) : toast("画布导出失败"), "image/png");
    });
  }

  function inspectHoverPixel(e, canvasEl) {
    if (!gl || !frameReady) return;
    const r = canvasEl.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const w = glCanvas.width, h = glCanvas.height;
    const x = Math.min(w - 1, Math.max(0, Math.floor(((e.clientX - r.left) / r.width) * w)));
    const yTop = Math.min(h - 1, Math.max(0, Math.floor(((e.clientY - r.top) / r.height) * h)));
    const yGl = h - 1 - yTop;
    const px = new Uint8Array(4);
    gl.readPixels(x, yGl, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, px);
    let txt = `图像坐标(${x}, ${yTop}) · fragCoord(${x}.5, ${yGl}.5)  |  WebGL2 RGBA(${px[0]},${px[1]},${px[2]},${px[3]})`;
    const comparison = getScaledRefData(w, h);
    if (comparison) {
      const offset = 4 * (yTop * w + x);
      const rp = comparison.subarray(offset, offset + 4);
      const dL = ((px[0] - rp[0]) * 0.2126 + (px[1] - rp[1]) * 0.7152 + (px[2] - rp[2]) * 0.0722).toFixed(1);
      txt += `  |  参考 RGBA(${rp[0]},${rp[1]},${rp[2]},${rp[3]}) · ΔLuma ${dL}`;
    }
    root.querySelector("#lab-pixel-read").textContent = txt;
  }

  function syncNativeSizeSelect(w, h, selectNative = true) {
    const sel = root?.querySelector("#lab-size-select");
    if (!sel) return;
    const opt = sel.querySelector('option[value="native"]');
    if (opt) opt.textContent = `原图尺寸 (${w}×${h})`;
    if (selectNative) sel.value = "native";
  }

  function resizeCanvas(w, h) {
    if (!glCanvas) return;
    for (const c of [glCanvas, diffCanvas, wipeCanvas]) {
      c.width = w; c.height = h;
      c.style.setProperty("--lab-aspect", String(w / h));
    }
    root.querySelector("#lab-res-label").textContent = `${w} × ${h}`;
    if (gl) gl.viewport(0, 0, w, h);
  }

  async function loadRefImage(src, useNativeSize = false) {
    const request = ++referenceSequence;
    const imgEl = root.querySelector("#lab-ref-img");
    refImage = null; refOffCanvas = null; refOffCtx = null; cachedRefPixels = null; latestMetrics = null;
    imgEl.removeAttribute("src");
    const pill = root.querySelector("#lab-metric-pill");
    pill.textContent = src ? "正在读取参考图…" : "无对照参考图";
    updateCompareLayout();
    renderOriginBanner();
    if (!src) return;
    const im = new Image();
    im.src = src;
    try {
      await im.decode();
      if (request !== referenceSequence) return;
      if (im.naturalWidth > 4096 || im.naturalHeight > 4096) throw new Error("参考图边长须在 4096 像素以内");
      refImage = im;
      imgEl.src = src;
      imgEl.style.setProperty("--lab-aspect", String(im.naturalWidth / im.naturalHeight));
      refOffCanvas = document.createElement("canvas");
      refOffCanvas.width = im.naturalWidth;
      refOffCanvas.height = im.naturalHeight;
      refOffCtx = refOffCanvas.getContext("2d", {willReadFrequently: true});
      refOffCtx.drawImage(im, 0, 0);
      if (useNativeSize) setNativeSize(im.naturalWidth, im.naturalHeight);
      updateCompareLayout();
      drawFrame();
    } catch (error) {
      if (request !== referenceSequence) return;
      refImage = null;
      refOffCanvas = null;
      refOffCtx = null;
      pill.textContent = "参考图读取失败";
      toast(error.message || "参考图读取失败");
      updateCompareLayout();
    }
  }

  function updateCompareLayout() {
    if (!root) return;
    const grid = root.querySelector("#lab-canvas-grid");
    const refBox = root.querySelector("#lab-ref-box");
    const glBox = root.querySelector("#lab-gl-box");
    const wipeBox = root.querySelector("#lab-wipe-box");
    const diffBox = root.querySelector("#lab-diff-box");
    const wipeBar = root.querySelector("#lab-wipe-bar");
    const hasRef = Boolean(refImage);

    wipeBar.hidden = !(hasRef && state.labCompareMode === "wipe");
    if (state.labCompareMode === "single" || !hasRef) {
      grid.style.setProperty("--lab-cols", "1");
      refBox.hidden = true; glBox.hidden = false; wipeBox.hidden = true; diffBox.hidden = true;
    } else if (state.labCompareMode === "side") {
      grid.style.setProperty("--lab-cols", "2");
      refBox.hidden = false; glBox.hidden = false; wipeBox.hidden = true; diffBox.hidden = true;
    } else if (state.labCompareMode === "wipe") {
      grid.style.setProperty("--lab-cols", "1");
      refBox.hidden = true; glBox.hidden = true; wipeBox.hidden = false; diffBox.hidden = true;
    } else {
      grid.style.setProperty("--lab-cols", "2");
      refBox.hidden = true; glBox.hidden = false; wipeBox.hidden = true; diffBox.hidden = false;
    }
  }

  function setStatus(ok, message, errLn = null) {
    errorLine = errLn;
    frameReady = ok;
    if (!ok) {
      latestMetrics = null;
      root.querySelector("#lab-metric-pill").textContent = "等待有效渲染";
      for (const canvas of [wipeCanvas, diffCanvas]) {
        canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
      }
      if (gl && !gl.isContextLost()) gl.clear(gl.COLOR_BUFFER_BIT);
      if (animPlaying) stopPlay();
    }
    for (const id of ["lab-download-png", "lab-export-baked", "lab-export-uniforms", "lab-play-btn"]) {
      root.querySelector("#" + id).disabled = !ok;
    }
    renderOriginBanner();
    updateGutter();
    const bar = root.querySelector("#lab-compile-status");
    const msg = root.querySelector("#lab-compile-msg");
    const jumpBtn = root.querySelector("#lab-jump-err");
    bar.className = `lab-compile-bar ${ok ? "ok" : "err"}`;
    msg.textContent = message;
    jumpBtn.hidden = !errLn;
    if (errLn) jumpBtn.textContent = `定位第 ${errLn} 行 →`;
  }

  function compileAndRender(resetDefaults = false) {
    clearTimeout(compileTimer);
    if (!gl || gl.isContextLost()) {
      setStatus(false, "当前浏览器没有可用的 WebGL2 上下文");
      return;
    }
    const previous = new Map(uniforms.map((u) => [u.name, u]));
    uniforms = parseUniforms(state.labCode);
    if (!resetDefaults) {
      for (const u of uniforms) {
        const prev = previous.get(u.name);
        if (prev?.type !== u.type) continue;
        const values = components(prev.value, u.count);
        if (!values) continue;
        const inBounds = values.every((n, i) => n >= (u.count === 1 ? u.min : u.min[i]) && n <= (u.count === 1 ? u.max : u.max[i]));
        if (inBounds) u.value = structuredClone(prev.value);
      }
    }
    renderUniformControls();
    const shaders = [];
    let next = null;
    try {
      next = gl.createProgram();
      if (!next) throw new Error("无法分配 WebGL2 程序");
      for (const [type, source] of [[gl.VERTEX_SHADER, VERTEX_SRC], [gl.FRAGMENT_SHADER, wrapFragment(state.labCode)]]) {
        const shader = gl.createShader(type);
        if (!shader) throw new Error("无法分配着色器");
        shaders.push(shader);
        gl.shaderSource(shader, source);
        gl.compileShader(shader);
        if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(shader) || "驱动编译失败");
        gl.attachShader(next, shader);
      }
      gl.linkProgram(next);
      if (!gl.getProgramParameter(next, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(next) || "驱动链接失败");
    } catch (error) {
      if (next) gl.deleteProgram(next);
      const line = error.message.match(/ERROR:\s*\d+:(\d+):/i);
      setStatus(false, "编译失败：" + error.message, line ? Number(line[1]) : null);
      return;
    } finally {
      for (const shader of shaders) gl.deleteShader(shader);
    }

    if (program) gl.deleteProgram(program);
    program = next;
    compiledCode = state.labCode;
    resolutionLocation = gl.getUniformLocation(program, "iResolution");
    timeLocation = gl.getUniformLocation(program, "iTime");
    uniformLocations = new Map(uniforms.map((u) => [u.name, gl.getUniformLocation(program, u.name)]));
    gl.disable(gl.BLEND);
    gl.disable(gl.DITHER);
    setStatus(true, `WebGL2 编译通过 · 检测到 ${uniforms.length} 个外置 uniform`);
    if (!refImage && !state.referenceUrl) root.querySelector("#lab-metric-pill").textContent = "无对照参考图";
    drawFrame();
  }

  function drawFrame() {
    if (!gl || !program || !frameReady || compiledCode !== state.labCode) return;
    const w = glCanvas.width, h = glCanvas.height;
    gl.viewport(0, 0, w, h);
    gl.useProgram(program);
    gl.uniform3f(resolutionLocation, w, h, 1.0);
    gl.uniform1f(timeLocation, currentTime);

    for (const u of uniforms) {
      const loc = uniformLocations.get(u.name);
      if (!loc) continue;
      if (u.count === 1) gl.uniform1f(loc, Number(u.value));
      else if (u.count === 2) gl.uniform2fv(loc, u.value);
      else if (u.count === 3) gl.uniform3fv(loc, u.value);
      else if (u.count === 4) gl.uniform4fv(loc, u.value);
    }

    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    const code = gl.getError();
    if (code !== gl.NO_ERROR || gl.drawingBufferWidth !== w || gl.drawingBufferHeight !== h) {
      setStatus(false, `无法绘制 ${w}×${h} 画布（WebGL2 ${code}）`);
      return;
    }

    if (refOffCanvas && refOffCtx) {
      computeMetricsAndAuxiliaryViews(w, h);
    }
  }

  function getScaledRefData(w, h) {
    if (!refOffCanvas || !refImage) return null;
    if (cachedRefPixels && cachedRefPixels.src === refImage.src && cachedRefPixels.w === w && cachedRefPixels.h === h) {
      return cachedRefPixels.data;
    }
    const tmp = document.createElement("canvas");
    tmp.width = w; tmp.height = h;
    const tctx = tmp.getContext("2d", { willReadFrequently: true });
    tctx.drawImage(refOffCanvas, 0, 0, w, h);
    const data = tctx.getImageData(0, 0, w, h).data;
    cachedRefPixels = { src: refImage.src, w, h, data };
    return data;
  }

  function computeMetricsAndAuxiliaryViews(w, h) {
    if (state.labCompareMode === "wipe") {
      const wctx = wipeCanvas.getContext("2d");
      wctx.clearRect(0, 0, w, h);
      const cut = Math.round(w * wipeSplit);
      wctx.save(); wctx.beginPath(); wctx.rect(0, 0, cut, h); wctx.clip(); wctx.drawImage(refOffCanvas, 0, 0, w, h); wctx.restore();
      wctx.save(); wctx.beginPath(); wctx.rect(cut, 0, w - cut, h); wctx.clip(); wctx.drawImage(glCanvas, 0, 0, w, h); wctx.restore();
      wctx.fillStyle = "#b9a5ff"; wctx.fillRect(cut - 1, 0, 2, h);
    }

    const wantDiff = state.labCompareMode === "diff4";
    const now = performance.now();
    if (animPlaying && now - lastMetricsTs < 160) {
      return;
    }
    lastMetricsTs = now;

    const refData = getScaledRefData(w, h);
    if (!refData) return;

    const pixels = new Uint8Array(w * h * 4);
    gl.readPixels(0, 0, w, h, gl.RGBA, gl.UNSIGNED_BYTE, pixels);

    const dctx = wantDiff ? diffCanvas.getContext("2d") : null;
    const out = wantDiff ? dctx.createImageData(w, h) : null;

    let sumAbsRgb = 0;
    let sumAbsLuma = 0;
    let sumAbsAlpha = 0;
    const totalPx = w * h;

    for (let y = 0; y < h; y++) {
      const glRow = h - 1 - y;
      for (let x = 0; x < w; x++) {
        const iTop = (y * w + x) * 4;
        const iGl = (glRow * w + x) * 4;
        const dr = Math.abs(pixels[iGl] - refData[iTop]);
        const dg = Math.abs(pixels[iGl + 1] - refData[iTop + 1]);
        const db = Math.abs(pixels[iGl + 2] - refData[iTop + 2]);
        const da = Math.abs(pixels[iGl + 3] - refData[iTop + 3]);
        sumAbsRgb += (dr + dg + db) / 3;
        sumAbsAlpha += da;
        sumAbsLuma += Math.abs(
          (pixels[iGl] - refData[iTop]) * 0.2126 +
          (pixels[iGl + 1] - refData[iTop + 1]) * 0.7152 +
          (pixels[iGl + 2] - refData[iTop + 2]) * 0.0722
        );
        if (wantDiff) {
          out.data[iTop] = Math.min(255, 4 * Math.max(da, dr));
          out.data[iTop + 1] = Math.min(255, 4 * Math.max(da, dg));
          out.data[iTop + 2] = Math.min(255, 4 * Math.max(da, db));
          out.data[iTop + 3] = 255;
        }
      }
    }

    if (wantDiff) dctx.putImageData(out, 0, 0);

    const mae = (sumAbsRgb / totalPx).toFixed(2);
    const dLuma = (sumAbsLuma / totalPx).toFixed(2);
    const dAlpha = (sumAbsAlpha / totalPx).toFixed(2);
    latestMetrics = { mae, dLuma, dAlpha };
    const pill = root.querySelector("#lab-metric-pill");
    if (pill) {
      pill.textContent = `全图误差 MAE ${mae} · |ΔL| ${dLuma}` + (sumAbsAlpha ? ` · |Δα| ${dAlpha}` : "");
      const severity = Math.max(Number(mae), Number(dAlpha));
      pill.style.color = severity < 5 ? "var(--mint)" : severity < 15 ? "var(--amber)" : "var(--red)";
    }
  }

  function renderUniformControls() {
    const panel = root.querySelector("#lab-uniforms-panel");
    root.querySelector("#lab-uniform-count").textContent = `${uniforms.length} 项`;
    if (!uniforms.length) {
      panel.innerHTML = `<p class="tiny">当前 GLSL 没有可调的 float 或向量 uniform。</p>`;
      return;
    }
    panel.innerHTML = uniforms
      .map((u, idx) => {
        if (u.count === 1) {
          const step = (u.max - u.min) / 200 || 0.01;
          return `<div class="uniform-row">
            <label for="u-${idx}">${esc(u.name)}</label>
            <input id="u-${idx}" type="range" min="${u.min}" max="${u.max}" step="${step}" value="${u.value}" data-u-idx="${idx}">
            <span class="mono" data-u-val="${idx}">${Number(u.value).toFixed(3)}</span>
          </div>`;
        }
        const isColor = u.count === 3 && /color|tint|col/i.test(u.name) && u.min.every((n) => n === 0) && u.max.every((n) => n === 1);
        return `<div class="uniform-row">
          <label>${esc(u.name)} <span class="tiny">${u.type}</span></label>
          <div class="uniform-vec">
            ${isColor ? `<input type="color" value="${rgbToHex(u.value)}" data-u-color="${idx}" aria-label="${esc(u.name)} 颜色">` : ""}
            ${u.value.map((v, c) => `<input type="number" step="any" min="${u.min[c]}" max="${u.max[c]}" value="${v}" data-u-idx="${idx}" data-u-comp="${c}" aria-label="${esc(u.name)}[${c}]">`).join("")}
          </div>
          <span class="tiny mono">${u.type}</span>
        </div>`;
      })
      .join("");

    panel.oninput = (e) => {
      const el = e.target;
      if (el.dataset.uColor !== undefined) {
        const idx = Number(el.dataset.uColor);
        uniforms[idx].value = hexToRgb(el.value);
        panel.querySelectorAll(`[data-u-idx="${idx}"][data-u-comp]`).forEach((inp, c) => {
          inp.value = uniforms[idx].value[c].toFixed(2);
        });
        renderOriginBanner();
        drawFrame();
        return;
      }
      if (el.dataset.uIdx !== undefined) {
        const idx = Number(el.dataset.uIdx);
        const u = uniforms[idx];
        if (!Number.isFinite(el.valueAsNumber) || !el.validity.valid) return;
        if (u.count === 1) {
          u.value = Number(el.value);
          const lbl = panel.querySelector(`[data-u-val="${idx}"]`);
          if (lbl) lbl.textContent = u.value.toFixed(3);
        } else {
          const c = Number(el.dataset.uComp);
          u.value[c] = Number(el.value);
          const picker = panel.querySelector(`[data-u-color="${idx}"]`);
          if (picker) picker.value = rgbToHex(u.value);
        }
        renderOriginBanner();
        drawFrame();
      }
    };
  }

  function togglePlay() {
    if (animPlaying) stopPlay();
    else {
      if (!frameReady) return;
      animPlaying = true;
      lastTs = performance.now();
      root.querySelector("#lab-play-btn").textContent = "Ⅱ 暂停";
      const tick = (now) => {
        if (!animPlaying) return;
        const slider = root.querySelector("#lab-time-slider");
        const min = Number(slider.min), max = Number(slider.max);
        currentTime = min + (currentTime - min + (now - lastTs) / 1000) % (max - min);
        lastTs = now;
        root.querySelector("#lab-time-slider").value = currentTime.toFixed(2);
        root.querySelector("#lab-time-val").textContent = `${currentTime.toFixed(2)} s`;
        drawFrame();
        rafId = requestAnimationFrame(tick);
      };
      rafId = requestAnimationFrame(tick);
    }
  }

  function stopPlay() {
    const wasPlaying = animPlaying;
    animPlaying = false;
    if (rafId) cancelAnimationFrame(rafId);
    rafId = null;
    if (root) {
      const btn = root.querySelector("#lab-play-btn");
      if (btn) btn.textContent = "▷ 播放";
      if (wasPlaying) drawFrame();
    }
  }

  function render() {
    if (!root) return;
    root.querySelector("#lab-source-title").textContent = state.labTitle;
    const options = new Map([["", "无参考图"]]);
    for (const job of window.SDLive.jobs) {
      const file = job.files?.find((f) => f.name === "reference.png");
      if (file) options.set(file.url, job.prompt?.slice(0, 40) || job.id);
    }
    if (state.labOrigin?.referenceUrl) options.set(state.labOrigin.referenceUrl, "当前候选的参考图");
    if (uploadedReference) options.set(uploadedReference.url, uploadedReference.name);
    const key = JSON.stringify([...options, state.referenceUrl]);
    if (key !== sourcesKey) {
      sourcesKey = key;
      const select = root.querySelector("#lab-ref-select");
      select.replaceChildren(...Array.from(options, ([url, label]) => new Option(label, url)));
      select.value = state.referenceUrl;
    }
  }

  function setNativeSize(width, height) {
    state.labWidth = width; state.labHeight = height;
    syncNativeSizeSelect(width, height);
    resizeCanvas(width, height);
  }

  function setSource(code, label, origin, record, width, height, time, useReferenceSize) {
    stopPlay();
    clearTimeout(compileTimer);
    baseline = origin ? {record, code} : null;
    state.labOrigin = origin;
    state.labCode = code;
    state.labTitle = String(label);
    state.referenceUrl = origin?.referenceUrl || "";
    state.labWidth = width; state.labHeight = height;
    currentTime = Number.isFinite(time) ? time : 0;
    window.SDLive.navigate("lab");
    if (!root) return;
    const slider = root.querySelector("#lab-time-slider");
    slider.min = String(Math.min(0, currentTime)); slider.max = String(Math.max(10, currentTime));
    slider.value = String(currentTime);
    root.querySelector("#lab-time-val").textContent = `${currentTime.toFixed(2)} s`;
    root.querySelector("#lab-code").value = code;
    setNativeSize(width, height);
    updateGutter();
    render();
    loadRefImage(state.referenceUrl, useReferenceSize);
    compileAndRender(true);
  }

  async function readAsset(path) {
    const url = new URL(path, location.href);
    if (url.origin !== location.origin) throw new Error("仅支持工作台本机的候选制品");
    const response = await fetch(url, {redirect: "error"});
    if (!response.ok) throw new Error(`无法读取候选制品（HTTP ${response.status}）`);
    return response;
  }

  async function openCandidate(options) {
    const sequence = ++openSequence;
    try {
      const [source, record] = await Promise.all([
        readAsset(options.codeUrl).then((r) => r.arrayBuffer()),
        options.recordUrl ? readAsset(options.recordUrl).then((r) => r.json()) : null,
      ]);
      if (record) {
        const digest = await crypto.subtle.digest("SHA-256", source);
        const hash = Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
        if (hash !== record.glsl_sha256) throw new Error("参数记录与所选 GLSL 候选不匹配");
      }
      if (sequence !== openSequence) return;
      const validSize = (value) => Number.isInteger(value) && value > 0 && value <= 4096;
      const hasSize = validSize(options.width) && validSize(options.height);
      const origin = {...options, referenceUrl: options.referenceUrl || ""};
      if (origin.referenceUrl && new URL(origin.referenceUrl, location.href).origin !== location.origin) {
        throw new Error("参考图不属于当前工作台");
      }
      const code = new TextDecoder("utf-8", {fatal: true}).decode(source);
      setSource(code, options.title || options.candidateId || "候选 Shader", origin, record,
        hasSize ? options.width : 512, hasSize ? options.height : 512, record?.render?.time ?? options.time, !hasSize);
    } catch (error) {
      if (sequence === openSequence) toast(error.message || "候选打开失败");
    }
  }

  function openSource(code, label) {
    ++openSequence;
    setSource(code, label || "导入的 GLSL", null, null, 512, 512, 0, false);
  }

  return {init: initDom, render, openCandidate, openSource, stopPlay};
})();
