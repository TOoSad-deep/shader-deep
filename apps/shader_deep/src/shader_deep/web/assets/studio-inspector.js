"use strict";

// 升级版视觉检验台 <shader-inspector-v2>
// 支持：并排 / 卷帘 / Diff ×1 / Diff ×4 / 实时 WebGL2 预览
// 支持：4 种底板（棋盘格/暗房/纯黑/纯白）、双图同步缩放平移、悬停像素 ΔRGB/ΔLuma、锚点与保护区叠加、拖拽框选 target_region
class ShaderInspectorV2 extends HTMLElement {
  connectedCallback() {
    if (!this._built) {
      this._built = true;
      this.mode = 0; // 0: 并排, 1: 卷帘, 2: Diff x1, 3: Diff x4
      this.preferredMode = 0;
      this.bg = "grid";
      this.split = 0.5;
      this.zoom = 1;
      this.cx = 0.5;
      this.cy = 0.5;
      this.selecting = false;
      this.showOverlays = false;
      this.canApplyProbe = false;
      this.images = [];
      this.overlays = [];
      this.region = null;
      this.diffCache = null;

      this.innerHTML = `
        <div class="inspector-root">
          <div class="inspector-toolbar">
            <div class="inspector-toolbar-group">
              <div class="seg" role="group" aria-label="比对模式">
                <button type="button" data-mode="0" aria-pressed="true">并排</button>
                <button type="button" data-mode="1" aria-pressed="false">卷帘</button>
                <button type="button" data-mode="2" aria-pressed="false">Diff ×1</button>
                <button type="button" data-mode="3" aria-pressed="false">Diff ×4</button>
              </div>
              <div class="bg-pills" role="group" aria-label="画布底板">
                <button type="button" class="bg-swatch-grid" data-bg="grid" aria-pressed="true" title="透明棋盘格底板" aria-label="棋盘格底板"></button>
                <button type="button" class="bg-swatch-dark" data-bg="dark" aria-pressed="false" title="暗房底板" aria-label="暗房底板"></button>
                <button type="button" class="bg-swatch-black" data-bg="black" aria-pressed="false" title="纯黑底板" aria-label="纯黑底板"></button>
                <button type="button" class="bg-swatch-white" data-bg="white" aria-pressed="false" title="纯白底板" aria-label="纯白底板"></button>
              </div>
            </div>
            <div class="inspector-toolbar-group">
              <button type="button" class="btn xs secondary" data-toggle-overlays aria-pressed="false">叠加标注</button>
              <button type="button" class="btn xs secondary" data-box aria-pressed="false">框选区域</button>
              <button type="button" class="icon-btn" data-zoom="0.65" aria-label="缩小" title="缩小">−</button>
              <button type="button" class="btn xs secondary" data-reset title="适应画布"><span data-scale>1.0×</span></button>
              <button type="button" class="icon-btn" data-zoom="1.5" aria-label="放大" title="放大">＋</button>
            </div>
          </div>

          <div class="pixel-surfaces" data-background="grid">
            <figure>
              <figcaption><span data-cap="0">参考图</span><span class="tiny mono" data-dim="0"></span></figcaption>
              <div class="canvas-wrap"><canvas data-side="0" tabindex="0" aria-label="左侧参考图画布"></canvas></div>
            </figure>
            <figure>
              <figcaption><span data-cap="1">候选图</span><span class="tiny mono" data-dim="1"></span></figcaption>
              <div class="canvas-wrap"><canvas data-side="1" tabindex="0" aria-label="右侧候选图画布"></canvas></div>
            </figure>
          </div>

          <div class="wipe-bar" hidden>
            <span>左 · 参考</span>
            <input type="range" data-split min="0" max="100" value="50" aria-label="卷帘对比位置">
            <span>右 · 候选</span>
          </div>

          <div class="tiny mono" data-pixel-metrics aria-live="polite" hidden></div>
          <div class="inspector-status-bar">
            <output class="pixel-read">将指针悬停在图像上，实时读取 RGBA / ΔRGB / ΔLuma（滚轮缩放，拖拽平移）</output>
            <span class="tiny mono" data-overlay-count></span>
          </div>

          <div class="region-bar" hidden>
            <div>
              <span class="tiny">当前框选区域：</span>
              <code data-region-json></code>
            </div>
            <div class="inspector-toolbar-group">
              <button type="button" class="btn xs primary" data-apply-probe>填入局部试验 target_region</button>
              <button type="button" class="btn xs secondary" data-copy-region>复制 JSON</button>
              <button type="button" class="btn xs secondary" data-clear-region>清除</button>
            </div>
          </div>
        </div>
      `;

      this.surfaces = this.querySelector(".pixel-surfaces");
      this.canvases = [...this.querySelectorAll("canvas")];
      this.wraps = [...this.querySelectorAll(".canvas-wrap")];

      this.addEventListener("click", (e) => this._onClick(e));
      this.querySelector("[data-split]").addEventListener("input", (e) => {
        this.split = Number(e.target.value) / 100;
        this.paint();
      });

      for (const canvas of this.canvases) {
        canvas.addEventListener("wheel", (e) => {
          if (!this.images.length) return;
          e.preventDefault();
          this.scaleBy(e.deltaY < 0 ? 1.18 : 1 / 1.18, this._pos(e));
        }, { passive: false });
        canvas.addEventListener("pointerdown", (e) => this._down(e));
        canvas.addEventListener("pointermove", (e) => this._move(e));
        canvas.addEventListener("pointerup", (e) => this._up(e));
        canvas.addEventListener("pointercancel", () => { this.drag = null; });
      }
    }

    this._ro ||= new ResizeObserver(() => this.paint());
    for (const c of this.canvases) this._ro.observe(c);
  }

