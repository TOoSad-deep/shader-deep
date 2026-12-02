"use strict";

// 一级工作区：自由画布（Free Agent Canvas）
// 支持通过强类型端口自由编排 Shader Deep 5 大专精 Agent 与确定性底座模块（裁剪探针、数值优化器、两元素整图组合、实时 WebGL2 节点）。
// 遵循 modern-web-guidance (drag)：独立可聚焦按钮手柄 + setPointerCapture + 方向键微调 + 单击端口连线降级 + 无障碍播报。
window.SDCANVAS = (function () {
  const {
    esc, archive, state, records, selectRun, openArtifactModal, toast, PARAMETERIZED_SPHERE_GLSL,
  } = window.SD;

  const PORT_TYPES = {
    png: { label: "PNG", color: "#7dc4ff", cls: "port-png" },
    obs: { label: "观察 E/F/R", color: "#7de2b8", cls: "port-obs" },
    plan: { label: "规划 M/S", color: "#b9a5ff", cls: "port-plan" },
    glsl: { label: "GLSL", color: "#f5be75", cls: "port-glsl" },
    review: { label: "评审/归因", color: "#ff8e99", cls: "port-review" },
  };

  // 10 种项目原生节点定义
  const NODE_SPECS = {
    ref_png: {
      group: "输入与图像底座",
      title: "参考图像 PNG",
      badge: "INPUT",
      icon: "▧",
      accent: "#7dc4ff",
      desc: "固定参考 PNG 源",
      inputs: [],
      outputs: [{ id: "image", label: "参考 PNG", type: "png" }],
      defaultConfig: () => ({ asset: "pink" }),
    },
    crop_probe: {
      group: "输入与图像底座",
      title: "局部裁剪探针",
      badge: "IMAGING",
      icon: "◩",
      accent: "#7dc4ff",
      desc: "原像素坐标窗口裁剪",
      inputs: [{ id: "image", label: "原图 PNG", type: "png" }],
      outputs: [{ id: "crop", label: "局部 PNG", type: "png" }],
      defaultConfig: () => ({ label: "左上高光区", left: 78, top: 44, right: 260, bottom: 205 }),
    },
    agent_observe: {
      group: "认知层 · 5 大专精 Agent",
      title: "① 观察 Agent",
      badge: "AGENT",
      icon: "E",
      accent: "#7de2b8",
      desc: "输出全图 E/F/R 与锚点",
      inputs: [{ id: "ref", label: "参考 PNG", type: "png" }],
      outputs: [{ id: "obs", label: "观察包", type: "obs" }],
      defaultConfig: () => ({ prompt: "观察整张图的元素 E、特征 F、关系 R 与关键色彩锚点。", maxCalls: 20 }),
    },
    agent_plan: {
      group: "认知层 · 5 大专精 Agent",
      title: "② 规划 Agent",
      badge: "AGENT",
      icon: "M",
      accent: "#b9a5ff",
      desc: "组织实现机制 M 与方案 S",
      inputs: [
        { id: "obs", label: "观察包", type: "obs" },
        { id: "ref", label: "参考 PNG", type: "png" },
      ],
      outputs: [{ id: "plan", label: "规划包", type: "plan" }],
      defaultConfig: () => ({ prompt: "按单 Pass GLSL 约束组织整图方案 S、局部备选与高风险点。", effort: "low" }),
    },
    agent_generate: {
      group: "认知层 · 5 大专精 Agent",
      title: "③ 生成 Agent",
      badge: "AGENT",
      icon: "G",
      accent: "#f5be75",
      desc: "编写参数化 GLSL 并渲染",
      inputs: [
        { id: "ref", label: "参考 PNG", type: "png" },
        { id: "plan", label: "规划包(可选)", type: "plan" },
        { id: "feedback", label: "修订建议(可选)", type: "review" },
      ],
      outputs: [
        { id: "glsl", label: "候选 GLSL", type: "glsl" },
        { id: "preview", label: "渲染 PNG", type: "png" },
      ],
      defaultConfig: () => ({ sketch: "S1", variant: "default", attempts: 3, visualMemory: true, prompt: "按选定方案生成可调参单 Pass GLSL" }),
    },
    agent_review: {
      group: "认知层 · 5 大专精 Agent",
      title: "④ 独立评审 Agent",
      badge: "盲评隔离",
      icon: "R",
      accent: "#ff8e99",
      desc: "隔离代码与方案做 V2 盲评",
      inputs: [
        { id: "ref", label: "参考 PNG", type: "png" },
        { id: "cand", label: "候选 PNG", type: "png" },
      ],
      outputs: [{ id: "report", label: "V2 报告", type: "review" }],
      defaultConfig: () => ({ protocol: "visual_review_v2", scope: "scene", focus: "核对轮廓、主渐变、高光与阴影衔接" }),
    },
    agent_diagnosis: {
      group: "认知层 · 5 大专精 Agent",
      title: "⑤ 诊断 Agent",
      badge: "AGENT",
      icon: "D",
      accent: "#ff8e99",
      desc: "跨制品归因与保护区派生",
      inputs: [
        { id: "report", label: "评审报告", type: "review" },
        { id: "glsl", label: "候选 GLSL", type: "glsl" },
        { id: "obs", label: "观察包(可选)", type: "obs" },
      ],
      outputs: [{ id: "advice", label: "修订建议卡", type: "review" }],
      defaultConfig: () => ({ protectMatched: true }),
    },
    uniform_opt: {
      group: "确定性底座与高级组合",
      title: "受控数值优化器",
      badge: "OPTIMIZER",
      icon: "∂",
      accent: "#f5be75",
      desc: "像素 Loss 毫秒级寻优",
      inputs: [
        { id: "ref", label: "参考 PNG", type: "png" },
        { id: "glsl", label: "参数版 GLSL", type: "glsl" },
      ],
      outputs: [
        { id: "glsl", label: "寻优 GLSL", type: "glsl" },
        { id: "preview", label: "寻优 PNG", type: "png" },
      ],
      defaultConfig: () => ({ whitelist: "uSpecPower, uRimStrength, uShadowAlpha", lockProtected: true }),
    },
    scene_compose: {
      group: "确定性底座与高级组合",
      title: "两元素整图组合",
      badge: "COMPOSER",
      icon: "⊕",
      accent: "#b9a5ff",
      desc: "对应 run_scene_generation",
      inputs: [
        { id: "ref", label: "整图参考", type: "png" },
        { id: "elemA", label: "元素 A GLSL", type: "glsl" },
        { id: "elemB", label: "元素 B GLSL", type: "glsl" },
      ],
      outputs: [
        { id: "glsl", label: "合成 GLSL", type: "glsl" },
        { id: "preview", label: "合成 PNG", type: "png" },
      ],
      defaultConfig: () => ({ layout: "保持原图布局与遮挡", background: "近白 #FEFEFE" }),
    },
    live_webgl: {
      group: "确定性底座与高级组合",
      title: "WebGL2 实时预览",
      badge: "WEBGL2",
      icon: "◈",
      accent: "#7de2b8",
      desc: "画布内直接编译渲染 GLSL",
      inputs: [{ id: "glsl", label: "输入 GLSL", type: "glsl" }],
      outputs: [{ id: "preview", label: "导出 PNG", type: "png" }],
      defaultConfig: () => ({ time: 0.0 }),
    },
  };

  let container = null;
  let viewportEl = null;
  let worldEl = null;
  let edgesSvg = null;
  let nodesLayer = null;
  let inspectorEl = null;
  let minimapSvg = null;
  let liveRegionEl = null;
  let contextMenuEl = null;

  let panX = 48;
  let panY = 56;
  let zoom = 0.92;
  let paletteCollapsed = typeof window !== "undefined" ? window.innerWidth <= 1120 : false;
  let paletteUserToggled = false;
  let inspectorCollapsed = false;
  let activeTemplate = "parallel";
  let lastMinimapBounds = { minX: 0, minY: 0, vw: 400, vh: 260 };

  let nodes = [];
  let edges = [];
  let selectedNodeId = null;
  let selectedEdgeId = null;
  let armedPort = null; // { nodeId, portId, dir: "out", type }
  let dragWire = null;  // { fromNode, fromPort, type, x, y }
  let runningGraph = false;
  let abortRun = false;
  let idSeq = 100;

  function announce(msg) {
    if (!liveRegionEl) return;
    liveRegionEl.textContent = msg;
    setTimeout(() => { if (liveRegionEl && liveRegionEl.textContent === msg) liveRegionEl.textContent = ""; }, 1200);
  }

  function assetDataUrl(kind) {
    if (kind === "orange") return records.get("run-ndouxonn")?.documents?.reference?.body || archive.documents.reference.body;
    if (kind === "cyan") return archive.bench.thumbs["C1-01"] || archive.documents.reference.body;
    return archive.documents.reference.body;
  }

  // 构建 3 套项目原生编排模板
  function loadTemplate(key) {
    activeTemplate = key;
    selectedEdgeId = null;
    armedPort = null;

    if (key === "parallel") {
      nodes = [
        { id: "n1", type: "ref_png", x: 40, y: 170, status: "done", config: { asset: "pink" }, output: makeNodeOutput("ref_png", { asset: "pink" }) },
        { id: "n2", type: "agent_observe", x: 330, y: 100, status: "done", config: NODE_SPECS.agent_observe.defaultConfig(), output: makeNodeOutput("agent_observe") },
        { id: "n3", type: "agent_plan", x: 620, y: 110, status: "done", config: NODE_SPECS.agent_plan.defaultConfig(), output: makeNodeOutput("agent_plan") },
        { id: "n4", type: "agent_generate", x: 920, y: 30, status: "idle", titleOverride: "③ 生成 (S1 默认路线)", config: { ...NODE_SPECS.agent_generate.defaultConfig(), variant: "default" }, output: null },
        { id: "n5", type: "agent_generate", x: 920, y: 270, status: "idle", titleOverride: "③ 生成 (S1-alt 解析高光)", config: { ...NODE_SPECS.agent_generate.defaultConfig(), variant: "alt" }, output: null },
        { id: "n6", type: "agent_review", x: 1225, y: 30, status: "idle", titleOverride: "④ 盲评 A (默认路线)", config: NODE_SPECS.agent_review.defaultConfig(), output: null },
        { id: "n7", type: "agent_review", x: 1225, y: 270, status: "idle", titleOverride: "④ 盲评 B (备选路线)", config: NODE_SPECS.agent_review.defaultConfig(), output: null },
      ];
      edges = [
        { id: "e1", from: "n1", fromPort: "image", to: "n2", toPort: "ref", type: "png" },
        { id: "e2", from: "n2", fromPort: "obs", to: "n3", toPort: "obs", type: "obs" },
        { id: "e3", from: "n1", fromPort: "image", to: "n3", toPort: "ref", type: "png" },
        { id: "e4", from: "n1", fromPort: "image", to: "n4", toPort: "ref", type: "png" },
        { id: "e5", from: "n3", fromPort: "plan", to: "n4", toPort: "plan", type: "plan" },
        { id: "e6", from: "n1", fromPort: "image", to: "n5", toPort: "ref", type: "png" },
        { id: "e7", from: "n3", fromPort: "plan", to: "n5", toPort: "plan", type: "plan" },
        { id: "e8", from: "n1", fromPort: "image", to: "n6", toPort: "ref", type: "png" },
        { id: "e9", from: "n4", fromPort: "preview", to: "n6", toPort: "cand", type: "png" },
        { id: "e10", from: "n1", fromPort: "image", to: "n7", toPort: "ref", type: "png" },
        { id: "e11", from: "n5", fromPort: "preview", to: "n7", toPort: "cand", type: "png" },
      ];
      selectedNodeId = "n5";
    } else if (key === "compose") {
      nodes = [
        { id: "c1", type: "ref_png", x: 40, y: 165, status: "done", config: { asset: "pink" }, output: makeNodeOutput("ref_png", { asset: "pink" }) },
        { id: "c2", type: "crop_probe", x: 330, y: 40, status: "idle", titleOverride: "裁剪探针 · 球体高光", config: { label: "左上高光", left: 78, top: 44, right: 320, bottom: 260 }, output: null },
        { id: "c3", type: "crop_probe", x: 330, y: 275, status: "idle", titleOverride: "裁剪探针 · 底部柔影", config: { label: "底部阴影", left: 105, top: 375, right: 415, bottom: 515 }, output: null },
        { id: "c4", type: "agent_generate", x: 625, y: 40, status: "idle", titleOverride: "③ 局部生成 · 球体", config: { ...NODE_SPECS.agent_generate.defaultConfig(), variant: "default" }, output: null },
        { id: "c5", type: "agent_generate", x: 625, y: 275, status: "idle", titleOverride: "③ 局部生成 · 柔影", config: { ...NODE_SPECS.agent_generate.defaultConfig(), variant: "alt" }, output: null },
        { id: "c6", type: "scene_compose", x: 930, y: 155, status: "idle", config: NODE_SPECS.scene_compose.defaultConfig(), output: null },
        { id: "c7", type: "live_webgl", x: 1230, y: 165, status: "idle", config: { time: 0.0 }, output: null },
      ];
      edges = [
        { id: "ce1", from: "c1", fromPort: "image", to: "c2", toPort: "image", type: "png" },
        { id: "ce2", from: "c1", fromPort: "image", to: "c3", toPort: "image", type: "png" },
        { id: "ce3", from: "c2", fromPort: "crop", to: "c4", toPort: "ref", type: "png" },
        { id: "ce4", from: "c3", fromPort: "crop", to: "c5", toPort: "ref", type: "png" },
        { id: "ce5", from: "c1", fromPort: "image", to: "c6", toPort: "ref", type: "png" },
        { id: "ce6", from: "c4", fromPort: "glsl", to: "c6", toPort: "elemA", type: "glsl" },
        { id: "ce7", from: "c5", fromPort: "glsl", to: "c6", toPort: "elemB", type: "glsl" },
        { id: "ce8", from: "c6", fromPort: "glsl", to: "c7", toPort: "glsl", type: "glsl" },
      ];
      selectedNodeId = "c6";
    } else {
      nodes = [
        { id: "l1", type: "ref_png", x: 35, y: 155, status: "done", config: { asset: "pink" }, output: makeNodeOutput("ref_png", { asset: "pink" }) },
        { id: "l2", type: "agent_observe", x: 315, y: 65, status: "done", config: NODE_SPECS.agent_observe.defaultConfig(), output: makeNodeOutput("agent_observe") },
        { id: "l3", type: "agent_plan", x: 595, y: 65, status: "done", config: NODE_SPECS.agent_plan.defaultConfig(), output: makeNodeOutput("agent_plan") },
        { id: "l4", type: "agent_generate", x: 595, y: 265, status: "idle", config: NODE_SPECS.agent_generate.defaultConfig(), output: null },
        { id: "l5", type: "uniform_opt", x: 890, y: 265, status: "idle", config: NODE_SPECS.uniform_opt.defaultConfig(), output: null },
        { id: "l6", type: "agent_review", x: 1185, y: 120, status: "idle", config: NODE_SPECS.agent_review.defaultConfig(), output: null },
        { id: "l7", type: "agent_diagnosis", x: 1185, y: 315, status: "idle", config: NODE_SPECS.agent_diagnosis.defaultConfig(), output: null },
      ];
      edges = [
        { id: "le1", from: "l1", fromPort: "image", to: "l2", toPort: "ref", type: "png" },
        { id: "le2", from: "l2", fromPort: "obs", to: "l3", toPort: "obs", type: "obs" },
        { id: "le3", from: "l1", fromPort: "image", to: "l3", toPort: "ref", type: "png" },
        { id: "le4", from: "l1", fromPort: "image", to: "l4", toPort: "ref", type: "png" },
        { id: "le5", from: "l3", fromPort: "plan", to: "l4", toPort: "plan", type: "plan" },
        { id: "le6", from: "l1", fromPort: "image", to: "l5", toPort: "ref", type: "png" },
        { id: "le7", from: "l4", fromPort: "glsl", to: "l5", toPort: "glsl", type: "glsl" },
        { id: "le8", from: "l1", fromPort: "image", to: "l6", toPort: "ref", type: "png" },
        { id: "le9", from: "l5", fromPort: "preview", to: "l6", toPort: "cand", type: "png" },
        { id: "le10", from: "l6", fromPort: "report", to: "l7", toPort: "report", type: "review" },
        { id: "le11", from: "l5", fromPort: "glsl", to: "l7", toPort: "glsl", type: "glsl" },
        { id: "le12", from: "l2", fromPort: "obs", to: "l7", toPort: "obs", type: "obs" },
      ];
      selectedNodeId = "l5";
    }
  }

  function makeNodeOutput(type, cfg = {}, upstream = {}) {
    if (type === "ref_png") {
      const kind = cfg.asset || "pink";
      const src = cfg.customDataUrl || assetDataUrl(kind);
      const dimTxt = cfg.customDataUrl ? "本地上传 RGBA 原图"
        : kind === "orange" ? "128 × 96 px · RGBA 原图"
        : kind === "cyan" ? "256 × 256 px · RGBA 原图"
        : "505 × 527 px · RGBA 原图";
      return { summary: dimTxt, thumb: src, tokens: 0, calls: 0 };
    }
    if (type === "crop_probe") {
      return { summary: `裁剪框 (${cfg.left},${cfg.top})–(${cfg.right},${cfg.bottom})`, thumb: upstream.image?.thumb || archive.documents.reference.body, tokens: 0, calls: 0, cropRect: cfg };
    }
    if (type === "agent_observe") {
      return { summary: "已产出 3 元素 · 8 特征 · 3 关系 · 12 锚点", data: archive.documents.elements?.body, tokens: 14200, calls: 5 };
    }
    if (type === "agent_plan") {
      return { summary: "整图方案 S1 + 1 项局部备选 · 9 个机制 M", data: archive.documents.sketches?.body, tokens: 16800, calls: 4 };
    }
    if (type === "agent_generate") {
      const alt = cfg.variant === "alt";
      const preview = alt ? archive.documents["candidate3-preview"].body : archive.documents["candidate1-preview"].body;
      const glsl = alt ? archive.documents["candidate3-code"].body : PARAMETERIZED_SPHERE_GLSL;
      return {
        summary: alt ? "候选 C001（解析高光 · 7 uniforms）" : "候选 C002（外置参数基线）",
        thumb: preview,
        glsl,
        alt,
        tokens: 21400,
        calls: 4,
      };
    }
    if (type === "uniform_opt") {
      return {
        summary: "readPixels 寻优 48 步 · MAE 18.3 → 3.4",
        thumb: archive.documents["candidate3-preview"].body,
        glsl: archive.documents["candidate3-code"].body,
        alt: true,
        tokens: 0,
        calls: 0,
      };
    }
    if (type === "scene_compose") {
      return {
        summary: "已合并双元素代码并重渲染验证",
        thumb: archive.documents["candidate3-preview"].body,
        glsl: PARAMETERIZED_SPHERE_GLSL,
        alt: true,
        tokens: 19600,
        calls: 3,
      };
    }
    if (type === "agent_review") {
      const good = upstream.cand?.alt;
      return {
        summary: good ? "V2 结论：未见重大问题（0 重大 · 1 轻微）" : "V2 结论：需要修订（3 重大 · 4 轻微）",
        verdict: good ? "ok" : "warn",
        data: good ? archive.documents["candidate3-review"]?.body : archive.documents["candidate1-review"]?.body,
        tokens: 11200,
        calls: 2,
      };
    }
    if (type === "agent_diagnosis") {
      return {
        summary: "归因：F5/F7 建议修订 GLSL 结构 · 已锁主体保护区",
        data: archive.documents["candidate1-diagnosis"]?.body,
        tokens: 8900,
        calls: 1,
      };
    }
    if (type === "live_webgl") {
      const glsl = upstream.glsl?.glsl || PARAMETERIZED_SPHERE_GLSL;
      return { summary: "WebGL2 实时片段着色器已挂载", glsl, liveGl: true, tokens: 0, calls: 0 };
    }
    return { summary: "执行完成", tokens: 0, calls: 0 };
  }

  // 真实裁剪缩略图生成
  async function generateCroppedThumb(srcUrl, rect) {
    const img = new Image();
    img.src = srcUrl;
    await img.decode();
    const l = Math.max(0, Math.min(img.naturalWidth - 1, Number(rect.left) || 0));
    const t = Math.max(0, Math.min(img.naturalHeight - 1, Number(rect.top) || 0));
    const w = Math.max(16, Math.min(img.naturalWidth - l, (Number(rect.right) || 200) - l));
    const h = Math.max(16, Math.min(img.naturalHeight - t, (Number(rect.bottom) || 200) - t));
    const c = document.createElement("canvas");
    c.width = w; c.height = h;
    c.getContext("2d").drawImage(img, l, t, w, h, 0, 0, w, h);
    return c.toDataURL("image/png");
  }

  function hasPath(startId, targetId) {
    const visited = new Set();
    const stack = [startId];
    while (stack.length) {
      const cur = stack.pop();
      if (cur === targetId) return true;
      if (visited.has(cur)) continue;
      visited.add(cur);
      for (const e of edges) {
        if (e.from === cur) stack.push(e.to);
      }
    }
    return false;
  }

  function connectPorts(fromNodeId, fromPortId, toNodeId, toPortId) {
    if (fromNodeId === toNodeId) { toast("不能连接同一节点的输入输出"); return false; }
    const fromN = nodes.find((n) => n.id === fromNodeId);
    const toN = nodes.find((n) => n.id === toNodeId);
    if (!fromN || !toN) return false;
    const outSpec = NODE_SPECS[fromN.type].outputs.find((p) => p.id === fromPortId);
    const inSpec = NODE_SPECS[toN.type].inputs.find((p) => p.id === toPortId);
    if (!outSpec || !inSpec) return false;

    if (outSpec.type !== inSpec.type) {
      toast(`契约拦截：端口类型不匹配（${PORT_TYPES[outSpec.type].label} ↛ ${PORT_TYPES[inSpec.type].label}）`);
      return false;
    }
    if (hasPath(toNodeId, fromNodeId)) {
      toast("拓扑拦截：不允许形成有向环路（DAG 约束）");
      return false;
    }

    // 同一输入端口替换旧连线，并将目标及下游已产出节点标记为待重跑
    edges = edges.filter((e) => !(e.to === toNodeId && e.toPort === toPortId));
    edges.push({
      id: `edge-${++idSeq}`,
      from: fromNodeId,
      fromPort: fromPortId,
      to: toNodeId,
      toPort: toPortId,
      type: outSpec.type,
    });
    markDownstreamStale(toNodeId, true);
    armedPort = null;
    toast(`已连接：${fromN.titleOverride || NODE_SPECS[fromN.type].title} → ${toN.titleOverride || NODE_SPECS[toN.type].title}`);
    renderGraph();
    renderInspector();
    renderHudStats();
    return true;
  }

  // Kahn 拓扑排序
  function topoOrder(subsetIds = null) {
    const set = subsetIds ? new Set(subsetIds) : new Set(nodes.map((n) => n.id));
    const inDeg = new Map([...set].map((id) => [id, 0]));
    for (const e of edges) {
      if (set.has(e.from) && set.has(e.to)) inDeg.set(e.to, inDeg.get(e.to) + 1);
    }
    const queue = [...set].filter((id) => inDeg.get(id) === 0);
    const ordered = [];
    while (queue.length) {
      const id = queue.shift();
      ordered.push(id);
      for (const e of edges) {
        if (e.from === id && set.has(e.to)) {
          inDeg.set(e.to, inDeg.get(e.to) - 1);
          if (inDeg.get(e.to) === 0) queue.push(e.to);
        }
      }
    }
    return ordered;
  }

  function downstreamSubgraph(startId) {
    const set = new Set();
    const stack = [startId];
    while (stack.length) {
      const cur = stack.pop();
      if (set.has(cur)) continue;
      set.add(cur);
      for (const e of edges) if (e.from === cur) stack.push(e.to);
    }
    return set;
  }

  function unreadyAncestors(targetId) {
    const needed = new Set([targetId]);
    const stack = [targetId];
    while (stack.length) {
      const cur = stack.pop();
      for (const e of edges) {
        if (e.to === cur) {
          const src = nodes.find((n) => n.id === e.from);
          if (src && (!src.output || src.status === "stale") && !needed.has(src.id)) {
            needed.add(src.id);
            stack.push(src.id);
          }
        }
      }
    }
    return needed;
  }

  function markDownstreamStale(sourceId, includeSelf = false) {
    const sub = downstreamSubgraph(sourceId);
    let count = 0;
    for (const id of sub) {
      if (!includeSelf && id === sourceId) continue;
      const node = nodes.find((n) => n.id === id);
      if (node && node.type !== "ref_png" && node.status === "done") {
        node.status = "stale";
        count++;
      }
    }
    return count;
  }

  async function executeNodes(orderIds) {
    if (runningGraph || !orderIds.length) return;
    runningGraph = true;
    abortRun = false;
    renderHudStats();
    renderInspector();

    let executedCount = 0;
    for (const nid of orderIds) {
      if (abortRun) break;
      const node = nodes.find((n) => n.id === nid);
      if (!node) continue;
      node.status = "running";
      renderGraph();
      renderInspector();
      await new Promise((r) => setTimeout(r, 240));
      if (abortRun) {
        node.status = node.output ? "stale" : "idle";
        break;
      }

      const upstream = {};
      for (const e of edges) {
        if (e.to === nid) {
          const srcNode = nodes.find((x) => x.id === e.from);
          if (srcNode?.output) upstream[e.toPort] = srcNode.output;
        }
      }

      const out = makeNodeOutput(node.type, node.config, upstream);
      if (node.type === "crop_probe" && upstream.image?.thumb) {
        try { out.thumb = await generateCroppedThumb(upstream.image.thumb, node.config); } catch {}
      }
      node.output = out;
      node.status = "done";
      executedCount++;
      renderGraph();
      renderInspector();
    }

    const wasAborted = abortRun;
    runningGraph = false;
    abortRun = false;
    renderGraph();
    renderInspector();
    renderHudStats();
    toast(wasAborted ? `已停止拓扑执行（已完成 ${executedCount} 个节点）` : `拓扑执行完成（共运行 ${executedCount} 个节点）`);
  }

  function autoLayout() {
    const order = topoOrder();
    const depth = new Map(order.map((id) => [id, 0]));
    for (const id of order) {
      const d = depth.get(id) || 0;
      for (const e of edges) {
        if (e.from === id) depth.set(e.to, Math.max(depth.get(e.to) || 0, d + 1));
      }
    }
    const buckets = new Map();
    for (const n of nodes) {
      const col = depth.get(n.id) ?? 0;
      if (!buckets.has(col)) buckets.set(col, []);
      buckets.get(col).push(n);
    }
    for (const [col, list] of buckets.entries()) {
      list.forEach((n, row) => {
        n.x = 50 + col * 296;
        n.y = 60 + row * 230 + (list.length === 1 ? 95 : 0);
      });
    }
    fitView();
    toast("已按有向无环图（DAG）层级自动排版");
  }

  function fitView() {
    if (!viewportEl || !nodes.length) return;
    const W = viewportEl.clientWidth || 900;
    const H = viewportEl.clientHeight || 650;
    const minX = Math.min(...nodes.map((n) => n.x));
    const maxX = Math.max(...nodes.map((n) => n.x + 244));
    const minY = Math.min(...nodes.map((n) => n.y));
    const maxY = Math.max(...nodes.map((n) => n.y + 195));
    const gw = Math.max(300, maxX - minX + 100);
    const gh = Math.max(240, maxY - minY + 120);
    zoom = Math.min(1.1, Math.max(0.48, Math.min(W / gw, H / gh)));
    panX = (W - (maxX + minX) * zoom) / 2;
    panY = (H - (maxY + minY) * zoom) / 2 + 12;
    applyTransform();
    renderEdgesAndMinimap();
  }

  function applyTransform() {
    if (!worldEl || !viewportEl) return;
    worldEl.style.transform = `translate(${panX}px, ${panY}px) scale(${zoom})`;
    const step = 22 * zoom;
    viewportEl.style.setProperty("--grid-step", `${step}px`);
    viewportEl.style.setProperty("--grid-ox", `${panX % step}px`);
    viewportEl.style.setProperty("--grid-oy", `${panY % step}px`);
    const zLbl = container.querySelector("#flow-zoom-label");
    if (zLbl) zLbl.textContent = `${Math.round(zoom * 100)}%`;
  }

  function findOpenSlot(baseX, baseY) {
    const overlaps = (cx, cy) => nodes.some((n) => Math.abs(n.x - cx) < 258 && Math.abs(n.y - cy) < 190);
    if (!overlaps(baseX, baseY)) return { x: baseX, y: baseY };
    const candidates = [
      [276, 0], [0, 210], [-276, 0], [0, -210],
      [276, 210], [276, -210], [-276, 210], [-276, -210],
      [552, 0], [552, 210], [0, 420],
    ];
    for (const [dx, dy] of candidates) {
      if (!overlaps(baseX + dx, baseY + dy)) return { x: baseX + dx, y: baseY + dy };
    }
    const maxRight = nodes.length ? Math.max(...nodes.map((n) => n.x)) + 296 : baseX;
    return { x: maxRight, y: baseY };
  }

  function addNode(type, worldX = null, worldY = null) {
    const spec = NODE_SPECS[type];
    if (!spec) return;
    const W = viewportEl?.clientWidth || 800;
    const H = viewportEl?.clientHeight || 600;
    let x = worldX ?? Math.round((W / 2 - panX) / zoom - 122);
    let y = worldY ?? Math.round((H / 2 - panY) / zoom - 80);
    if (worldX === null && worldY === null) {
      const slot = findOpenSlot(x, y);
      x = slot.x;
      y = slot.y;
    }
    const id = `n-${++idSeq}`;
    const cfg = spec.defaultConfig();
    const node = {
      id,
      type,
      x,
      y,
      status: type === "ref_png" ? "done" : "idle",
      config: cfg,
      output: type === "ref_png" ? makeNodeOutput("ref_png", cfg) : null,
    };
    nodes.push(node);
    selectedNodeId = id;
    selectedEdgeId = null;
    renderGraph();
    renderInspector();
    renderHudStats();
    toast(`已添加节点：${spec.title}`);
  }

  function deleteSelected() {
    if (runningGraph) { toast("拓扑运行期间请先停止执行再删除节点或连线"); return; }
    if (selectedEdgeId) {
      const removed = edges.find((e) => e.id === selectedEdgeId);
      edges = edges.filter((e) => e.id !== selectedEdgeId);
      if (removed) markDownstreamStale(removed.to, true);
      selectedEdgeId = null;
      renderGraph();
      renderInspector();
      renderHudStats();
      toast("已断开连线");
      return;
    }
    if (selectedNodeId) {
      const target = nodes.find((n) => n.id === selectedNodeId);
      const affected = edges.filter((e) => e.from === selectedNodeId).map((e) => e.to);
      nodes = nodes.filter((n) => n.id !== selectedNodeId);
      edges = edges.filter((e) => e.from !== selectedNodeId && e.to !== selectedNodeId);
      affected.forEach((tid) => markDownstreamStale(tid, true));
      selectedNodeId = nodes[0]?.id || null;
      renderGraph();
      renderInspector();
      renderHudStats();
      if (target) toast(`已删除节点：${target.titleOverride || NODE_SPECS[target.type].title}`);
    }
  }

  // 在 live_webgl 节点卡片内直接渲染真实 WebGL2 画面
  function mountMiniWebglNodes() {
    for (const n of nodes) {
      if (n.type !== "live_webgl" || !n.output?.glsl) continue;
      const cv = nodesLayer.querySelector(`canvas[data-mini-gl="${n.id}"]`);
      if (!cv) continue;
      const gl = cv.getContext("webgl2", { preserveDrawingBuffer: true });
      if (!gl) continue;
      const vs = gl.createShader(gl.VERTEX_SHADER);
      gl.shaderSource(vs, `#version 300 es\nvoid main(){vec2 p=vec2(float((gl_VertexID<<1)&2),float(gl_VertexID&2));gl_Position=vec4(p*2.0-1.0,0.0,1.0);}`);
      gl.compileShader(vs);
      const fs = gl.createShader(gl.FRAGMENT_SHADER);
      // 为参数化着色器注入默认值以便迷你节点直接渲染
      const hydrated = n.output.glsl.replace(
        /^\s*uniform\s+(float|vec3)\s+([A-Za-z_]\w*)\s*;(.*)$/gm,
        (_, type, name, tail) => {
          const dm = tail.match(/default=([+-]?[\d.,]+)/);
          if (!dm) return `const ${type} ${name} = ${type}(0.5);`;
          return type === "float" ? `const float ${name} = ${dm[1]};` : `const vec3 ${name} = vec3(${dm[1]});`;
        }
      );
      gl.shaderSource(fs, `#version 300 es\nprecision highp float;\nuniform vec3 iResolution;\nuniform float iTime;\nout vec4 O;\n#line 1\n${hydrated}\nvoid main(){mainImage(O,gl_FragCoord.xy);}`);
      gl.compileShader(fs);
      if (!gl.getShaderParameter(fs, gl.COMPILE_STATUS)) continue;
      const prog = gl.createProgram();
      gl.attachShader(prog, vs); gl.attachShader(prog, fs); gl.linkProgram(prog);
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) continue;
      gl.viewport(0, 0, cv.width, cv.height);
      gl.useProgram(prog);
      const rLoc = gl.getUniformLocation(prog, "iResolution");
      const tLoc = gl.getUniformLocation(prog, "iTime");
      if (rLoc) gl.uniform3f(rLoc, cv.width, cv.height, 1);
      if (tLoc) gl.uniform1f(tLoc, Number(n.config.time) || 0);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      try { n.output.thumb = cv.toDataURL("image/png"); } catch {}
      gl.deleteShader(vs); gl.deleteShader(fs); gl.deleteProgram(prog);
    }
  }

  function portPosition(nodeId, portId, dir) {
    const pin = nodesLayer?.querySelector(`.flow-node[data-node-id="${nodeId}"] .port-pin[data-port-id="${portId}"][data-port-dir="${dir}"] .port-dot`);
    const node = nodes.find((n) => n.id === nodeId);
    if (!node) return { x: 0, y: 0 };
    if (!pin || !worldEl) {
      return { x: node.x + (dir === "out" ? 240 : 4), y: node.y + 58 };
    }
    const wr = worldEl.getBoundingClientRect();
    const pr = pin.getBoundingClientRect();
    return {
      x: (pr.left + pr.width / 2 - wr.left) / zoom,
      y: (pr.top + pr.height / 2 - wr.top) / zoom,
    };
  }

  function bezierPath(x1, y1, x2, y2) {
    const dx = Math.max(55, Math.abs(x2 - x1) * 0.48);
    return `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
  }

  function renderEdgesAndMinimap() {
    if (!edgesSvg) return;
    const offset = 4000;
    const pathsHtml = edges.map((e) => {
      const a = portPosition(e.from, e.fromPort, "out");
      const b = portPosition(e.to, e.toPort, "in");
      const d = bezierPath(a.x + offset, a.y + offset, b.x + offset, b.y + offset);
      const col = PORT_TYPES[e.type]?.color || "#b9a5ff";
      const toNode = nodes.find((n) => n.id === e.to);
      const isRun = toNode?.status === "running";
      const isSel = selectedEdgeId === e.id;
      return `
        <g class="flow-edge-group ${isSel ? "selected" : ""} ${isRun ? "running" : ""}" style="color:${col}" data-edge-id="${e.id}">
          <path class="flow-edge-hit" d="${d}" data-edge-id="${e.id}"></path>
          <path class="flow-edge-path" d="${d}" stroke="${col}"></path>
        </g>`;
    }).join("");

    let previewHtml = "";
    if (dragWire?.moved) {
      const a = portPosition(dragWire.fromNode, dragWire.fromPort, "out");
      const d = bezierPath(a.x + offset, a.y + offset, dragWire.x + offset, dragWire.y + offset);
      const col = PORT_TYPES[dragWire.type]?.color || "#b9a5ff";
      previewHtml = `<path class="flow-wire-preview" d="${d}" stroke="${col}"></path>`;
    }

    edgesSvg.innerHTML = pathsHtml + previewHtml;

    // 渲染左下角小地图（含实时当前屏幕视野矩形框）
    if (minimapSvg && nodes.length) {
      const vpW = (viewportEl?.clientWidth || 800) / zoom;
      const vpH = (viewportEl?.clientHeight || 600) / zoom;
      const vpX = -panX / zoom;
      const vpY = -panY / zoom;
      const minX = Math.min(...nodes.map((n) => n.x), vpX) - 60;
      const maxX = Math.max(...nodes.map((n) => n.x + 244), vpX + vpW) + 60;
      const minY = Math.min(...nodes.map((n) => n.y), vpY) - 60;
      const maxY = Math.max(...nodes.map((n) => n.y + 180), vpY + vpH) + 60;
      const vw = Math.max(400, maxX - minX);
      const vh = Math.max(260, maxY - minY);
      lastMinimapBounds = { minX, minY, vw, vh };
      minimapSvg.setAttribute("viewBox", `${minX} ${minY} ${vw} ${vh}`);
      minimapSvg.innerHTML =
        edges.map((e) => {
          const fn = nodes.find((n) => n.id === e.from);
          const tn = nodes.find((n) => n.id === e.to);
          if (!fn || !tn) return "";
          return `<line x1="${fn.x + 230}" y1="${fn.y + 55}" x2="${tn.x + 10}" y2="${tn.y + 55}" stroke="${PORT_TYPES[e.type]?.color || "#888"}" stroke-width="6" opacity="0.65"/>`;
        }).join("") +
        nodes.map((n) => {
          const sp = NODE_SPECS[n.type];
          return `<rect x="${n.x}" y="${n.y}" width="244" height="120" rx="14" fill="${selectedNodeId === n.id ? "#3a315e" : "#222534"}" stroke="${sp.accent}" stroke-width="8"/>`;
        }).join("") +
        `<rect data-minimap-vp x="${Math.round(vpX)}" y="${Math.round(vpY)}" width="${Math.round(vpW)}" height="${Math.round(vpH)}" rx="12" fill="rgba(185,165,255,0.08)" stroke="#b9a5ff" stroke-width="8" stroke-dasharray="22 12"/>`;
    }
  }

  function renderGraph() {
    if (!nodesLayer) return;
    const connectedIn = new Set(edges.map((e) => `${e.to}:${e.toPort}`));
    const connectedOut = new Set(edges.map((e) => `${e.from}:${e.fromPort}`));
    const activeWireType = dragWire?.type || armedPort?.type || null;
    const activeFromNode = dragWire?.fromNode || armedPort?.nodeId || null;

    nodesLayer.innerHTML = nodes.map((n) => {
      const spec = NODE_SPECS[n.type];
      const title = n.titleOverride || spec.title;
      const stPill = n.status === "running"
        ? `<span class="pill tone-wait">运行中</span>`
        : n.status === "stale"
          ? `<span class="pill tone-wait">已过期·待重跑</span>`
          : n.status === "done"
            ? `<span class="pill tone-done">${spec.badge === "盲评隔离" ? "盲评完成" : "就绪"}</span>`
            : `<span class="pill tone-plain">${esc(spec.badge)}</span>`;

      const inPorts = spec.inputs.map((p) => {
        const pt = PORT_TYPES[p.type];
        const isConn = connectedIn.has(`${n.id}:${p.id}`);
        const compat = activeWireType && activeFromNode !== n.id && p.type === activeWireType && !hasPath(n.id, activeFromNode);
        const incompat = activeWireType && !compat;
        return `
          <button type="button" class="port-pin ${pt.cls} ${isConn ? "connected" : ""} ${compat ? "compatible" : ""} ${incompat ? "incompatible" : ""}"
            data-node-id="${n.id}" data-port-id="${p.id}" data-port-dir="in" data-port-type="${p.type}" title="输入端口：${esc(p.label)} (${pt.label})">
            <span class="port-dot" aria-hidden="true"></span>
            <span>${esc(p.label)}</span>
          </button>`;
      }).join("");

      const outPorts = spec.outputs.map((p) => {
        const pt = PORT_TYPES[p.type];
        const isConn = connectedOut.has(`${n.id}:${p.id}`);
        const isArmed = armedPort?.nodeId === n.id && armedPort?.portId === p.id;
        return `
          <button type="button" class="port-pin ${pt.cls} ${isConn ? "connected" : ""} ${isArmed ? "armed" : ""}"
            data-node-id="${n.id}" data-port-id="${p.id}" data-port-dir="out" data-port-type="${p.type}" title="输出端口：拖拽或单击连线 (${pt.label})">
            <span>${esc(p.label)}</span>
            <span class="port-dot" aria-hidden="true"></span>
          </button>`;
      }).join("");

      let bodyHtml = `<span class="tiny">${esc(spec.desc)}</span>`;
      if (n.output) {
        if (n.output.liveGl) {
          bodyHtml = `<div class="flow-node-thumb"><canvas data-mini-gl="${n.id}" width="180" height="180"></canvas></div><div class="flow-node-summary">${esc(n.output.summary)}</div>`;
        } else if (n.output.thumb) {
          bodyHtml = `<div class="flow-node-thumb"><img src="${n.output.thumb}" alt="${esc(title)}" draggable="false"></div><div class="flow-node-summary">${esc(n.output.summary)}</div>`;
        } else {
          bodyHtml = `<div class="flow-node-summary" style="border-left:2px solid ${spec.accent}">${esc(n.output.summary)}</div>`;
        }
      }

      return `
        <article class="flow-node ${selectedNodeId === n.id ? "selected" : ""} status-${n.status}" data-node-id="${n.id}" style="left:${n.x}px;top:${n.y}px">
          <div class="flow-node-head">
            <button type="button" class="node-drag-handle" data-drag-node="${n.id}" aria-label="移动节点 ${esc(title)}，聚焦时可用方向键微调位置">⋮⋮</button>
            <span class="flow-node-title" title="${esc(title)}">${esc(title)}</span>
            ${stPill}
          </div>
          <div class="flow-node-ports">
            <div class="port-col-in">${inPorts}</div>
            <div class="port-col-out">${outPorts}</div>
          </div>
          <div class="flow-node-body">${bodyHtml}</div>
        </article>
      `;
    }).join("");

    mountMiniWebglNodes();
    requestAnimationFrame(() => renderEdgesAndMinimap());
  }

  function renderHudStats() {
    const statEl = container?.querySelector("#flow-stats-text");
    if (!statEl) return;
    const totalTokens = nodes.reduce((s, n) => s + (n.output?.tokens || 0), 0);
    const totalCalls = nodes.reduce((s, n) => s + (n.output?.calls || 0), 0);
    const staleCount = nodes.filter((n) => n.status === "stale").length;
    statEl.textContent = `${nodes.length} 节点 · ${edges.length} 连线${staleCount ? ` · ${staleCount} 待重跑` : ""} · 累计 ${totalCalls} 次调用 / ${(totalTokens / 1000).toFixed(1)}k token`;
    const runBtn = container?.querySelector("#flow-run-all");
    if (runBtn) {
      runBtn.disabled = false;
      runBtn.className = runningGraph ? "btn xs danger" : "btn xs primary";
      runBtn.textContent = runningGraph ? "■ 停止执行" : "▶ 运行整图拓扑";
    }
    const tplSel = container?.querySelector("#flow-template-select");
    if (tplSel) tplSel.disabled = runningGraph;
    const rstBtn = container?.querySelector("#flow-reset-status");
    if (rstBtn) rstBtn.disabled = runningGraph;
  }

  function renderInspector() {
    if (!inspectorEl) return;
    const n = nodes.find((x) => x.id === selectedNodeId);
    if (!n) {
      inspectorEl.innerHTML = `
        <div class="cockpit-head"><h2>画布与连线说明</h2></div>
        <div class="cockpit-scroll">
          <div class="sketch-preview-card">
            <strong>如何自由编排 Agent？</strong>
            <span class="tiny">1. 点击左侧任一模块添加到画布（或在空白处右键快捷添加）；<br>2. 从右侧输出圆点<b>拖拽</b>（或<b>单击</b>输出点再单击高亮的同色输入点）完成强类型连线；<br>3. 点击顶部「▶ 运行整图拓扑」，按 DAG 顺序流式调用各节点。</span>
          </div>
          <div class="sketch-preview-card">
            <strong>强类型契约守卫</strong>
            <div style="display:grid;gap:5px;margin-top:4px">
              ${Object.entries(PORT_TYPES).map(([, v]) => `<div class="${v.cls}" style="display:flex;align-items:center;gap:7px;font-size:11.5px"><span class="port-dot" style="background:${v.color}"></span><span>${v.label}</span></div>`).join("")}
            </div>
          </div>
        </div>
      `;
      return;
    }

    const spec = NODE_SPECS[n.type];
    const title = n.titleOverride || spec.title;
    let cfgFields = "";

    if (n.type === "ref_png") {
      cfgFields = `
        <div class="field">
          <label for="fn-asset">选择内置或上传参考图</label>
          <select id="fn-asset" data-cfg="asset">
            <option value="pink" ${n.config.asset === "pink" ? "selected" : ""}>粉色光泽球 (505×527)</option>
            <option value="orange" ${n.config.asset === "orange" ? "selected" : ""}>橙色圆形 (128×96)</option>
            <option value="cyan" ${n.config.asset === "cyan" ? "selected" : ""}>T-C1-01 青色弥散光团</option>
          </select>
        </div>
        <label class="btn xs secondary" style="position:relative;overflow:hidden;cursor:pointer">
          上传本地 PNG 到此节点
          <input type="file" id="fn-upload-png" accept="image/png,.png" style="position:absolute;inset:0;opacity:0;cursor:pointer">
        </label>`;
    } else if (n.type === "crop_probe") {
      cfgFields = `
        <div class="field"><label>探针标签</label><input type="text" data-cfg="label" value="${esc(n.config.label || "")}"></div>
        <div class="field">
          <label>裁剪像素区域 (left, top, right, bottom)</label>
          <div style="display:grid;grid-template-columns:repeat(2,1fr);gap:6px">
            ${["left", "top", "right", "bottom"].map((k) => `<input type="number" data-cfg-num="${k}" value="${n.config[k]}" placeholder="${k}">`).join("")}
          </div>
        </div>`;
    } else if (n.type === "agent_generate") {
      cfgFields = `
        <div class="field">
          <label>方案路线与备选</label>
          <select data-cfg="variant">
            <option value="default" ${n.config.variant === "default" ? "selected" : ""}>S1 · 默认组合（参数外置版）</option>
            <option value="alt" ${n.config.variant === "alt" ? "selected" : ""}>S1 · 备选 1（解析距离场月牙高光）</option>
          </select>
        </div>
        <div class="field"><label>补充生成提示词</label><textarea rows="2" data-cfg="prompt">${esc(n.config.prompt || "")}</textarea></div>
        <label style="display:flex;align-items:center;gap:7px;font-size:12px">
          <input type="checkbox" data-cfg-bool="visualMemory" ${n.config.visualMemory ? "checked" : ""}>
          <span>启用 VISTA 按需视觉记忆</span>
        </label>`;
    } else if (n.type === "agent_review") {
      cfgFields = `
        <div class="sketch-preview-card" style="border-left:2px solid var(--red)">
          <span class="tiny">🛡 <b>严格盲评隔离</b>：此节点物理上不暴露观察 E/F/R、规划 M/S 与 GLSL 端口，防止模型顺着代码放水。</span>
        </div>
        <div class="field">
          <label>评审协议</label>
          <select data-cfg="protocol">
            <option value="visual_review_v2" ${n.config.protocol === "visual_review_v2" ? "selected" : ""}>V2 逐项评审</option>
            <option value="visual_review_v1" ${n.config.protocol === "visual_review_v1" ? "selected" : ""}>V1 六维汇总</option>
          </select>
        </div>
        <div class="field"><label>评审关注点</label><textarea rows="2" data-cfg="focus">${esc(n.config.focus || "")}</textarea></div>`;
    } else if (n.type === "uniform_opt") {
      cfgFields = `
        <div class="field"><label>允许寻优的 uniform 白名单</label><input type="text" data-cfg="whitelist" class="mono" value="${esc(n.config.whitelist || "")}"></div>
        <label style="display:flex;align-items:center;gap:7px;font-size:12px">
          <input type="checkbox" data-cfg-bool="lockProtected" ${n.config.lockProtected ? "checked" : ""}>
          <span>启用已匹配保护区硬约束</span>
        </label>`;
    } else if (n.type === "scene_compose") {
      cfgFields = `
        <div class="field"><label>组合布局要求 (run_scene_generation)</label><input type="text" data-cfg="layout" value="${esc(n.config.layout || "")}"></div>
        <div class="field"><label>整图背景</label><input type="text" data-cfg="background" value="${esc(n.config.background || "")}"></div>`;
    } else if (n.type === "live_webgl") {
      cfgFields = `
        <div class="field"><label>实时预览时刻 iTime (s)</label><input type="number" step="0.2" data-cfg-num="time" value="${n.config.time ?? 0}"></div>`;
    } else if (n.config.prompt !== undefined) {
      cfgFields = `<div class="field"><label>角色任务提示词</label><textarea rows="3" data-cfg="prompt">${esc(n.config.prompt)}</textarea></div>`;
    }

    inspectorEl.innerHTML = `
      <div class="cockpit-head">
        <h2>节点配置与产物</h2>
        <span class="pill tone-active no-dot">${esc(spec.badge)}</span>
      </div>
      <div class="cockpit-scroll">
        <div class="field">
          <label>节点显示名称</label>
          <input type="text" data-node-title value="${esc(title)}">
        </div>
        ${cfgFields}

        <div style="display:flex;gap:6px;flex-wrap:wrap;padding-top:4px">
          <button type="button" class="btn xs primary" data-exec-single="${n.id}" ${runningGraph ? "disabled" : ""}>▶ 仅运行此节点</button>
          <button type="button" class="btn xs secondary" data-exec-downstream="${n.id}" ${runningGraph ? "disabled" : ""}>⏭ 从此向后运行</button>
          <button type="button" class="btn xs danger" data-del-node="${n.id}">删除</button>
        </div>

        <details class="accordion" open>
          <summary><span>当前节点产物预览</span><span class="tiny mono">${n.status === "done" ? "已产出" : n.status === "stale" ? "已过期（需重跑）" : "待运行"}</span></summary>
          <div class="accordion-body">
            ${n.output ? `
              ${n.status === "stale" ? `<p class="tiny" style="color:var(--amber)">⚠ 上游输入或本节点配置已变更，以下为旧产物快照，请点击重跑更新。</p>` : ""}
              <p class="tiny" style="color:var(--ink-2)">${esc(n.output.summary)}</p>
              ${n.output.thumb ? `<div class="mini-drop-thumb"><img src="${n.output.thumb}" alt="节点产出图"></div>` : ""}
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                ${n.output.glsl ? `<button type="button" class="btn xs primary" data-send-node-lab="${n.id}">送入 GLSL 沙盒调参 →</button>` : ""}
                ${n.output.data ? `<button type="button" class="btn xs secondary" data-open-node-json="${n.id}">查看结构化 JSON ↗</button>` : ""}
                ${n.output.thumb || n.output.glsl || n.output.data ? `<button type="button" class="btn xs secondary" data-save-node-studio="${n.id}">存为工作台记录 →</button>` : ""}
              </div>
            ` : `<p class="tiny">尚未执行。点击上方「▶ 仅运行此节点」或画布顶栏「▶ 运行整图拓扑」生成真实产物。</p>`}
          </div>
        </details>
      </div>
    `;
  }

  function init(el) {
    container = el;
    loadTemplate("parallel");

    const groups = ["输入与图像底座", "认知层 · 5 大专精 Agent", "确定性底座与高级组合"];
    const paletteHtml = groups.map((g) => `
      <div>
        <div class="palette-group-title"><span>${g}</span></div>
        ${Object.entries(NODE_SPECS).filter(([, s]) => s.group === g).map(([type, s]) => `
          <button type="button" class="palette-btn" draggable="true" data-add-node="${type}">
            <span class="palette-icon" style="background:${s.accent}22;color:${s.accent};border:1px solid ${s.accent}55">${s.icon}</span>
            <span class="palette-meta"><strong>${esc(s.title)}</strong><small>${esc(s.desc)}</small></span>
          </button>`).join("")}
      </div>
    `).join("");

    container.innerHTML = `
      <div class="flow-shell ${paletteCollapsed ? "palette-collapsed" : ""}" id="flow-shell">
        <aside class="flow-palette" aria-label="Agent 与确定性节点库">
          <div class="sidebar-head">
            <div class="sidebar-title-row">
              <h2>节点组件库</h2>
              <span class="tiny">拖拽或点击</span>
            </div>
            <div class="field">
              <label class="tiny" for="flow-template-select">预置编排模板</label>
              <select id="flow-template-select">
                <option value="parallel">模板 1 · 双路线并行探索与盲评</option>
                <option value="compose">模板 2 · 局部裁剪 + 两元素整图组合</option>
                <option value="closedloop">模板 3 · 寻优 + 盲评 + 诊断全闭环</option>
              </select>
            </div>
          </div>
          <div class="palette-scroll">${paletteHtml}</div>
        </aside>

        <div class="flow-viewport" id="flow-viewport" tabindex="0" aria-label="Agent 自由编排二维画布（拖拽平移，滚轮缩放，右键快捷添加节点）">
          <div class="flow-hud-top">
            <div class="flow-hud-bar">
              <button type="button" class="icon-btn" id="flow-toggle-palette" title="收起/展开左侧节点库">◧</button>
              <button type="button" class="btn xs primary" id="flow-run-all">▶ 运行整图拓扑</button>
              <button type="button" class="btn xs secondary" id="flow-auto-layout">✦ 自动排版</button>
              <button type="button" class="btn xs secondary" id="flow-reset-status">⟲ 重置待跑</button>
              <span class="tiny mono" id="flow-stats-text" style="padding:0 6px"></span>
            </div>
            <div class="flow-hud-bar">
              <span class="tiny">拖拽节点移动（Shift 吸附）· 拖拽/单击端口连线</span>
              <button type="button" class="btn xs secondary" id="flow-toggle-inspector">属性栏 ▸</button>
            </div>
          </div>

          <div class="flow-world" id="flow-world">
            <svg class="flow-edges" id="flow-edges"></svg>
            <div id="flow-nodes-layer"></div>
          </div>

          <div class="flow-hud-bottom">
            <div class="flow-minimap" title="全局缩略小地图"><svg id="flow-minimap-svg" preserveAspectRatio="xMidYMid meet"></svg></div>
            <div class="flow-hud-bar">
              <button type="button" class="icon-btn" data-flow-zoom="0.82" aria-label="缩小画布">−</button>
              <button type="button" class="btn xs secondary" id="flow-fit-btn"><span id="flow-zoom-label">92%</span> · 适应</button>
              <button type="button" class="icon-btn" data-flow-zoom="1.22" aria-label="放大画布">＋</button>
            </div>
          </div>

          <div id="flow-context-menu" class="flow-context-menu" hidden></div>
          <div id="flow-live-region" class="sr-only" aria-live="polite"></div>
        </div>

        <aside class="flow-inspector" id="flow-inspector" aria-label="所选节点属性与输出"></aside>
      </div>
    `;

    viewportEl = container.querySelector("#flow-viewport");
    worldEl = container.querySelector("#flow-world");
    edgesSvg = container.querySelector("#flow-edges");
    nodesLayer = container.querySelector("#flow-nodes-layer");
    inspectorEl = container.querySelector("#flow-inspector");
    minimapSvg = container.querySelector("#flow-minimap-svg");
    liveRegionEl = container.querySelector("#flow-live-region");
    contextMenuEl = container.querySelector("#flow-context-menu");

    bindCanvasEvents();
    applyTransform();
    renderGraph();
    renderInspector();
    renderHudStats();
  }

  function bindCanvasEvents() {
    const shell = container.querySelector("#flow-shell");

    // 左侧点击或拖拽添加节点 & 切换模板
    const paletteEl = container.querySelector(".flow-palette");
    paletteEl.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-add-node]");
      if (btn) addNode(btn.dataset.addNode);
    });
    paletteEl.addEventListener("dragstart", (e) => {
      const btn = e.target.closest("button[data-add-node]");
      if (!btn || !e.dataTransfer) return;
      e.dataTransfer.setData("text/plain", btn.dataset.addNode);
      e.dataTransfer.effectAllowed = "copy";
    });
    viewportEl.addEventListener("dragover", (e) => {
      if (e.dataTransfer?.types?.includes("text/plain")) {
        e.preventDefault();
        e.dataTransfer.dropEffect = "copy";
      }
    });
    viewportEl.addEventListener("drop", (e) => {
      const type = e.dataTransfer?.getData("text/plain");
      if (!type || !NODE_SPECS[type]) return;
      e.preventDefault();
      const vr = viewportEl.getBoundingClientRect();
      const wx = Math.round((e.clientX - vr.left - panX) / zoom - 122);
      const wy = Math.round((e.clientY - vr.top - panY) / zoom - 32);
      addNode(type, wx, wy);
    });
    container.querySelector("#flow-template-select").addEventListener("change", (e) => {
      loadTemplate(e.target.value);
      renderGraph();
      renderInspector();
      renderHudStats();
      setTimeout(fitView, 30);
      toast(`已切换至：${e.target.selectedOptions[0].textContent}`);
    });

    // 半屏自适应收折左侧组件库（与 Studio 左栏一致）
    window.addEventListener("resize", () => {
      if (paletteUserToggled) return;
      const shouldCollapse = window.innerWidth <= 1120;
      if (paletteCollapsed !== shouldCollapse) {
        paletteCollapsed = shouldCollapse;
        shell.classList.toggle("palette-collapsed", paletteCollapsed);
      }
    });

    // HUD 工具栏
    container.querySelector("#flow-toggle-palette").addEventListener("click", () => {
      paletteUserToggled = true;
      paletteCollapsed = !paletteCollapsed;
      shell.classList.toggle("palette-collapsed", paletteCollapsed);
    });
    container.querySelector("#flow-toggle-inspector").addEventListener("click", () => {
      inspectorCollapsed = !inspectorCollapsed;
      shell.classList.toggle("inspector-collapsed", inspectorCollapsed);
    });
    container.querySelector("#flow-run-all").addEventListener("click", () => {
      if (runningGraph) {
        abortRun = true;
        return;
      }
      void executeNodes(topoOrder());
    });
    container.querySelector("#flow-auto-layout").addEventListener("click", () => autoLayout());
    container.querySelector("#flow-reset-status").addEventListener("click", () => {
      if (runningGraph) return;
      nodes.forEach((n) => {
        if (n.type !== "ref_png") { n.status = "idle"; n.output = null; }
      });
      renderGraph(); renderInspector(); renderHudStats();
      toast("已重置所有下游节点为待运行状态");
    });

    // 点击或拖拽左下角小地图快速跳转主视野
    const minimapBox = container.querySelector(".flow-minimap");
    let minimapDragId = null;
    function jumpFromMinimap(ev) {
      const r = minimapSvg.getBoundingClientRect();
      if (!r.width || !r.height) return;
      const rx = (ev.clientX - r.left) / r.width;
      const ry = (ev.clientY - r.top) / r.height;
      const wx = lastMinimapBounds.minX + rx * lastMinimapBounds.vw;
      const wy = lastMinimapBounds.minY + ry * lastMinimapBounds.vh;
      panX = (viewportEl.clientWidth || 800) / 2 - wx * zoom;
      panY = (viewportEl.clientHeight || 600) / 2 - wy * zoom;
      applyTransform();
      renderEdgesAndMinimap();
    }
    minimapBox.addEventListener("pointerdown", (ev) => {
      if (ev.button !== 0) return;
      ev.stopPropagation();
      minimapDragId = ev.pointerId;
      try { minimapBox.setPointerCapture(ev.pointerId); } catch {}
      jumpFromMinimap(ev);
    });
    minimapBox.addEventListener("pointermove", (ev) => {
      if (minimapDragId === ev.pointerId) jumpFromMinimap(ev);
    });
    minimapBox.addEventListener("pointerup", (ev) => {
      if (minimapDragId === ev.pointerId) minimapDragId = null;
    });
    minimapBox.addEventListener("pointercancel", () => { minimapDragId = null; });
    container.querySelector("#flow-fit-btn").addEventListener("click", () => fitView());
    container.querySelectorAll("[data-flow-zoom]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const factor = Number(btn.dataset.flowZoom);
        zoom = Math.min(1.8, Math.max(0.42, zoom * factor));
        applyTransform();
        renderEdgesAndMinimap();
      });
    });

    // 画布滚轮围绕光标平滑缩放
    viewportEl.addEventListener("wheel", (e) => {
      e.preventDefault();
      contextMenuEl.hidden = true;
      const r = viewportEl.getBoundingClientRect();
      const mx = e.clientX - r.left;
      const my = e.clientY - r.top;
      const oldZ = zoom;
      zoom = Math.min(1.85, Math.max(0.4, oldZ * (e.deltaY < 0 ? 1.1 : 1 / 1.1)));
      panX = mx - ((mx - panX) / oldZ) * zoom;
      panY = my - ((my - panY) / oldZ) * zoom;
      applyTransform();
      renderEdgesAndMinimap();
    }, { passive: false });

    // 右键空白画布快捷添加节点菜单
    viewportEl.addEventListener("contextmenu", (e) => {
      if (e.target.closest(".flow-node, .flow-hud-bar")) return;
      e.preventDefault();
      const vr = viewportEl.getBoundingClientRect();
      const wx = Math.round((e.clientX - vr.left - panX) / zoom - 110);
      const wy = Math.round((e.clientY - vr.top - panY) / zoom - 24);
      contextMenuEl.style.left = `${Math.min(window.innerWidth - 220, e.clientX)}px`;
      contextMenuEl.style.top = `${Math.min(window.innerHeight - 310, e.clientY)}px`;
      contextMenuEl.innerHTML = `<div class="tiny" style="padding:4px 8px">在此处添加节点</div>` +
        Object.entries(NODE_SPECS).map(([t, s]) => `<button type="button" data-ctx-add="${t}"><span>${esc(s.title)}</span><span class="tiny mono">${s.icon}</span></button>`).join("");
      contextMenuEl.hidden = false;
      contextMenuEl.onclick = (ev) => {
        const b = ev.target.closest("button[data-ctx-add]");
        if (b) { addNode(b.dataset.ctxAdd, wx, wy); contextMenuEl.hidden = true; }
      };
    });

    // 节点整卡自由拖拽（端口引脚独立用于连线；保留手柄按钮供键盘方向键无障碍微调）
    let activeDrag = null;

    function finishNodeDrag() {
      if (!activeDrag) return;
      activeDrag.card.classList.remove("dragging");
      activeDrag.handle?.classList.remove("dragging");
      if (activeDrag.moved) {
        announce(`${activeDrag.node.titleOverride || NODE_SPECS[activeDrag.node.type].title} 已移动`);
      }
      activeDrag = null;
    }

    nodesLayer.addEventListener("pointerdown", (e) => {
      contextMenuEl.hidden = true;

      // 1. 输出端口按下准备拖拽连线（不重建 DOM，确保原地单击可正常触发 click）
      const outPin = e.target.closest(".port-pin[data-port-dir='out']");
      if (outPin && e.button === 0) {
        e.stopPropagation();
        const vr = viewportEl.getBoundingClientRect();
        dragWire = {
          pointerId: e.pointerId,
          fromNode: outPin.dataset.nodeId,
          fromPort: outPin.dataset.portId,
          type: outPin.dataset.portType,
          startX: e.clientX,
          startY: e.clientY,
          moved: false,
          x: (e.clientX - vr.left - panX) / zoom,
          y: (e.clientY - vr.top - panY) / zoom,
        };
        return;
      }

      // 2. 输入端口留给单击连线，不触发整卡拖拽
      const inPin = e.target.closest(".port-pin[data-port-dir='in']");
      if (inPin && e.button === 0) {
        e.stopPropagation();
        return;
      }

      // 3. 按住节点卡片任意非端口区域（标题栏、手柄、缩略图、正文）均可自由拖动节点
      const card = e.target.closest(".flow-node");
      if (card && e.button === 0 && !e.target.closest("input, select, textarea, a")) {
        e.stopPropagation();
        const nid = card.dataset.nodeId;
        const node = nodes.find((n) => n.id === nid);
        if (!node) return;
        selectedNodeId = nid;
        selectedEdgeId = null;
        nodesLayer.querySelectorAll(".flow-node").forEach((el) => el.classList.toggle("selected", el.dataset.nodeId === nid));
        renderEdgesAndMinimap();
        renderInspector();

        const handle = card.querySelector(".node-drag-handle");
        activeDrag = {
          id: e.pointerId,
          card,
          handle,
          node,
          startX: e.clientX,
          startY: e.clientY,
          origX: node.x,
          origY: node.y,
          moved: false,
        };
        try { card.setPointerCapture(e.pointerId); } catch {}
      }
    });

    function syncPortHighlights() {
      const activeType = (dragWire?.moved ? dragWire.type : null) || armedPort?.type || null;
      const activeFrom = (dragWire?.moved ? dragWire.fromNode : null) || armedPort?.nodeId || null;
      nodesLayer.querySelectorAll(".port-pin").forEach((pin) => {
        const dir = pin.dataset.portDir;
        const nid = pin.dataset.nodeId;
        const pid = pin.dataset.portId;
        const ptype = pin.dataset.portType;
        if (dir === "out") {
          pin.classList.toggle("armed", Boolean(armedPort?.nodeId === nid && armedPort?.portId === pid));
        } else {
          const compat = Boolean(activeType && activeFrom !== nid && ptype === activeType && !hasPath(nid, activeFrom));
          pin.classList.toggle("compatible", compat);
          pin.classList.toggle("incompatible", Boolean(activeType && !compat));
        }
      });
    }

    nodesLayer.addEventListener("lostpointercapture", (e) => {
      if (activeDrag && e.pointerId === activeDrag.id) finishNodeDrag();
    });

    // 手柄聚焦时方向键微调节点位置（15px 步长）
    nodesLayer.addEventListener("keydown", (e) => {
      const handle = e.target.closest(".node-drag-handle");
      if (!handle) return;
      const delta = { ArrowLeft: [-15, 0, "向左移动"], ArrowRight: [15, 0, "向右移动"], ArrowUp: [0, -15, "向上移动"], ArrowDown: [0, 15, "向下移动"] }[e.key];
      if (!delta) return;
      e.preventDefault();
      const node = nodes.find((n) => n.id === handle.dataset.dragNode);
      if (!node) return;
      node.x += delta[0]; node.y += delta[1];
      const card = handle.closest(".flow-node");
      if (card) { card.style.left = `${node.x}px`; card.style.top = `${node.y}px`; }
      renderEdgesAndMinimap();
      announce(`${node.titleOverride || NODE_SPECS[node.type].title} ${delta[2]}`);
    });

    // 单击端口连线（无拖拽操作降级）
    nodesLayer.addEventListener("click", (e) => {
      const pin = e.target.closest(".port-pin");
      if (!pin) return;
      e.stopPropagation();
      const dir = pin.dataset.portDir;
      if (dir === "out") {
        if (armedPort?.nodeId === pin.dataset.nodeId && armedPort?.portId === pin.dataset.portId) armedPort = null;
        else armedPort = { nodeId: pin.dataset.nodeId, portId: pin.dataset.portId, type: pin.dataset.portType };
        syncPortHighlights();
      } else if (dir === "in" && armedPort) {
        connectPorts(armedPort.nodeId, armedPort.portId, pin.dataset.nodeId, pin.dataset.portId);
      }
    });

    // 点击 SVG 连线选中
    edgesSvg.addEventListener("click", (e) => {
      const hit = e.target.closest("[data-edge-id]");
      if (!hit) return;
      e.stopPropagation();
      selectedEdgeId = hit.dataset.edgeId;
      selectedNodeId = null;
      renderGraph();
      renderInspector();
      toast("已选中连线（按 Delete / Backspace 可断开）");
    });

    // 空白画布拖拽平移 & 拖拽连线释放
    let panSession = null;
    viewportEl.addEventListener("pointerdown", (e) => {
      contextMenuEl.hidden = true;
      if (e.button !== 0 && e.button !== 1) return;
      if (e.target.closest(".flow-node, .flow-hud-bar, .flow-minimap, .flow-context-menu")) return;
      if (armedPort) { armedPort = null; syncPortHighlights(); }
      selectedEdgeId = null;
      panSession = { id: e.pointerId, sx: e.clientX, sy: e.clientY, px: panX, py: panY };
      viewportEl.classList.add("panning");
      viewportEl.setPointerCapture(e.pointerId);
    });

    window.addEventListener("pointermove", (e) => {
      if (activeDrag && e.pointerId === activeDrag.id) {
        if (!activeDrag.moved && Math.hypot(e.clientX - activeDrag.startX, e.clientY - activeDrag.startY) < 3) return;
        activeDrag.moved = true;
        activeDrag.card.classList.add("dragging");
        activeDrag.handle?.classList.add("dragging");
        const dx = (e.clientX - activeDrag.startX) / zoom;
        const dy = (e.clientY - activeDrag.startY) / zoom;
        const rawX = activeDrag.origX + dx;
        const rawY = activeDrag.origY + dy;
        activeDrag.node.x = e.shiftKey ? Math.round(rawX / 16) * 16 : Math.round(rawX);
        activeDrag.node.y = e.shiftKey ? Math.round(rawY / 16) * 16 : Math.round(rawY);
        activeDrag.card.style.left = `${activeDrag.node.x}px`;
        activeDrag.card.style.top = `${activeDrag.node.y}px`;
        renderEdgesAndMinimap();
        return;
      }
      if (panSession && e.pointerId === panSession.id) {
        panX = panSession.px + (e.clientX - panSession.sx);
        panY = panSession.py + (e.clientY - panSession.sy);
        applyTransform();
        renderEdgesAndMinimap();
      }
      if (dragWire && e.pointerId === dragWire.pointerId) {
        if (!dragWire.moved && Math.hypot(e.clientX - dragWire.startX, e.clientY - dragWire.startY) > 5) {
          dragWire.moved = true;
          viewportEl.classList.add("wiring");
          syncPortHighlights();
        }
        if (dragWire.moved) {
          const vr = viewportEl.getBoundingClientRect();
          dragWire.x = (e.clientX - vr.left - panX) / zoom;
          dragWire.y = (e.clientY - vr.top - panY) / zoom;
          renderEdgesAndMinimap();
        }
      }
    });

    window.addEventListener("pointerup", (e) => {
      if (activeDrag && e.pointerId === activeDrag.id) {
        finishNodeDrag();
      }
      if (panSession && e.pointerId === panSession.id) {
        panSession = null;
        viewportEl.classList.remove("panning");
      }
      if (dragWire && e.pointerId === dragWire.pointerId) {
        const w = dragWire;
        dragWire = null;
        viewportEl.classList.remove("wiring");
        if (w.moved) {
          const targetEl = document.elementFromPoint(e.clientX, e.clientY)?.closest(".port-pin[data-port-dir='in']");
          if (targetEl) {
            connectPorts(w.fromNode, w.fromPort, targetEl.dataset.nodeId, targetEl.dataset.portId);
          } else {
            syncPortHighlights();
            renderEdgesAndMinimap();
          }
        }
      }
    });

    window.addEventListener("pointercancel", (e) => {
      if (activeDrag && e.pointerId === activeDrag.id) finishNodeDrag();
      if (panSession && e.pointerId === panSession.id) {
        panSession = null;
        viewportEl.classList.remove("panning");
      }
    });

    // 右侧节点属性面板交互（修改参数自动将本节点及下游已产出节点标为待重跑）
    inspectorEl.addEventListener("input", (e) => {
      const n = nodes.find((x) => x.id === selectedNodeId);
      if (!n) return;
      const el = e.target;
      if (el.hasAttribute("data-node-title")) {
        n.titleOverride = el.value;
        const tEl = nodesLayer.querySelector(`.flow-node[data-node-id="${n.id}"] .flow-node-title`);
        if (tEl) tEl.textContent = el.value || NODE_SPECS[n.type].title;
        return;
      }
      if (el.dataset.cfg) {
        n.config[el.dataset.cfg] = el.value;
        if (markDownstreamStale(n.id, n.type !== "ref_png") > 0) { renderGraph(); renderHudStats(); }
      }
      if (el.dataset.cfgNum) {
        n.config[el.dataset.cfgNum] = Number(el.value);
        if (n.type === "live_webgl" && n.output) {
          mountMiniWebglNodes();
          const previewImg = inspectorEl.querySelector(".mini-drop-thumb img");
          if (previewImg && n.output.thumb) previewImg.src = n.output.thumb;
          if (markDownstreamStale(n.id, false) > 0) { renderGraph(); renderHudStats(); }
        } else if (markDownstreamStale(n.id, true) > 0) {
          renderGraph();
          renderHudStats();
        }
      }
    });

    inspectorEl.addEventListener("change", (e) => {
      const n = nodes.find((x) => x.id === selectedNodeId);
      if (!n) return;
      const el = e.target;
      if (el.id === "fn-asset") {
        n.config.asset = el.value;
        delete n.config.customDataUrl;
        n.output = makeNodeOutput("ref_png", n.config);
        markDownstreamStale(n.id, false);
        renderGraph(); renderInspector(); renderHudStats();
        toast("已切换参考图像源，下游节点已标为待重跑");
        return;
      }
      if (el.id === "fn-upload-png" && el.files?.[0]) {
        const reader = new FileReader();
        reader.onload = () => {
          n.config.customDataUrl = reader.result;
          n.output = { summary: `本地上传 · ${el.files[0].name}`, thumb: reader.result, tokens: 0, calls: 0 };
          markDownstreamStale(n.id, false);
          renderGraph(); renderInspector(); renderHudStats();
          toast("已更新参考图像节点源，下游节点已标为待重跑");
        };
        reader.readAsDataURL(el.files[0]);
        return;
      }
      if (el.dataset.cfg) {
        n.config[el.dataset.cfg] = el.value;
        markDownstreamStale(n.id, true);
        renderGraph(); renderInspector(); renderHudStats();
      }
      if (el.dataset.cfgBool) {
        n.config[el.dataset.cfgBool] = el.checked;
        markDownstreamStale(n.id, true);
        renderGraph(); renderInspector(); renderHudStats();
      }
    });

    inspectorEl.addEventListener("click", (e) => {
      const btn = e.target.closest("button");
      if (!btn || btn.disabled) return;
      const d = btn.dataset;
      if (d.execSingle) {
        const needed = unreadyAncestors(d.execSingle);
        if (needed.size > 1) toast(`检测到前置依赖未就绪，已自动按拓扑补跑共 ${needed.size} 个节点`);
        void executeNodes(topoOrder(needed));
        return;
      }
      if (d.execDownstream) {
        const sub = downstreamSubgraph(d.execDownstream);
        for (const anc of unreadyAncestors(d.execDownstream)) sub.add(anc);
        void executeNodes(topoOrder(sub));
        return;
      }
      if (d.delNode) { selectedNodeId = d.delNode; deleteSelected(); return; }
      if (d.sendNodeLab) {
        const n = nodes.find((x) => x.id === d.sendNodeLab);
        if (n?.output?.glsl) {
          window.SDLAB.openWithShader({
            title: `自由画布 · ${n.titleOverride || NODE_SPECS[n.type].title}`,
            code: n.output.glsl,
            width: 505,
            height: 527,
            refRunId: "run-nfpsol7c",
          });
        }
        return;
      }
      if (d.openNodeJson) {
        const n = nodes.find((x) => x.id === d.openNodeJson);
        if (n?.output?.data) openArtifactModal(`${n.titleOverride || NODE_SPECS[n.type].title} · 产物`, "JSON", `canvas/${n.id}.json`, n.output.data);
        return;
      }
      if (d.saveNodeStudio) {
        const n = nodes.find((x) => x.id === d.saveNodeStudio);
        if (!n?.output) return;
        const runId = `run-flow-${String(++state.serial).padStart(3, "0")}`;
        const title = `画布导出 · ${n.titleOverride || NODE_SPECS[n.type].title}`;
        const refNode = nodes.find((x) => x.type === "ref_png");
        const refThumb = refNode?.output?.thumb || archive.documents.reference.body;
        const hasGlsl = Boolean(n.output.glsl);
        const hasThumb = Boolean(n.output.thumb);
        const targetRole = n.type === "agent_observe" ? "analysis"
          : n.type === "agent_plan" ? "planning"
          : n.type === "agent_review" ? "review"
          : "generation";

        const docs = {
          reference: { title: "画布参考图", kind: "PNG", path: `${runId}/reference.png`, body: refThumb },
        };
        const stageOutputs = [];
        const eventRow = { time: new Date().toISOString(), event: "state", phase: "completed", round: 1, revision: 1, label: "自由画布拓扑导出" };
        const cands = {};

        if (hasGlsl || hasThumb || n.type === "agent_review" || n.type === "agent_diagnosis") {
          eventRow.candidate = "flow-c1";
          cands["flow-c1"] = {
            prefix: "flow-",
            round: 1,
            native: "FLOW",
            major: n.output.verdict === "warn" ? 3 : 0,
            minor: n.output.verdict === "warn" ? 4 : 0,
            regressions: 0,
            verdict: n.output.verdict === "warn" ? "needs_revision" : "no_major_issue_observed",
          };
          if (hasGlsl) {
            docs["flow-code"] = { title: "画布节点 GLSL", kind: "GLSL", path: `${runId}/shader.glsl`, body: n.output.glsl };
            stageOutputs.push("code");
          }
          if (hasThumb) {
            docs["flow-preview"] = { title: "画布节点渲染图", kind: "PNG", path: `${runId}/preview.png`, body: n.output.thumb };
            stageOutputs.push("preview");
          }
          if (n.type === "agent_review" && n.output.data) {
            eventRow.review = `${runId}/review.json`;
            docs["flow-review"] = { title: "独立评审报告", kind: "JSON", path: `${runId}/review.json`, body: n.output.data };
            stageOutputs.push("review");
          }
          if (n.type === "agent_diagnosis" && n.output.data) {
            eventRow.diagnosis = `${runId}/diagnosis.json`;
            docs["flow-diagnosis"] = { title: "诊断归因报告", kind: "JSON", path: `${runId}/diagnosis.json`, body: n.output.data };
            stageOutputs.push("diagnosis");
          }
        }
        if (n.type === "agent_observe") {
          eventRow.observation = `${runId}/observations`;
          docs.elements = archive.documents.elements;
          docs.features = archive.documents.features;
          docs.relations = archive.documents.relations;
          stageOutputs.push("elements", "features", "relations");
        }
        if (n.type === "agent_plan") {
          eventRow.planning = `${runId}/planning`;
          docs.mechanisms = archive.documents.mechanisms;
          docs.sketches = archive.documents.sketches;
          stageOutputs.push("mechanisms", "sketches");
        }

        records.set(runId, {
          run: runId,
          title,
          kind: "draft",
          target: targetRole,
          outcome: "已完成",
          phase: "completed",
          width: 505,
          height: 527,
          frame: Number(n.config?.time) || 0,
          defaultAt: 0,
          events: [eventRow],
          stages: [{ index: 0, title: "自由画布导出产物", status: "已完成", tone: "done", blurb: n.output.summary, inputs: ["reference"], outputs: stageOutputs }],
          documents: docs,
          candidates: cands,
        });
        selectRun(runId, true);
        toast(`已将画布节点纯净产物导出至工作台：${title}`);
      }
    });
  }

  function onShow() {
    setTimeout(() => fitView(), 20);
  }

  return { init, onShow, deleteSelected };
})();
