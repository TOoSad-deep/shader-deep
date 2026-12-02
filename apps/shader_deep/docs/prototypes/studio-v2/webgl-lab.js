"use strict";

// 升级版 GLSL 沙盒：
// 1. 真实浏览器 WebGL2 实时渲染（严格遵循 #version 300 es + mainImage + #line 1）
// 2. 同步行号槽 + 编译错误行标红与一键跳转
// 3. 实时客观误差读数（全图 RGB MAE & |ΔLuma|）+ 双坐标系悬停像素吸管
// 4. 仅画布 / 并排参考 / 卷帘对比 / 实时 Diff ×4 + eval_times 关键帧跳点
// 5. Studio ↔ Lab 双向回流条（携带已调参数名或结构瓶颈结论一键返回原工作流门禁 B）
window.SDLAB = (function () {
  const { esc, state, records, parseUniforms, bakeUniformsToGlsl, selectRun, toast, PARAMETERIZED_SPHERE_GLSL } = window.SD;

  let root = null;
  let gl = null;
  let glCanvas = null;
  let diffCanvas = null;
  let wipeCanvas = null;
  let program = null;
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

  function presets() {
    const pink = records.get("run-nfpsol7c");
    const orange = records.get("run-ndouxonn");
    const list = [
      { id: "param-sphere", label: "粉色光泽球 · 参数外置版（带滑块）", code: PARAMETERIZED_SPHERE_GLSL, w: 505, h: 527, ref: "run-nfpsol7c" },
    ];
    if (pink?.documents?.["candidate1-code"]) {
      list.push({ id: "pink-r1", label: "粉色光泽球 · R1 C002（首轮）", code: pink.documents["candidate1-code"].body, w: 505, h: 527, ref: "run-nfpsol7c" });
    }
    if (pink?.documents?.["candidate2-code"]) {
      list.push({ id: "pink-r3", label: "粉色光泽球 · R3 C002（回归轮）", code: pink.documents["candidate2-code"].body, w: 505, h: 527, ref: "run-nfpsol7c" });
    }
    if (pink?.documents?.["candidate3-code"]) {
      list.push({ id: "pink-r4", label: "粉色光泽球 · R4 C001（最终交付）", code: pink.documents["candidate3-code"].body, w: 505, h: 527, ref: "run-nfpsol7c" });
    }
    if (orange?.documents?.["candidate1-code"]) {
      list.push({ id: "orange-r1", label: "橙色圆形 · 交付着色器", code: orange.documents["candidate1-code"].body, w: orange.width || 512, h: orange.height || 512, ref: "run-ndouxonn" });
    }
    return list;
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

  function renderOriginBanner() {
    if (!root) return;
    const host = root.querySelector("#lab-origin-slot");
    const org = state.labOrigin;
    if (!org) { host.innerHTML = ""; return; }
    const changed = modifiedUniforms();
    host.innerHTML = `
      <div class="lab-origin-banner">
        <div>
          <span class="pill tone-active">来自工作流</span>
          <strong style="margin-left:6px">${esc(org.runTitle)}</strong>
          <span class="tiny mono" style="margin-left:6px">(${esc(org.candidateLabel)} · 已调 ${changed.length} 项参数)</span>
        </div>
        <div class="inspector-toolbar-group">
          <button type="button" class="btn xs primary" id="lab-return-tuning" ${uniforms.length ? "" : "disabled"}>携带参数回门禁 B（定向调参）→</button>
          <button type="button" class="btn xs secondary" id="lab-return-structure">确认结构瓶颈 · 回门禁 B 改结构 →</button>
          <button type="button" class="btn xs secondary" id="lab-return-plain">仅返回原运行</button>
        </div>
      </div>
    `;

    host.querySelector("#lab-return-tuning")?.addEventListener("click", () => {
      const picked = (changed.length ? changed : uniforms.slice(0, 3)).map((u) => u.name);
      state.selectedReroute = "numeric_tuning";
      state.gateBMode = "reroute";
      state.selectedUniforms = new Set(picked);
      const summary = (changed.length ? changed : uniforms.slice(0, 2))
        .map((u) => `${u.name}=${Array.isArray(u.value) ? u.value.map((x) => Number(x).toFixed(2)).join(",") : Number(u.value).toFixed(3)}`)
        .join(", ");
      const errTxt = latestMetrics ? `（沙盒实测 MAE=${latestMetrics.mae}）` : "";
      state.rerouteReasonDraft = `GLSL 沙盒实测可调优参数：${summary}${errTxt}`;
      state.openAccordions.add("gateb-reroute");
      selectRun(org.runId, true);
      toast(`已带回 ${picked.length} 项调参目标并预填门禁 B「定向数值调参」`);
    });

    host.querySelector("#lab-return-structure")?.addEventListener("click", () => {
      state.selectedReroute = "code_structure";
      state.gateBMode = "reroute";
      const errTxt = latestMetrics ? `（最低 MAE 仍为 ${latestMetrics.mae}）` : "";
      state.rerouteReasonDraft = `GLSL 沙盒实测仅靠外置参数无法消除视觉偏差${errTxt}，确认属于结构瓶颈，需修改着色器结构。`;
      state.openAccordions.add("gateb-reroute");
      selectRun(org.runId, true);
      toast("已带回结构瓶颈结论并切换门禁 B 至「修订 GLSL 结构」");
    });

    host.querySelector("#lab-return-plain")?.addEventListener("click", () => {
      selectRun(org.runId, false);
    });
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

  function initDom(container) {
    root = container;
    const pList = presets();
    const refOpts = [...records.values()]
      .filter((r) => r.documents?.reference?.body)
      .map((r) => `<option value="${esc(r.run)}" ${state.labRefId === r.run ? "selected" : ""}>${esc(r.title)} (${r.width}×${r.height})</option>`)
      .join("");

    root.innerHTML = `
      <div style="display:flex;flex-direction:column;height:100%;overflow:hidden">
        <div id="lab-origin-slot"></div>
        <div class="lab-shell" style="flex:1;min-height:0">
          <section class="lab-editor-col">
            <div class="lab-toolbar">
              <div class="inspector-toolbar-group">
                <strong style="font-size:13px">GLSL ES 3.00</strong>
                <select id="lab-preset" aria-label="加载着色器样例">
                  <option value="external" hidden>外部带入着色器</option>
                  ${pList.map((p) => `<option value="${esc(p.id)}">${esc(p.label)}</option>`).join("")}
                </select>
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
              <span id="lab-compile-msg">等待编译…</span>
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
                    ${refOpts}
                  </select>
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
                  <button type="button" class="btn xs secondary" id="lab-reset-uniforms">恢复默认值</button>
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

    bindEvents();
    renderOriginBanner();
    updateGutter();
    loadRefImage(state.labRefId);
    compileAndRender(true);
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
        state.labCode = codeEl.value;
        updateGutter();
        clearTimeout(compileTimer);
        compileTimer = setTimeout(() => compileAndRender(false), 300);
        return;
      }
      if (e.key !== "Tab" && e.key !== "Shift") tabTrapped = true;
    });
    codeEl.addEventListener("input", () => {
      state.labCode = codeEl.value;
      updateGutter();
      clearTimeout(compileTimer);
      compileTimer = setTimeout(() => compileAndRender(false), 300);
    });

    root.querySelector("#lab-jump-err").addEventListener("click", () => {
      if (!errorLine) return;
      const lines = codeEl.value.split("\n");
      let offset = 0;
      for (let i = 0; i < Math.min(errorLine - 1, lines.length); i++) offset += lines[i].length + 1;
      codeEl.focus();
      codeEl.setSelectionRange(offset, offset + (lines[errorLine - 1]?.length || 0));
      codeEl.scrollTop = Math.max(0, (errorLine - 5) * 20);
    });

    root.querySelector("#lab-compile").addEventListener("click", () => compileAndRender(true));

    root.querySelector("#lab-preset").addEventListener("change", (e) => {
      const p = presets().find((x) => x.id === e.target.value);
      if (!p) return;
      state.labCode = p.code;
      state.labWidth = p.w;
      state.labHeight = p.h;
      state.labRefId = p.ref;
      codeEl.value = p.code;
      root.querySelector("#lab-ref-select").value = p.ref;
      syncNativeSizeSelect(p.w, p.h, true);
      resizeCanvas(p.w, p.h);
      updateGutter();
      loadRefImage(p.ref);
      compileAndRender(true);
      toast(`已加载：${p.label}`);
    });

    root.querySelector("#lab-ref-select").addEventListener("change", (e) => {
      state.labRefId = e.target.value;
      loadRefImage(state.labRefId);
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
      toast("已恢复外置参数默认值");
    });

    root.querySelector("#lab-export-uniforms").addEventListener("click", () => {
      const obj = Object.fromEntries(uniforms.map((u) => [u.name, u.value]));
      window.SD.openArtifactModal("外置参数记录 · uniforms.json", "JSON", "delivery/uniforms.json", obj);
    });

    root.querySelector("#lab-export-baked").addEventListener("click", () => {
      const baked = bakeUniformsToGlsl(state.labCode, uniforms);
      window.SD.openArtifactModal("常量烘焙单文件 · shader.baked.glsl", "GLSL", "delivery/shader.baked.glsl", baked);
    });

    root.querySelector("#lab-download-png").addEventListener("click", () => {
      drawFrame();
      const a = document.createElement("a");
      a.href = glCanvas.toDataURL("image/png");
      a.download = `shader-deep-t${currentTime.toFixed(2)}.png`;
      a.click();
      toast("已导出当前 WebGL2 画布 PNG");
    });
  }

  function inspectHoverPixel(e, canvasEl) {
    if (!gl) return;
    const r = canvasEl.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const w = glCanvas.width, h = glCanvas.height;
    const x = Math.min(w - 1, Math.max(0, Math.floor(((e.clientX - r.left) / r.width) * w)));
    const yTop = Math.min(h - 1, Math.max(0, Math.floor(((e.clientY - r.top) / r.height) * h)));
    const yGl = h - 1 - yTop;
    const px = new Uint8Array(4);
    gl.readPixels(x, yGl, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, px);
    let txt = `图像坐标(${x}, ${yTop}) · fragCoord(${x}.5, ${yGl}.5)  |  WebGL2 RGBA(${px[0]},${px[1]},${px[2]},${px[3]})`;
    if (refOffCtx && x < refOffCanvas.width && yTop < refOffCanvas.height) {
      const rp = refOffCtx.getImageData(x, yTop, 1, 1).data;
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
    for (const c of [glCanvas, diffCanvas, wipeCanvas]) { c.width = w; c.height = h; }
    root.querySelector("#lab-res-label").textContent = `${w} × ${h}`;
    if (gl) gl.viewport(0, 0, w, h);
  }

  async function loadRefImage(runId) {
    const rec = runId && records.get(runId);
    const src = rec?.documents?.reference?.body || "";
    const imgEl = root.querySelector("#lab-ref-img");
    if (!src) {
      refImage = null; refOffCanvas = null; latestMetrics = null;
      imgEl.removeAttribute("src");
      root.querySelector("#lab-metric-pill").textContent = "无对照参考图";
      updateCompareLayout();
      return;
    }
    imgEl.src = src;
    const im = new Image();
    im.src = src;
    try {
      await im.decode();
      refImage = im;
      refOffCanvas = document.createElement("canvas");
      refOffCanvas.width = im.naturalWidth;
      refOffCanvas.height = im.naturalHeight;
      refOffCtx = refOffCanvas.getContext("2d", { willReadFrequently: true });
      refOffCtx.drawImage(im, 0, 0);
      updateCompareLayout();
      drawFrame();
    } catch {
      refImage = null;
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
    if (!gl) { setStatus(false, "当前浏览器不支持 WebGL2 上下文"); return; }
    const prevValues = new Map(uniforms.map((u) => [u.name, u.value]));
    const parsed = parseUniforms(state.labCode);
    if (!resetDefaults) {
      for (const u of parsed) {
        if (prevValues.has(u.name)) u.value = prevValues.get(u.name);
      }
    }
    uniforms = parsed;
    renderUniformControls();
    renderOriginBanner();

    const vs = gl.createShader(gl.VERTEX_SHADER);
    gl.shaderSource(vs, VERTEX_SRC);
    gl.compileShader(vs);

    const fs = gl.createShader(gl.FRAGMENT_SHADER);
    gl.shaderSource(fs, wrapFragment(state.labCode));
    gl.compileShader(fs);
    if (!gl.getShaderParameter(fs, gl.COMPILE_STATUS)) {
      const log = gl.getShaderInfoLog(fs) || "Fragment shader compile failed";
      const lnMatch = log.match(/ERROR:\s*\d+:(\d+):/i);
      const ln = lnMatch ? Number(lnMatch[1]) : null;
      gl.deleteShader(vs); gl.deleteShader(fs);
      setStatus(false, "编译失败：" + log.split("\n").slice(0, 2).join(" | "), ln);
      return;
    }

    const nextProg = gl.createProgram();
    gl.attachShader(nextProg, vs);
    gl.attachShader(nextProg, fs);
    gl.linkProgram(nextProg);
    gl.deleteShader(vs); gl.deleteShader(fs);

    if (!gl.getProgramParameter(nextProg, gl.LINK_STATUS)) {
      const log = gl.getProgramInfoLog(nextProg) || "Link failed";
      gl.deleteProgram(nextProg);
      setStatus(false, "链接失败：" + log);
      return;
    }

    if (program) gl.deleteProgram(program);
    program = nextProg;
    setStatus(true, `WebGL2 编译通过 · 检测到 ${uniforms.length} 个外置 uniform`);
    drawFrame();
  }

  function drawFrame() {
    if (!gl || !program) return;
    const w = glCanvas.width, h = glCanvas.height;
    gl.viewport(0, 0, w, h);
    gl.useProgram(program);
    const resLoc = gl.getUniformLocation(program, "iResolution");
    const timeLoc = gl.getUniformLocation(program, "iTime");
    if (resLoc) gl.uniform3f(resLoc, w, h, 1.0);
    if (timeLoc) gl.uniform1f(timeLoc, currentTime);

    for (const u of uniforms) {
      const loc = gl.getUniformLocation(program, u.name);
      if (!loc) continue;
      if (u.count === 1) gl.uniform1f(loc, Number(u.value));
      else if (u.count === 2) gl.uniform2fv(loc, u.value);
      else if (u.count === 3) gl.uniform3fv(loc, u.value);
      else if (u.count === 4) gl.uniform4fv(loc, u.value);
    }

    gl.clearColor(0, 0, 0, 0);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.drawArrays(gl.TRIANGLES, 0, 3);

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
    if (animPlaying && !wantDiff && now - lastMetricsTs < 160) {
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
    latestMetrics = { mae, dLuma };
    const pill = root.querySelector("#lab-metric-pill");
    if (pill) {
      pill.textContent = `全图误差 MAE ${mae} · |ΔL| ${dLuma}`;
      pill.style.color = Number(mae) < 5 ? "var(--mint)" : Number(mae) < 15 ? "var(--amber)" : "var(--red)";
    }
  }

  function renderUniformControls() {
    const panel = root.querySelector("#lab-uniforms-panel");
    root.querySelector("#lab-uniform-count").textContent = `${uniforms.length} 项`;
    if (!uniforms.length) {
      panel.innerHTML = `<p class="tiny">当前 GLSL 未声明外置 uniform（可切换上方「参数外置版」体验实时滑块、客观误差收敛与 const 烘焙）。</p>`;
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
        const isColor = u.count === 3 && /color|tint|col/i.test(u.name);
        return `<div class="uniform-row">
          <label>${esc(u.name)} <span class="tiny">${u.type}</span></label>
          <div class="uniform-vec">
            ${isColor ? `<input type="color" value="${rgbToHex(u.value)}" data-u-color="${idx}" aria-label="${esc(u.name)} 颜色">` : ""}
            ${u.value.map((v, c) => `<input type="number" step="0.01" value="${Number(v).toFixed(2)}" data-u-idx="${idx}" data-u-comp="${c}" aria-label="${esc(u.name)}[${c}]">`).join("")}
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
      animPlaying = true;
      lastTs = performance.now();
      root.querySelector("#lab-play-btn").textContent = "Ⅱ 暂停";
      const tick = (now) => {
        if (!animPlaying) return;
        currentTime = (currentTime + (now - lastTs) / 1000) % 10;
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
    animPlaying = false;
    if (rafId) cancelAnimationFrame(rafId);
    rafId = null;
    if (root) {
      const btn = root.querySelector("#lab-play-btn");
      if (btn) btn.textContent = "▷ 播放";
      drawFrame();
    }
  }

  function openWithShader({ title, code, width, height, refRunId, origin }) {
    state.labCode = code;
    state.labTitle = title || "候选着色器";
    state.labOrigin = origin || null;
    if (width && height) { state.labWidth = width; state.labHeight = height; }
    if (refRunId) state.labRefId = refRunId;
    window.SD.setView("lab");
    if (root) {
      root.querySelector("#lab-code").value = code;
      const presetSel = root.querySelector("#lab-preset");
      const matchedPreset = presets().find((p) => p.code === code);
      if (presetSel) {
        const extOpt = presetSel.querySelector('option[value="external"]');
        if (extOpt) extOpt.textContent = `外部带入 · ${state.labTitle}`;
        presetSel.value = matchedPreset ? matchedPreset.id : "external";
      }
      if (refRunId) root.querySelector("#lab-ref-select").value = refRunId;
      syncNativeSizeSelect(state.labWidth, state.labHeight, true);
      resizeCanvas(state.labWidth, state.labHeight);
      renderOriginBanner();
      updateGutter();
      loadRefImage(state.labRefId);
      compileAndRender(true);
    }
    toast(`已在 GLSL 沙盒中打开：${state.labTitle}`);
  }

  return { initDom, openWithShader, stopPlay };
})();