  disconnectedCallback() {
    this._ro?.disconnect();
    this.drag = null;
  }

  _clamp(n) { return Math.min(1, Math.max(0, n)); }

  async _image(source, signal) {
    const url = new URL(source.src, location.href);
    if (url.origin !== location.origin) throw new Error("只能核对本地工作台中的图像");
    const response = await fetch(url, {mode:"same-origin", redirect:"error", signal});
    if (!response.ok) throw new Error("图像读取失败");
    const bytes = await response.arrayBuffer(), header = new DataView(bytes);
    if (header.byteLength < 33 || header.getUint32(0) !== 0x89504e47 || header.getUint32(4) !== 0x0d0a1a0a) throw new Error("需要 PNG 图像");
    // APNG 的 acTL 位于第一块 IDAT 之前。独立展示首帧，不将它当成整段动效的误差。
    let animated = false;
    for (let offset = 8; offset + 12 <= bytes.byteLength;) {
      const size = header.getUint32(offset), type = header.getUint32(offset + 4);
      if (offset + size + 12 > bytes.byteLength || type === 0x49444154) break;
      if (type === 0x6163544c && size === 8) { animated = header.getUint32(offset + 8) > 1; break; }
      offset += size + 12;
    }
    const blobUrl = URL.createObjectURL(new Blob([bytes], {type:"image/png"}));
    try {
      const img = new Image();
      img.src = blobUrl;
      await img.decode();
      const canvas = document.createElement("canvas");
      canvas.width = img.naturalWidth; canvas.height = img.naturalHeight;
      const ctx = canvas.getContext("2d", {willReadFrequently:true});
      ctx.drawImage(img, 0, 0);
      return {...source, canvas, ctx, bytes, animated, w:canvas.width, h:canvas.height};
    } finally { URL.revokeObjectURL(blobUrl); }
  }

  async _nativePixels(im) {
    if (typeof ImageDecoder === "undefined") return null;
    let decoder, frame;
    try {
      decoder = new ImageDecoder({data:im.bytes, type:"image/png", colorSpaceConversion:"none"});
      ({image:frame} = await decoder.decode({frameIndex:0}));
      const format = frame.format;
      if (!["BGRA","BGRX","RGBA","RGBX"].includes(format) || frame.visibleRect.width !== im.w ||
          frame.visibleRect.height !== im.h || frame.rotation || frame.flip) return null;
      const pixels = new Uint8Array(im.w * im.h * 4);
      // 指定颜色格式的 copyTo 会走颜色转换及预乘, 在 alpha 很小时丢失原始 RGB。
      await frame.copyTo(pixels, {layout:[{offset:0, stride:im.w*4}]});
      const swap = format.startsWith("BGR"), opaque = format.endsWith("X");
      if (swap || opaque) for (let i = 0; i < pixels.length; i += 4) {
        if (swap) { const red = pixels[i+2]; pixels[i+2] = pixels[i]; pixels[i] = red; }
        if (opaque) pixels[i+3] = 255;
      }
      return pixels;
    } catch { return null; }
    finally { frame?.close(); decoder?.close(); }
  }

