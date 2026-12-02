"use strict";

// 自由画布编辑可执行的节点图. 运行状态和产物由后台返回.
window.SDCANVAS = (function () {
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
  const toast = (message) => window.SDLive.toast(message);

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
      defaultConfig: () => ({}),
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
      defaultConfig: () => ({ left: 0, top: 0, right: 1, bottom: 1 }),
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
      defaultConfig: () => ({ prompt: "观察整张图的元素 E、特征 F、关系 R 与关键色彩锚点。", maxCalls: 8 }),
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
      defaultConfig: () => ({ prompt: "按单 Pass GLSL 约束组织整图方案 S、局部备选与高风险点。", maxCalls: 8 }),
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
      defaultConfig: () => ({ protocol: "visual_review_v2", focus: "核对轮廓、主渐变、高光与阴影衔接" }),
    },
    agent_diagnosis: {
      group: "认知层 · 5 大专精 Agent",
      title: "⑤ 诊断归因",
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
      defaultConfig: () => ({}),
    },
    uniform_opt: {
      group: "确定性底座与高级组合",
      title: "受控数值优化器",
      badge: "OPTIMIZER",
      icon: "∂",
      accent: "#f5be75",
      desc: "按参考图像素误差寻优",
      inputs: [
        { id: "ref", label: "参考 PNG", type: "png" },
        { id: "glsl", label: "参数版 GLSL", type: "glsl" },
      ],
      outputs: [
        { id: "glsl", label: "寻优 GLSL", type: "glsl" },
        { id: "preview", label: "寻优 PNG", type: "png" },
      ],
      defaultConfig: () => ({ whitelist: "", maxEvaluations: 15 }),
    },
    scene_compose: {
      group: "确定性底座与高级组合",
      title: "两元素整图组合",
      badge: "COMPOSER",
      icon: "⊕",
      accent: "#b9a5ff",
      desc: "两路 GLSL 与参考图生成整图",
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
    glsl_source: {
      group: "输入与图像底座", title: "GLSL 源码", badge: "GLSL", icon: "ƒ",
      accent: "#f5be75", desc: "编辑单 Pass GLSL 与渲染尺寸",
      inputs: [], outputs: [{ id: "glsl", label: "GLSL", type: "glsl" }],
      defaultConfig: () => ({ code: "void mainImage(out vec4 color, in vec2 pixel) {\n    vec2 uv = pixel / iResolution.xy;\n    color = vec4(uv, 0.5, 1.0);\n}", width: 256, height: 256 }),
    },
    live_webgl: {
      group: "确定性底座与高级组合",
      title: "WebGL2 实时预览",
      badge: "WEBGL2",
      icon: "◈",
      accent: "#7de2b8",
      desc: "在指定时刻编译并渲染 PNG",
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
  let inspectorCollapsed = window.innerWidth <= 680;
  let activeTemplate = "crop";
  let lastMinimapBounds = { minX: 0, minY: 0, vw: 400, vh: 260 };

  let nodes = [];
  let edges = [];
  let selectedNodeId = null;
  let selectedEdgeId = null;
  let armedPort = null; // { nodeId, portId, dir: "out", type }
  let dragWire = null;  // { fromNode, fromPort, type, x, y }
  let runningGraph = false;
  let activeRunId = "";
  let pendingRequest = null;
  let runStatus = "";
  let runError = "";
  let loading = true;
  let syncing = false;
  let stopping = false;
  let pollTimer;
  let lastSnapshot = "";
  let historySnapshot = null;
  let lastViewport = "";
  const historyLabels = { running: "运行中", completed: "已完成", failed: "失败", cancelled: "已停止", interrupted: "已中断" };
  const nodeLabels = { idle: "待运行", queued: "排队中", running: "运行中", done: "已完成", failed: "失败", cancelled: "已停止", skipped: "已跳过", stale: "待重跑" };
  let idSeq = 100;

  function announce(msg) {
    if (!liveRegionEl) return;
    liveRegionEl.textContent = msg;
    setTimeout(() => { if (liveRegionEl && liveRegionEl.textContent === msg) liveRegionEl.textContent = ""; }, 1200);
  }

  function loadTemplate(key) {
    const mk = (id, type, x, y, config = {}, titleOverride = "") => ({
      id, type, x, y, titleOverride, status: "idle", output: null,
      config: { ...NODE_SPECS[type].defaultConfig(), ...config },
    });
    const ref = () => mk("ref", "ref_png", 40, 140);
    const observe = () => mk("observe", "agent_observe", 325, 80);
    const plan = () => mk("plan", "agent_plan", 610, 80);
    const planning = ["ref.image observe.ref", "ref.image plan.ref", "observe.obs plan.obs"];
    let wires;
    if (key === "crop") {
      nodes = [ref(), mk("crop", "crop_probe", 335, 140)];
      wires = ["ref.image crop.image"];
    } else if (key === "preview") {
      nodes = [mk("source", "glsl_source", 40, 140), mk("render", "live_webgl", 335, 140)];
      wires = ["source.glsl render.glsl"];
    } else if (key === "parallel") {
      nodes = [ref(), observe(), plan(),
        mk("default", "agent_generate", 910, 30, {}, "生成 · 默认路线"),
        mk("alt", "agent_generate", 910, 270, { variant: "alt" }, "生成 · 备选路线"),
        mk("reviewA", "agent_review", 1210, 30), mk("reviewB", "agent_review", 1210, 270)];
      nodes.find((node) => node.id === "plan").config.prompt =
        "围绕同一参考图建立 S1 整图方案，并给出至少一项可实际生成和盲评的局部备选；记录两条路线的主要区别。";
      wires = [...planning, "ref.image default.ref", "ref.image alt.ref", "plan.plan default.plan",
        "plan.plan alt.plan", "ref.image reviewA.ref", "default.preview reviewA.cand",
        "ref.image reviewB.ref", "alt.preview reviewB.cand"];
    } else if (key === "compose") {
      nodes = [ref(), mk("cropA", "crop_probe", 330, 45, {}, "裁剪 · 元素 A"),
        mk("cropB", "crop_probe", 330, 280, {}, "裁剪 · 元素 B"),
        mk("genA", "agent_generate", 625, 40), mk("genB", "agent_generate", 625, 280),
        mk("scene", "scene_compose", 920, 150), mk("preview", "live_webgl", 1220, 150)];
      wires = ["ref.image cropA.image", "ref.image cropB.image", "cropA.crop genA.ref",
        "cropB.crop genB.ref", "ref.image scene.ref", "genA.glsl scene.elemA", "genB.glsl scene.elemB",
        "scene.glsl preview.glsl"];
    } else {
      nodes = [ref(), observe(), plan(), mk("gen", "agent_generate", 635, 285),
        mk("opt", "uniform_opt", 925, 275), mk("review", "agent_review", 1210, 70),
        mk("diagnose", "agent_diagnosis", 1520, 220)];
      nodes.find((node) => node.id === "gen").config.prompt =
        "按规划生成单 Pass GLSL，将至少一个影响画面的数值公开为 uniform，并提交对应的参数合同、默认值、上下界，供后续数值寻优。";
      wires = [...planning, "ref.image gen.ref", "plan.plan gen.plan", "ref.image opt.ref", "gen.glsl opt.glsl",
        "ref.image review.ref", "opt.preview review.cand", "review.report diagnose.report",
        "opt.glsl diagnose.glsl", "observe.obs diagnose.obs"];
    }
    edges = wires.map((wire, i) => {
      const [[from, fromPort], [to, toPort]] = wire.split(" ").map((v) => v.split("."));
      const source = nodes.find((node) => node.id === from);
      return { id: "e" + i, from, fromPort, to, toPort, type: NODE_SPECS[source.type].outputs.find((p) => p.id === fromPort).type };
    });
    activeTemplate = key;
    selectedNodeId = nodes[0].id;
    selectedEdgeId = null;
    armedPort = null;
    activeRunId = "";
    pendingRequest = null;
    runStatus = "";
    runError = "";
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
    if (runningGraph || loading) return false;
    if (fromNodeId === toNodeId) { toast("不能连接同一节点的输入输出"); return false; }
    const fromN = nodes.find((n) => n.id === fromNodeId);
    const toN = nodes.find((n) => n.id === toNodeId);
    if (!fromN || !toN) return false;
    const outSpec = NODE_SPECS[fromN.type].outputs.find((p) => p.id === fromPortId);
    const inSpec = NODE_SPECS[toN.type].inputs.find((p) => p.id === toPortId);
    if (!outSpec || !inSpec) return false;
    if (toN.type === "agent_diagnosis" && toPortId === "report" && fromN.type !== "agent_review") {
      toast("诊断节点需要连接独立评审的报告");
      return false;
    }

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
    persistDraft();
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

  function withAncestors(ids) {
    const result = new Set(ids);
    const pending = [...result];
    while (pending.length) {
      const id = pending.pop();
      for (const edge of edges) {
        if (edge.to === id && !result.has(edge.from)) {
          result.add(edge.from);
          pending.push(edge.from);
        }
      }
    }
    return result;
  }

  function markDownstreamStale(sourceId, includeSelf = false) {
    const sub = downstreamSubgraph(sourceId);
    let count = 0;
    for (const id of sub) {
      if (!includeSelf && id === sourceId) continue;
      const node = nodes.find((n) => n.id === id);
      if (node && node.status !== "idle" && node.status !== "stale") {
        node.status = "stale";
        count++;
      }
    }
    return count;
  }

  // PNG 可大于 localStorage 配额. IndexedDB 的一次事务同时保存输入、布局和运行标识.
  let dbReady;
  let saveWarning = false;
  function database() {
    if (!dbReady) dbReady = new Promise((resolve, reject) => {
      const request = indexedDB.open("shader-deep-canvas-v1", 1);
      request.onupgradeneeded = () => request.result.createObjectStore("draft");
      request.onerror = () => reject(request.error);
      request.onsuccess = () => resolve(request.result);
    });
    return dbReady;
  }

  function readValue(request) {
    return new Promise((resolve, reject) => {
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
  }

  function storeNode(store, node, sourceKeys) {
    if (!node.config.image) return node;
    // 输入图按内容版本单独保存, 避免每次拖动或键入都重新写入数 MB 的 PNG.
    node.sourceKey ||= "png:" + crypto.randomUUID();
    const key = node.sourceKey, image = node.config.image;
    sourceKeys.add(key);
    const lookup = store.getKey(key);
    lookup.onsuccess = () => { if (lookup.result === undefined) store.put(image, key); };
    const config = { ...node.config };
    delete config.image;
    return { ...node, config };
  }

  async function persistDraft() {
    if (loading) return;
    try {
      const db = await database();
      const tx = db.transaction("draft", "readwrite");
      const store = tx.objectStore("draft");
      const sourceKeys = new Set();
      const savedNodes = nodes.map((node) => storeNode(store, node, sourceKeys));
      const keys = store.getAllKeys();
      keys.onsuccess = () => {
        for (const key of keys.result) if (String(key).startsWith("png:") && !sourceKeys.has(key)) store.delete(key);
      };
      store.put({ nodes: savedNodes, edges, selectedNodeId, activeTemplate, idSeq, activeRunId, pendingRequest, runStatus, runError }, "current");
      await new Promise((resolve, reject) => {
        tx.oncomplete = resolve;
        tx.onabort = () => reject(tx.error);
        tx.onerror = () => reject(tx.error);
      });
    } catch {
      if (!saveWarning) toast("本机浏览器未能保存画布草稿，请在关闭页面前完成或下载所需产物。");
      saveWarning = true;
    }
  }

  async function restoreDraft() {
    try {
      const db = await database();
      const store = db.transaction("draft").objectStore("draft");
      const draft = await readValue(store.get("current"));
      if (draft && Array.isArray(draft.nodes) && Array.isArray(draft.edges)) {
        const validId = (id) => typeof id === "string" && /^[\w-]{1,72}$/.test(id);
        if (!draft.nodes.every((n) => validId(n.id) && Object.hasOwn(NODE_SPECS, n.type) && Number.isFinite(n.x) && Number.isFinite(n.y))) {
          throw new Error("画布草稿格式错误");
        }
        const nodeIds = new Set(draft.nodes.map((n) => n.id));
        for (const edge of draft.edges) {
          if (!validId(edge.id) || !nodeIds.has(edge.from) || !nodeIds.has(edge.to) || !Object.hasOwn(PORT_TYPES, edge.type)) {
            throw new Error("画布连线无效");
          }
        }
        await Promise.all(draft.nodes.filter((node) => node.type === "ref_png" && node.sourceKey).map(async (node) => {
          const image = await readValue(store.get(node.sourceKey));
          if (typeof image !== "string" || !image.startsWith("data:image/png;base64,")) throw new Error("草稿 PNG 不完整");
          node.config.image = image;
        }));
        nodes = draft.nodes;
        edges = draft.edges;
        idSeq = Number.isSafeInteger(draft.idSeq) ? draft.idSeq : 100;
        selectedNodeId = nodeIds.has(draft.selectedNodeId) ? draft.selectedNodeId : nodes[0]?.id;
        activeTemplate = draft.activeTemplate;
        activeRunId = draft.activeRunId || "";
        pendingRequest = draft.pendingRequest || null;
        runStatus = draft.runStatus || "";
        runError = draft.runError || "";
        runningGraph = Boolean(activeRunId) && ["queued", "running"].includes(runStatus);
        container.querySelector("#flow-template-select").value = activeTemplate;
      }
    } catch { toast("画布草稿未能读取，已打开 PNG 裁剪模板。"); }
    loading = false;
    redraw();
    requestAnimationFrame(fitView);
    if (runningGraph) void pollRun();
  }

  function artifactUrl(value) {
    if (typeof value !== "string") return "";
    try {
      const url = new URL(value, location.origin);
      return url.origin === location.origin && url.pathname.startsWith("/canvas-files/") ? url.href : "";
    } catch { return ""; }
  }

  function nodeOutput(record) {
    const files = Object.entries(record.outputs || {}).map(([port, file]) => ({
      port, type: file.type, url: artifactUrl(file.url), renderSize: file.render_size, renderTime: file.render_time,
    })).filter((file) => file.url);
    if (!files.length) return null;
    return {
      files,
      thumb: files.find((file) => file.type === "png")?.url || "",
      glsl: files.find((file) => file.type === "glsl")?.url || "",
    };
  }

  function redraw() {
    renderGraph();
    renderHudStats();
    renderInspector();
  }

  function applySnapshot(snapshot) {
    const identity = JSON.stringify(snapshot);
    if (identity === lastSnapshot && !runError) return;
    lastSnapshot = identity;
    for (const node of nodes) {
      const result = snapshot.nodes?.[node.id];
      if (!result) continue;
      node.status = result.status === "completed" ? "done" : result.status;
      node.output = nodeOutput(result);
      if (node.output) {
        node.output.runId = snapshot.id;
        const edge = edges.find((wire) => wire.to === node.id && wire.toPort === "ref");
        node.output.referenceUrl = edge ? artifactUrl(snapshot.nodes[edge.from]?.outputs?.[edge.fromPort]?.url) : "";
      }
      node.error = result.error || "";
    }
    runStatus = snapshot.status;
    runError = snapshot.error || "";
    runningGraph = ["queued", "running"].includes(runStatus);
    redraw();
    if (container.querySelector("#flow-history").value === snapshot.id) void showHistory(snapshot);
    void persistDraft();
  }

  async function pollRun() {
    if (syncing || !runningGraph || !activeRunId) return;
    syncing = true;
    const id = activeRunId;
    try {
      const snapshot = await window.SDLive.get("/api/canvas/runs/" + encodeURIComponent(id));
      if (id !== activeRunId) return;
      applySnapshot(snapshot);
      if (!runningGraph) void refreshHistory();
    } catch (err) {
      runError = "读取运行进度失败 · " + err.message;
      if (err.status === 404) {
        for (const node of nodes) {
          if (["queued", "running"].includes(node.status)) node.status = "stale";
        }
        activeRunId = "";
        runStatus = "";
        runningGraph = false;
        redraw();
        void persistDraft();
      } else { renderHudStats(); }
    } finally {
      syncing = false;
      clearTimeout(pollTimer);
      if (runningGraph && id === activeRunId) pollTimer = setTimeout(pollRun, 1500);
    }
  }

  async function executeNodes(ids) {
    if (runningGraph || loading) return;
    const subset = withAncestors(ids);
    const selected = nodes.filter((node) => subset.has(node.id));
    const invalid = selected.find((node) => Object.keys(node.invalidFields || {}).length);
    if (invalid) {
      selectedNodeId = invalid.id;
      redraw();
      toast("请检查节点配置中的 JSON 或数字");
      return;
    }
    const missing = selected.find((node) => node.type === "ref_png" && !node.config.image);
    if (missing) {
      selectedNodeId = missing.id;
      redraw();
      toast("先给参考图节点选择 PNG。");
      inspectorEl.querySelector("#fn-upload-png")?.focus();
      return;
    }
    const graph = {
      nodes: selected.map(({ id, type, config }) => ({ id, type, config })),
      edges: edges.filter((e) => subset.has(e.from) && subset.has(e.to)).map(({ from, fromPort, to, toPort }) => ({ from, fromPort, to, toPort })),
    };
    runningGraph = true;
    stopping = false;
    activeRunId = "";
    runError = "";
    redraw();
    try {
      const bytes = new TextEncoder().encode(JSON.stringify(graph));
      const digest = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)), (b) => b.toString(16).padStart(2, "0")).join("");
      if (pendingRequest?.digest !== digest) pendingRequest = { digest, key: crypto.randomUUID() };
      graph.client_request_id = pendingRequest.key;
      await persistDraft();
      const snapshot = await window.SDLive.post("/api/canvas/runs", graph);
      pendingRequest = null;
      activeRunId = snapshot.id;
      // 本次执行的祖先也重新计算, 未执行的后继不再对应最新上游.
      for (const id of subset) markDownstreamStale(id, false);
      applySnapshot(snapshot);
      void refreshHistory();
      if (runningGraph) void pollRun();
    } catch (err) {
      runningGraph = false;
      runStatus = "";
      runError = err.message;
      redraw();
      toast("无法提交画布 · " + err.message);
    }
  }

  async function stopRun() {
    if (!activeRunId || stopping) return;
    stopping = true;
    renderHudStats();
    try {
      await window.SDLive.post("/api/canvas/runs/" + encodeURIComponent(activeRunId) + "/stop", {});
      await pollRun();
    } catch (err) { toast("停止请求失败 · " + err.message); }
    finally { stopping = false; renderHudStats(); }
  }

  async function refreshHistory() {
    const select = container?.querySelector("#flow-history");
    if (!select) return;
    try {
      const runs = await window.SDLive.get("/api/canvas/runs");
      const selected = select.value;
      select.replaceChildren(new Option("选择一次运行", ""));
      for (const run of runs) select.add(new Option(run.id + " · " + (historyLabels[run.status] || run.status), run.id));
      select.value = selected;
      if (selected && !select.value) void showHistory();
    } catch (err) {
      container.querySelector("#flow-history-result").textContent = "运行历史暂不可用 · " + err.message;
    }
  }

  async function showHistory(latest) {
    const select = container.querySelector("#flow-history");
    const panel = container.querySelector("#flow-history-result");
    const id = select.value;
    historySnapshot = null;
    panel.replaceChildren();
    if (!id) return;
    try {
      const snapshot = latest?.id === id ? latest : await window.SDLive.get("/api/canvas/runs/" + encodeURIComponent(id));
      if (select.value !== id) return;
      historySnapshot = snapshot;
      panel.innerHTML = Object.entries(snapshot.nodes || {}).map(([nodeId, record]) => {
        const outcome = record.status === "completed" ? "done" : record.status;
        const output = nodeOutput(record);
        return `<div class="field"><strong>${esc(nodeId)} · ${esc(nodeLabels[outcome] || outcome)}</strong>
          ${esc(record.error || "")} ${artifactLinks(output)} ${artifactActions(nodeId, output)}</div>`;
      }).join("");
      if (snapshot.error) panel.append(document.createTextNode(snapshot.error));
    } catch (err) { if (select.value === id) panel.textContent = err.message; }
  }

  function artifactLinks(output) {
    return (output?.files || []).map((file) => `<a class="btn xs secondary" data-artifact="${esc(file.port)}"
      href="${esc(file.url)}" target="_blank" rel="noopener">${esc(file.port)} · ${esc(file.type)}</a>`).join(" ");
  }

  function artifactActions(nodeId, output) {
    const id = esc(nodeId);
    return [
      output?.glsl ? `<button class="btn xs secondary" type="button" data-send-node-lab="${id}">打开 GLSL 沙盒</button>` : "",
      output?.thumb ? `<button class="btn xs secondary" type="button" data-review-node="${id}">以此图新建评审</button>` : "",
      output?.files.some((file) => ["obs", "plan"].includes(file.type))
        ? `<button class="btn xs secondary" type="button" data-import-node="${id}">将报告包导入工作台</button>` : "",
    ].join(" ");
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
    persistDraft();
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
    if (!Object.hasOwn(NODE_SPECS, type) || runningGraph || loading) return;
    if (nodes.length >= 64) { toast("单张画布最多添加 64 个节点"); return; }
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
      status: "idle",
      config: cfg,
      output: null,
    };
    nodes.push(node);
    selectedNodeId = id;
    selectedEdgeId = null;
    renderGraph();
    renderInspector();
    renderHudStats();
    persistDraft();
    toast(`已添加节点：${spec.title}`);
  }

  function deleteSelected() {
    if (loading) return;
    if (runningGraph) { toast("拓扑运行期间请先停止执行再删除节点或连线"); return; }
    if (selectedEdgeId) {
      const removed = edges.find((e) => e.id === selectedEdgeId);
      edges = edges.filter((e) => e.id !== selectedEdgeId);
      if (removed) markDownstreamStale(removed.to, true);
      selectedEdgeId = null;
      renderGraph();
      renderInspector();
      renderHudStats();
      persistDraft();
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
      persistDraft();
      if (target) toast(`已删除节点：${target.titleOverride || NODE_SPECS[target.type].title}`);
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
    if (minimapSvg && !nodes.length) minimapSvg.replaceChildren();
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
      const tone = n.status === "done" ? "done" : ["queued", "running", "stale"].includes(n.status) ? "wait" : "plain";
      const stPill = `<span class="pill tone-${tone}">${esc(nodeLabels[n.status] || n.status)}</span>`;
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
      const thumb = n.type === "ref_png" ? n.config.image : n.output?.thumb;
      if (thumb) bodyHtml = `<div class="flow-node-thumb"><img src="${esc(thumb)}" alt="${esc(title)}" draggable="false"></div>`;
      if (n.error) bodyHtml += `<div class="field-error" role="status">${esc(n.error)}</div>`;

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


    requestAnimationFrame(() => renderEdgesAndMinimap());
  }

  function renderHudStats() {
    const statEl = container?.querySelector("#flow-stats-text");
    if (!statEl) return;
    const summary = [`${nodes.length} 节点`, `${edges.length} 连线`];
    if (runStatus) summary.push(historyLabels[runStatus] || runStatus);
    if (runError) summary.push(runError);
    statEl.textContent = summary.join(" · ");
    const runBtn = container?.querySelector("#flow-run-all");
    if (runBtn) {
      runBtn.disabled = loading || !nodes.length || (runningGraph && (!activeRunId || stopping));
      runBtn.className = runningGraph ? "btn xs danger" : "btn xs primary";
      runBtn.textContent = runningGraph ? "■ 停止执行" : "▶ 运行整图拓扑";
    }
    const tplSel = container?.querySelector("#flow-template-select");
    if (tplSel) tplSel.disabled = runningGraph || loading;
    const rstBtn = container?.querySelector("#flow-reset-status");
    if (rstBtn) rstBtn.disabled = runningGraph || loading;
    container.querySelectorAll("[data-add-node]").forEach((button) => { button.disabled = runningGraph || loading; });
  }

  function renderInspector() {
    if (!inspectorEl) return;
    if (loading) { inspectorEl.textContent = "正在读取画布草稿…"; return; }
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
    const textField = (key, label) => `<label class="field">${esc(label)}
      <textarea rows="${key === "code" ? 9 : 2}" data-cfg="${key}" spellcheck="false">${esc(n.config[key] || "")}</textarea></label>`;
    const numberField = (key, label, min, max, step = 1) => `<label class="field">${esc(label)}
      <input type="number" data-cfg-num="${key}" min="${min}" max="${max}" step="${step}" value="${esc(n.invalidFields?.[key] ?? n.config[key] ?? "")}"></label>`;
    const checkbox = (key, label) => `<label><input type="checkbox" data-cfg-bool="${key}" ${n.config[key] ? "checked" : ""}> ${esc(label)}</label>`;
    const jsonField = (key, label, example) => `<details class="accordion"${n.invalidFields?.[key] !== undefined ? " open" : ""}>
      <summary>${esc(label)}</summary><label class="field">JSON 数组
        <textarea data-json="${key}" spellcheck="false" placeholder="${esc(example)}">${esc(n.invalidFields?.[key] ?? JSON.stringify(n.config[key] || []))}</textarea>
      </label></details>`;
    let fields = "";
    if (n.type === "ref_png") {
      fields = `<label class="field" for="fn-upload-png">参考 PNG · 最大 12 MB
        <input type="file" id="fn-upload-png" accept="image/png,.png"></label>
        <span class="tiny">${esc(n.fileName || "尚未选择图片")}</span>`;
    } else if (n.type === "glsl_source") {
      fields = textField("code", "GLSL · mainImage") + numberField("width", "宽度", 1, 2048) + numberField("height", "高度", 1, 2048) +
        jsonField("specs", "可调参数合同", '[{"name":"uRadius","type":"float","min":0,"max":1,"default":0.5}]');
    } else if (n.type === "crop_probe") {
      fields = [["left", "左边界"], ["top", "上边界"], ["right", "右边界（不含）"], ["bottom", "下边界（不含）"]]
        .map(([key, label]) => numberField(key, label, key === "right" || key === "bottom" ? 1 : 0, 4096)).join("");
    } else if (n.type === "agent_generate") {
      fields = textField("prompt", "生成要求") + textField("sketch", "使用规划包中的方案 ID") +
        `<label class="field">方案路线<select data-cfg="variant"><option value="default">主方案</option>
        <option value="alt" ${n.config.variant === "alt" ? "selected" : ""}>第一项备选</option></select></label>` +
        numberField("attempts", "最大渲染次数", 1, 10) + checkbox("visualMemory", "启用按需视觉记忆");
    } else if (n.type === "agent_review") {
      fields = `<p class="tiny">独立评审只接收参考 PNG 与候选 PNG。</p>
        <label class="field">评审协议<select data-cfg="protocol"><option value="visual_review_v2">V2 逐项评审</option>
        <option value="visual_review_v1" ${n.config.protocol === "visual_review_v1" ? "selected" : ""}>V1 六维汇总</option></select></label>` +
        textField("focus", "评审关注点");
    } else if (n.type === "uniform_opt") {
      fields = textField("whitelist", "允许寻优的参数（逗号分隔，留空采用候选中的参数）") + numberField("maxEvaluations", "最多评估次数", 1, 128) +
        jsonField("protectedRegions", "保护区", '[{"region":{"left":0,"top":0,"right":10,"bottom":10},"tolerance":0.01}]');
    } else if (n.type === "scene_compose") {
      fields = textField("layout", "两元素布局要求") + textField("background", "整图背景");
    } else if (n.type === "live_webgl") {
      fields = numberField("time", "渲染时间（秒）", 0, 86400, "any");
    } else if (n.type === "agent_diagnosis") {
      fields = '<p class="tiny">请连接同一候选的 V2 评审与 GLSL。候选需来自规划生成链路。</p>';
    } else if (n.config.prompt !== undefined) {
      fields = textField("prompt", "任务要求") + numberField("maxCalls", "最多模型调用次数", 1, 40);
    }

    inspectorEl.innerHTML = `
      <div class="cockpit-head"><h2>节点配置与产物</h2><span class="pill no-dot">${esc(spec.badge)}</span></div>
      <div class="cockpit-scroll">
        <fieldset ${runningGraph || loading ? "disabled" : ""} style="display:grid;gap:10px;border:0;padding:0;margin:0">
          <label class="field">显示名称<input type="text" data-node-title maxlength="100" value="${esc(title)}"></label>
          ${fields}
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <button class="btn xs primary" type="button" data-exec-single="${n.id}">运行至此节点</button>
            <button class="btn xs secondary" type="button" data-exec-downstream="${n.id}">从此向后运行</button>
            <button class="btn xs danger" type="button" data-del-node="${n.id}">删除</button>
          </div>
        </fieldset>
        <details class="accordion" open><summary>节点产物 · ${esc(nodeLabels[n.status] || n.status)}</summary>
          <div class="accordion-body">
            ${n.error ? `<p class="field-error" role="status">${esc(n.error)}</p>` : ""}
            ${n.status === "stale" ? "<p>输入已更改，下方是上次运行的产物。</p>" : ""}
            ${n.output?.thumb ? `<div class="mini-drop-thumb"><img src="${esc(n.output.thumb)}" alt="节点产出的 PNG"></div>` : ""}
            ${artifactLinks(n.output)}
            ${artifactActions(n.id, n.output)}
            ${!n.output && !n.error ? '<span class="tiny">此节点还没有产物。</span>' : ""}
          </div>
        </details>
      </div>`;
  }

  function init(el) {
    if (container === el) return;
    container = el;
    loadTemplate("crop");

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
      <div class="flow-shell ${paletteCollapsed ? "palette-collapsed" : ""} ${inspectorCollapsed ? "inspector-collapsed" : ""}" id="flow-shell">
        <aside class="flow-palette" aria-label="Agent 与确定性节点库">
          <div class="sidebar-head">
            <div class="sidebar-title-row">
              <h2>节点组件库</h2>
              <span class="tiny">拖拽或点击</span>
            </div>
            <div class="field">
              <label class="tiny" for="flow-template-select">预置编排模板</label>
              <select id="flow-template-select">
                <option value="crop">PNG 裁剪</option>
                <option value="preview">GLSL 源码与渲染</option>
                <option value="parallel">模板 1 · 双路线并行探索与盲评</option>
                <option value="compose">模板 2 · 局部裁剪 + 两元素整图组合</option>
                <option value="closedloop">模板 3 · 寻优、盲评与诊断</option>
              </select>
            </div>
            <div class="field">
              <label for="flow-history">运行历史</label>
              <select id="flow-history"><option value="">选择一次运行</option></select>
              <div id="flow-history-result" aria-live="polite" style="max-height:32vh;overflow:auto"></div>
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
              <span class="tiny mono" id="flow-stats-text" aria-live="polite" style="padding:0 6px;overflow-wrap:anywhere"></span>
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
    void restoreDraft();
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
      if (loading || runningGraph) return;
      loadTemplate(e.target.value);
      persistDraft();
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

    container.querySelector("#flow-history").addEventListener("change", () => { void showHistory(); });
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
        void stopRun();
        return;
      }
      void executeNodes(nodes.map((n) => n.id));
    });
    container.querySelector("#flow-auto-layout").addEventListener("click", () => autoLayout());
    container.querySelector("#flow-reset-status").addEventListener("click", () => {
      if (runningGraph) return;
      activeRunId = ""; runStatus = ""; runError = "";
      nodes.forEach((n) => { n.status = "idle"; n.output = null; n.error = ""; });
      persistDraft();
      renderGraph(); renderInspector(); renderHudStats();
      toast("画布已重置，历史运行仍可查看");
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
        persistDraft();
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
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        selectedNodeId = handle.dataset.dragNode;
        selectedEdgeId = null;
        nodesLayer.querySelectorAll(".flow-node").forEach((card) => card.classList.toggle("selected", card.dataset.nodeId === selectedNodeId));
        renderInspector();
        inspectorEl.querySelector("input, textarea, select, button")?.focus();
        return;
      }
      const delta = { ArrowLeft: [-15, 0, "向左移动"], ArrowRight: [15, 0, "向右移动"], ArrowUp: [0, -15, "向上移动"], ArrowDown: [0, 15, "向下移动"] }[e.key];
      if (!delta) return;
      e.preventDefault();
      const node = nodes.find((n) => n.id === handle.dataset.dragNode);
      if (!node) return;
      node.x += delta[0]; node.y += delta[1];
      const card = handle.closest(".flow-node");
      if (card) { card.style.left = `${node.x}px`; card.style.top = `${node.y}px`; }
      renderEdgesAndMinimap();
      persistDraft();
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

    inspectorEl.addEventListener("input", (e) => {
      const node = nodes.find((n) => n.id === selectedNodeId);
      if (!node || loading || runningGraph) return;
      const field = e.target;
      if (field.hasAttribute("data-node-title")) {
        node.titleOverride = field.value;
        const title = nodesLayer.querySelector(`[data-node-id="${node.id}"] .flow-node-title`);
        if (title) title.textContent = field.value || NODE_SPECS[node.type].title;
      } else if (field.dataset.json) {
        const key = field.dataset.json;
        node.invalidFields ||= {};
        try {
          const value = JSON.parse(field.value || "[]");
          if (!Array.isArray(value)) throw new Error();
          node.config[key] = value;
          delete node.invalidFields[key];
          field.setCustomValidity("");
        } catch {
          node.invalidFields[key] = field.value;
          field.setCustomValidity("请输入有效的 JSON 数组");
        }
        markDownstreamStale(node.id, true);
        renderGraph();
      } else {
        const key = field.dataset.cfg || field.dataset.cfgNum || field.dataset.cfgBool;
        if (!key) return;
        node.invalidFields ||= {};
        if (field.dataset.cfgNum && (!Number.isFinite(field.valueAsNumber) || !field.validity.valid)) {
          node.invalidFields[key] = field.value;
          void persistDraft();
          return;
        }
        delete node.invalidFields[key];
        node.config[key] = field.dataset.cfgNum ? field.valueAsNumber : field.dataset.cfgBool ? field.checked : field.value;
        markDownstreamStale(node.id, true);
        renderGraph();
        renderHudStats();
      }
      void persistDraft();
    });

    inspectorEl.addEventListener("change", async (e) => {
      const input = e.target;
      const node = nodes.find((n) => n.id === selectedNodeId);
      if (input.id !== "fn-upload-png" || !node || runningGraph || loading) return;
      const file = input.files?.[0];
      if (!file) return;
      if (file.size > 12 * 1024 * 1024) { toast("图片超过 12 MB"); return; }
      input.disabled = true;
      try {
        const bytes = new Uint8Array(await file.slice(0, 8).arrayBuffer());
        const signature = [137, 80, 78, 71, 13, 10, 26, 10];
        if (!signature.every((byte, i) => bytes[i] === byte)) throw new Error("请选择 PNG 文件");
        const data = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve("data:image/png;base64," + String(reader.result).split(",")[1]);
          reader.onerror = () => reject(new Error("读取 PNG 失败"));
          reader.readAsDataURL(file);
        });
        const image = new Image();
        image.src = data;
        await image.decode();
        if (Math.max(image.naturalWidth, image.naturalHeight) > 4096) throw new Error("PNG 的边长须不超过 4096 像素");
        if (runningGraph || !nodes.includes(node)) return;
        node.config.image = data;
        node.sourceKey = "png:" + crypto.randomUUID();
        node.fileName = file.name + ` · ${image.naturalWidth} × ${image.naturalHeight}`;
        if (activeTemplate === "compose" && node.id === "ref") {
          const mid = Math.max(1, Math.floor(image.naturalWidth / 2));
          for (const id of ["cropA", "cropB"]) {
            const crop = nodes.find((item) => item.id === id);
            if (!crop || crop.config.right !== 1 || crop.config.bottom !== 1) continue;
            crop.config.left = id === "cropB" ? Math.min(mid, image.naturalWidth - 1) : 0;
            crop.config.right = id === "cropB" ? image.naturalWidth : mid;
            crop.config.bottom = image.naturalHeight;
          }
        }
        markDownstreamStale(node.id, true);
        await persistDraft();
        redraw();
      } catch (err) { toast(err.message); }
      finally { input.disabled = false; }
    });

    container.addEventListener("click", async (e) => {
      const button = e.target.closest("button");
      if (!button || button.disabled) return;
      const data = button.dataset;
      if (data.execSingle) { void executeNodes([data.execSingle]); return; }
      if (data.execDownstream) { void executeNodes(downstreamSubgraph(data.execDownstream)); return; }
      if (data.delNode) { selectedNodeId = data.delNode; deleteSelected(); return; }
      const id = data.reviewNode || data.importNode || data.sendNodeLab;
      if (!id) return;
      let node = nodes.find((item) => item.id === id);
      if (button.closest("#flow-history-result")) {
        const record = historySnapshot?.nodes[id];
        const output = record && nodeOutput(record);
        if (!output) return;
        output.runId = historySnapshot.id;
        node = { id, titleOverride: id, config: {}, output };
      }
      if (!node?.output) return;
      const title = node.titleOverride || NODE_SPECS[node.type].title;
      if (data.reviewNode) {
        if (node.output.thumb) {
          try {
            await window.SDNEWRUN.openReview({
              referenceUrl: node.output.referenceUrl || undefined, candidateUrl: node.output.thumb,
              title,
            });
          } catch (err) { toast(err.message); }
        }
        return;
      }
      if (data.importNode) {
        if (!node.output.runId) return;
        button.disabled = true;
        try {
          const port = node.output.files.find((file) => ["obs", "plan"].includes(file.type)).port;
          const job = await window.SDLive.post("/api/canvas/runs/" + encodeURIComponent(node.output.runId) + "/nodes/" + encodeURIComponent(node.id) + "/import", {
            port, client_request_id: ["canvas", node.output.runId, node.id, port].join("-"),
          });
          await window.SDLive.refresh();
          window.SDLive.select(job.id);
          window.SDLive.navigate("studio");
        } catch (err) { toast(err.message); }
        finally { button.disabled = false; }
        return;
      }
      if (data.sendNodeLab) {
        if (!node.output.glsl) return;
        const referenceUrl = node.output.referenceUrl;
        try {
          const source = node.output.files.find((file) => file.type === "glsl");
          let [width, height] = source?.renderSize || [node.config.width, node.config.height];
          if ((!width || !height) && node.output.thumb) {
            const preview = new Image();
            preview.src = node.output.thumb;
            await preview.decode();
            width = preview.naturalWidth;
            height = preview.naturalHeight;
          }
          await window.SDLAB.openCandidate({
            codeUrl: node.output.glsl, referenceUrl, width, height, time: source?.renderTime ?? node.config.time,
            title, fromCanvas: true,
          });
        } catch (err) { toast(err.message); }
      }
    });

  }

  function onShow() {
    if (container) {
      lastViewport = "";
      render();
      void refreshHistory();
    }
  }

  function render() {
    if (!viewportEl) return;
    const extent = viewportEl.clientWidth + "x" + viewportEl.clientHeight;
    if (extent !== lastViewport) {
      lastViewport = extent;
      requestAnimationFrame(renderEdgesAndMinimap);
    }
  }

  return { init, render, onShow, deleteSelected };
})();