  async _measure(images) {
    const native = await Promise.all(images.map(im => im.nativePixels === undefined ? this._nativePixels(im) : im.nativePixels));
    const exact = native.every(Boolean);
    for (const [n, im] of images.entries()) {
      im.nativePixels = native[n];
      delete im.bytes;
      im.pixels = exact ? native[n] : im.ctx.getImageData(0, 0, im.w, im.h).data;
    }
    const [left,right] = images.map(im => im.pixels);
    let rgb = 0, alpha = 0;
    for (let i = 0; i < left.length; i += 4) {
      rgb += Math.abs(left[i]-right[i]) + Math.abs(left[i+1]-right[i+1]) + Math.abs(left[i+2]-right[i+2]);
      alpha += Math.abs(left[i+3]-right[i+3]);
    }
    const count = left.length / 4;
    const label = exact ? "原图 RGBA8（RGB 含透明像素）" : "画布取样（透明像素的原始 RGB 可能丢失）";
    return `${label} · 本帧 RGB MAE ${(rgb/(3*count)).toFixed(2)}/255 · 平均 |Δα| ${(alpha/count).toFixed(2)}/255`;
  }

  _showFrame(images, paired, message) {
    this.images = images;
    this.paired = paired;
    this.mode = paired ? this.preferredMode : 0;
    this.diffCache = this.region = this.drag = null;
    const metrics = this.querySelector("[data-pixel-metrics]");
    metrics.textContent = message;
    metrics.hidden = !message;
    this.paint();
  }

  async load(sources, key, overlays = [], canApplyProbe = false) {
    overlays ||= [];
    if (this._request?.key === key) {
      Object.assign(this._request, {overlays, canApplyProbe});
      if (!this.hasAttribute("aria-busy")) {
        this.overlays = overlays;
        this.canApplyProbe = canApplyProbe;
        this.paint();
      }
      return;
    }
    this._request?.controller.abort();
    const request = this._request = {key, overlays, canApplyProbe, controller:new AbortController()};
    const run = String(key).split(",")[0];
    if (run !== this._runTag) {
      this._runTag = run;
      this.selecting = false;
      this.zoom = 1; this.cx = 0.5; this.cy = 0.5;
      this.overlays = [];
      this._showFrame([], false, "");
    }
    this.setAttribute("aria-busy", "true");
    this.canApplyProbe = false;
    this.drag = null;
    const readout = this.querySelector(".pixel-read");
    readout.textContent = "正在加载预览…";

    // 同一运行保留已显示的整帧，待新图、读数和比对模式就绪后一起切换。
    try {
      const loaded = await Promise.all(sources.map(source => {
        const visible = this.images.find(im => im.src === source.src);
        return visible ? {...visible, ...source} : this._image(source, request.controller.signal);
      }));
      if (this._request !== request) return;
      const [a,b] = loaded;
      let paired = false, message = "";
      if (a && b) {
        if (a.animated || b.animated) message = "含多帧 PNG，仅展示首帧。逐帧误差需要对齐时间点。";
        else if (a.w !== b.w || a.h !== b.h) message = "两图尺寸不同，仅并排显示各自的原图。";
        else {
          message = await this._measure(loaded);
          if (this._request !== request) return;
          paired = true;
        }
      }
      if (a?.w !== this.images[0]?.w || a?.h !== this.images[0]?.h) {
        this.zoom = 1; this.cx = 0.5; this.cy = 0.5;
      }
      this.overlays = request.overlays;
      this.canApplyProbe = request.canApplyProbe;
      readout.textContent = "将指针悬停在图像上读取像素";
      this._showFrame(loaded, paired, message);
    } catch (error) {
      if (this._request !== request) return;
      this.overlays = [];
      this._showFrame([], false, "");
      readout.textContent = "图像读取或比较失败 · " + error.message;
      this._request = null;
    } finally {
      if (!this._request || this._request === request) this.removeAttribute("aria-busy");
    }
  }

  setSelectMode(enabled) {
    this.selecting = Boolean(enabled);
    this.paint();
  }

  locate(rect, label, other = null) {
    if (!this.images.length || !rect) return;
    this.region = { rect, other, label, side: 0 };
    this.selecting = false;
    const { w, h } = this.images[0];
    this.cx = this._clamp((rect.left + rect.right) / 2 / w);
    this.cy = this._clamp((rect.top + rect.bottom) / 2 / h);
    this.zoom = Math.min(6, Math.max(1.2, Math.min(w / Math.max(1, rect.right - rect.left), h / Math.max(1, rect.bottom - rect.top)) * 0.48));
    this.paint();
  }

  async _onClick(e) {
    const btn = e.target.closest("button");
    if (!btn || btn.disabled) return;
    const d = btn.dataset;
    if ("mode" in d) { this.mode = Number(d.mode); this.preferredMode = this.mode; this.paint(); }
    if ("bg" in d) {
      this.bg = d.bg;
      this.surfaces.dataset.background = this.bg;
      this.querySelectorAll("[data-bg]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.bg === this.bg)));
    }
    if ("toggleOverlays" in d) { this.showOverlays = !this.showOverlays; this.paint(); }
    if ("box" in d) { this.selecting = !this.selecting; this.paint(); }
    if (d.zoom) { this.scaleBy(Number(d.zoom)); }
    if ("reset" in d) { this.zoom = 1; this.cx = 0.5; this.cy = 0.5; this.paint(); }
    if ("clearRegion" in d) { this.region = null; this.paint(); }
    if ("copyRegion" in d && this.region) {
      const txt = JSON.stringify({ target_region: this.region.rect });
      try { await navigator.clipboard.writeText(txt); window.SDLive.toast("已复制区域 JSON：" + txt); }
      catch { window.SDLive.toast(txt); }
    }
    if ("applyProbe" in d && this.region && this.canApplyProbe) {
      this.dispatchEvent(new CustomEvent("region-select", { bubbles: true, detail: { rect: this.region.rect } }));
    }
  }

  scaleBy(factor, pt) {
    const old = this.zoom;
    this.zoom = Math.min(16, Math.max(0.5, old * factor));
    if (pt) {
      this.cx = this._clamp(pt.x / pt.img.w - (pt.x / pt.img.w - this.cx) * old / this.zoom);
      this.cy = this._clamp(pt.y / pt.img.h - (pt.y / pt.img.h - this.cy) * old / this.zoom);
    }
    this.paint();
  }

  _tf(canvas, img) {
    const W = canvas.clientWidth, H = canvas.clientHeight;
    const k = Math.min(W / img.w, H / img.h) * this.zoom;
    return { W, H, k, left: W / 2 - this.cx * img.w * k, top: H / 2 - this.cy * img.h * k };
  }

  _pos(e) {
    const canvas = e.currentTarget;
    const side = Number(canvas.dataset.side);
    const img = this.images[side] || this.images[0];
    if (!img) return null;
    const t = this._tf(canvas, img);
    const r = canvas.getBoundingClientRect();
    return { x: (e.clientX - r.left - t.left) / t.k, y: (e.clientY - r.top - t.top) / t.k, img, t, side };
  }

  _down(e) {
    if (this.hasAttribute("aria-busy")) return;
    const p = this._pos(e);
    if (!p || e.button !== 0) return;
    this.drag = { id: e.pointerId, p, x: e.clientX, y: e.clientY, cx: this.cx, cy: this.cy };
    e.currentTarget.setPointerCapture(e.pointerId);
  }

  _move(e) {
    if (this.hasAttribute("aria-busy")) return;
    let p = this._pos(e);
    if (!p) return;
    const d = this.drag;
    if (d && d.id === e.pointerId) {
      if (this.selecting) {
        const rect = {
          left: Math.floor(Math.max(0, Math.min(d.p.x, p.x))),
          top: Math.floor(Math.max(0, Math.min(d.p.y, p.y))),
          right: Math.ceil(Math.min(p.img.w, Math.max(d.p.x, p.x))),
          bottom: Math.ceil(Math.min(p.img.h, Math.max(d.p.y, p.y))),
        };
        if (rect.right > rect.left && rect.bottom > rect.top) {
          this.region = { rect, side: p.side, label: "手动框选" };
        }
      } else {
        this.cx = this._clamp(d.cx - (e.clientX - d.x) / p.t.k / p.img.w);
        this.cy = this._clamp(d.cy - (e.clientY - d.y) / p.t.k / p.img.h);
      }
      this.paint();
      p = this._pos(e);
    }

    const x = Math.floor(p.x), y = Math.floor(p.y);
    if (x < 0 || y < 0 || x >= p.img.w || y >= p.img.h) return;
    const px = im => {
      const i = (y*im.w+x)*4;
      return Array.from(im.pixels ? im.pixels.subarray(i, i+4) : im.ctx.getImageData(x, y, 1, 1).data);
    };
    const vals = this.images.map((im) => (x < im.w && y < im.h ? px(im) : null));
    let txt = `(${x}, ${y})  ` + this.images.map((im, i) => `${im.label}: RGBA(${vals[i]?.join(",") || "—"})`).join("  |  ");
    if (this.paired && vals[0] && vals[1]) {
      const df = vals[1].map((v, i) => v - vals[0][i]);
      const dL = (df[0] * 0.2126 + df[1] * 0.7152 + df[2] * 0.0722).toFixed(1);
      txt += `  |  ΔRGB(${df[0]},${df[1]},${df[2]}) ΔA(${df[3]}) ΔLuma ${dL}`;
    }
    this.querySelector(".pixel-read").textContent = txt;
  }

  _up(e) {
    if (this.drag?.id === e.pointerId) {
      this._move(e);
      this.drag = null;
      if (this.selecting && this.region && this.canApplyProbe) {
        this.dispatchEvent(new CustomEvent("region-select", { bubbles: true, detail: { rect: this.region.rect, auto: true } }));
      }
    }
  }

  _diffCanvas() {
    if (this.diffCache?.mode === this.mode) return this.diffCache.canvas;
    const [a, b] = this.images;
    const aa = a.pixels, bb = b.pixels;
    const outC = document.createElement("canvas");
    outC.width = a.w; outC.height = a.h;
    const ctx = outC.getContext("2d");
    const out = ctx.createImageData(a.w, a.h);
    const gain = this.mode === 3 ? 4 : 1;
    for (let i = 0; i < aa.length; i += 4) {
      const da = Math.abs(bb[i + 3] - aa[i + 3]);
      for (let c = 0; c < 3; c++) {
        out.data[i + c] = Math.min(255, gain * Math.max(da, Math.abs(bb[i + c] - aa[i + c])));
      }
      out.data[i + 3] = 255;
    }
    ctx.putImageData(out, 0, 0);
    this.diffCache = { mode: this.mode, canvas: outC };
    return outC;
  }

  paint() {
    if (!this._built) return;
    this.querySelector("[data-overlay-count]").textContent = this.overlays.length ? `标注 ${this.overlays.length} 处` : "";
    const n = this.images.length;
    const combined = this.mode !== 0 && n === 2;
    const shown = combined ? 1 : Math.max(1, n);
    this.surfaces.style.setProperty("--views", String(shown));
    this.querySelector(".wipe-bar").hidden = !(this.mode === 1 && combined);
    this.querySelector("[data-scale]").textContent = `${this.zoom.toFixed(1)}×`;
    this.querySelector("[data-box]").setAttribute("aria-pressed", String(this.selecting));
    this.querySelector("[data-toggle-overlays]").setAttribute("aria-pressed", String(this.showOverlays));
    this.wraps.forEach((w) => w.classList.toggle("selecting", this.selecting));
    this.querySelectorAll("[data-mode]").forEach((b) => {
      const m = Number(b.dataset.mode);
      b.disabled = m > 0 && (!this.paired || n !== 2);
      b.setAttribute("aria-pressed", String(m === this.mode));
    });

    const regBar = this.querySelector(".region-bar");
    const applyProbeBtn = this.querySelector("[data-apply-probe]");
    if (applyProbeBtn) applyProbeBtn.hidden = !this.canApplyProbe;
    regBar.hidden = !this.region;
    if (this.region) {
      this.querySelector("[data-region-json]").textContent = JSON.stringify({ target_region: this.region.rect });
    }

    for (let i = 0; i < 2; i++) {
      const canvas = this.canvases[i];
      const fig = canvas.closest("figure");
      fig.hidden = i >= shown;
      const im = this.images[i];
      if (!im || i >= shown) {
        if (!im) {
          const context = canvas.getContext("2d");
          context.resetTransform();
          context.clearRect(0, 0, canvas.width, canvas.height);
        }
        if (!im && i === 0) {
          this.querySelector('[data-cap="0"]').textContent = "等待图像";
          this.querySelector('[data-dim="0"]').textContent = "";
        }
        continue;
      }
      const t = this._tf(canvas, im);
      if (!t.W || !t.H) continue;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      if (canvas.width !== Math.round(t.W * dpr)) canvas.width = Math.round(t.W * dpr);
      if (canvas.height !== Math.round(t.H * dpr)) canvas.height = Math.round(t.H * dpr);
      const ctx = canvas.getContext("2d");
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, t.W, t.H);
      ctx.imageSmoothingEnabled = this.zoom <= 2;

      const drawImg = (src) => ctx.drawImage(src, t.left, t.top, im.w * t.k, im.h * t.k);
      if (combined && this.mode === 1) {
        const cut = t.W * this.split;
        ctx.save(); ctx.beginPath(); ctx.rect(0, 0, cut, t.H); ctx.clip(); drawImg(this.images[0].canvas); ctx.restore();
        ctx.save(); ctx.beginPath(); ctx.rect(cut, 0, t.W - cut, t.H); ctx.clip(); drawImg(this.images[1].canvas); ctx.restore();
        ctx.fillStyle = "#b9a5ff"; ctx.fillRect(cut - 1, 0, 2, t.H);
      } else {
        drawImg(combined ? this._diffCanvas() : im.canvas);
      }

      // 叠加测量锚点 / 保护区 / 采样框
      if (this.showOverlays && this.overlays.length) {
        for (const ov of this.overlays) {
          const r = i === 1 && ov.other ? ov.other : ov.rect;
          if (!r) continue;
          ctx.save();
          ctx.strokeStyle = ov.kind === "保护区" ? "rgba(125,226,184,0.85)" : ov.kind === "成对采样" ? "rgba(125,196,255,0.8)" : "rgba(185,165,255,0.65)";
          ctx.lineWidth = 1.25;
          ctx.setLineDash(ov.kind === "保护区" ? [4, 3] : []);
          ctx.strokeRect(t.left + r.left * t.k, t.top + r.top * t.k, (r.right - r.left) * t.k, (r.bottom - r.top) * t.k);
          ctx.restore();
        }
      }

      // 高亮当前选中或定位的区域
      if (this.region && (this.paired || this.region.side === i)) {
        const r = i === 1 && this.region.other ? this.region.other : this.region.rect;
        ctx.save();
        ctx.strokeStyle = "#f5be75";
        ctx.lineWidth = 2;
        ctx.fillStyle = "rgba(245,190,117,0.12)";
        const x = t.left + r.left * t.k, y = t.top + r.top * t.k, w = (r.right - r.left) * t.k, h = (r.bottom - r.top) * t.k;
        ctx.fillRect(x, y, w, h);
        ctx.strokeRect(x, y, w, h);
        ctx.restore();
      }

      const cap = combined ? (this.mode === 1 ? `${this.images[0].label} ｜ ${this.images[1].label}` : `逐像素绝对差（${this.mode === 3 ? "×4 增强" : "×1 原值"} · 含 Alpha）`) : im.label;
      this.querySelector(`[data-cap="${i}"]`).textContent = cap;
      this.querySelector(`[data-dim="${i}"]`).textContent = `${im.w} × ${im.h} px`;
    }
  }
}

customElements.define("shader-inspector-v2", ShaderInspectorV2);
