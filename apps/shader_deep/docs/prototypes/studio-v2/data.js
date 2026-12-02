"use strict";

// 统一数据层：复用 studio/snapshot.js 的真实运行与测试集样本，
// 完整承载：活态门禁 A/B、局部隔离试验串联与晋升、连败升级护栏、历史候选防误锁、沙盒双向回流与评测矩阵下钻。
window.SD = (function () {
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  const fmt = (n) => (typeof n === "number" ? n.toLocaleString("zh-CN") : String(n ?? "—"));
  const timeFmt = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  const fmtTime = (iso) => {
    try { return timeFmt.format(new Date(iso)); } catch { return "--:--:--"; }
  };

  const DIM_LABELS = {
    content: "内容 Content",
    layout: "布局 Layout",
    shape: "形状 Shape",
    color: "颜色 Color",
    surface: "材质 Surface",
    relations: "关系 Relations",
  };
  const CAT_LABELS = {
    C1: "C1 弥散色场",
    C2: "C2 轮廓与边线",
    C3: "C3 程序噪点场",
    C4: "C4 多层耦合",
    C5: "C5 伪 3D 光照",
    C6: "C6 时序动效",
    C7: "C7 契约边界",
  };
  const MODE_LABELS = { appearance: "外观复现", mechanism: "机理变参", boundary: "契约边界" };
  const VERDICT_LABELS = {
    needs_revision: "需要修订",
    no_major_issue_observed: "未见重大问题",
    inconclusive: "证据不足",
  };
  const ROUTE_SPECS = [
    { id: "code_structure", label: "修订 GLSL 结构", desc: "改写数学模型、光照层次或边界函数（推荐用于结构瓶颈）" },
    { id: "numeric_tuning", label: "定向数值调参", desc: "锁定当前基线代码，仅优化外置 uniforms 参数并受保护区约束" },
    { id: "planning_limit", label: "更换方法或方案", desc: "退回规划阶段，切换局部备选或拆分高风险局部试验" },
    { id: "observation_error", label: "复核上游观察", desc: "针对存疑的 E/F/R 条目发起定向观察复核并最小级联更新" },
    { id: "evidence_gap", label: "补充证据 / 改渲染帧", desc: "调整渲染时刻 t 或补充背景上下文后重评" },
  ];
  const TARGETS = {
    workflow: { label: "完整工作流", family: "工作流", entry: "shader-deep-workflow start", from: "参考 PNG 与整图要求", to: "双形态 GLSL、预览与验收记录" },
    analysis: { label: "观察 Agent", family: "Agent", entry: "shader-deep-analyze", from: "参考 PNG 与观察要求", to: "观察包 scene_observations_v1（E/F/R）" },
    planning: { label: "规划 Agent", family: "Agent", entry: "shader-deep-plan", from: "观察包与规划要求", to: "规划包 scene_planning_v1（M/S）" },
    generation: { label: "生成 Agent", family: "Agent", entry: "shader-deep", from: "参考 PNG 或规划包 S", to: "候选 GLSL、uniforms 与渲染 PNG" },
    review: { label: "独立评审 Agent", family: "Agent", entry: "shader-deep-review", from: "参考 PNG、渲染 PNG 与任务 JSON", to: "V1/V2 逐项视觉评审报告" },
  };

  const PARAMETERIZED_SPHERE_GLSL = `// 粉色光泽球（参数外置版 · 支持实时滑块与 const 烘焙）
uniform float uRadius;        // min=0.25 max=0.46 default=0.405
uniform float uTopDepth;      // min=0.20 max=1.40 default=0.92
uniform float uSpecPower;     // min=6.00 max=48.0 default=18.0
uniform float uRimStrength;   // min=0.00 max=1.20 default=0.68
uniform float uShadowAlpha;   // min=0.00 max=0.55 default=0.24
uniform vec3  uTopColor;      // default=0.96,0.16,0.44
uniform vec3  uBottomColor;   // default=0.99,0.78,0.88

void mainImage(out vec4 fragColor, in vec2 fragCoord) {
    vec2 res = iResolution.xy;
    float s = min(res.x, res.y);
    vec2 p = (fragCoord - vec2(res.x * 0.5, res.y * 0.535)) / s;
    float r = uRadius;

    // 近白背景
    vec3 col = vec3(0.996, 0.996, 0.996);

    // 底部柔和接触投影（随 iTime 轻微呼吸可观察动态渲染）
    vec2 sp = vec2(p.x * 0.92, (p.y + r * 0.96) * 3.1);
    float shadow = exp(-dot(sp, sp) * 7.8) * uShadowAlpha;
    col = mix(col, vec3(0.86, 0.52, 0.65), shadow);

    float d = length(p);
    float aa = 1.6 / s;
    float mask = smoothstep(r + aa, r - aa, d);

    if (mask > 0.001) {
        vec2 n2 = p / max(r, 1e-4);
        float nz = sqrt(max(0.0, 1.0 - dot(n2, n2)));
        vec3 N = normalize(vec3(n2, nz));

        // 顶部深玫瑰粉 -> 底部浅糖果粉主渐变
        float gy = clamp(0.5 + n2.y * 0.58 * uTopDepth, 0.0, 1.0);
        vec3 body = mix(uBottomColor, uTopColor, pow(gy, 1.15));

        // 边缘深红缘带与内部通透感
        float edge = smoothstep(0.68, 1.0, length(n2));
        body = mix(body, uTopColor * vec3(0.86, 0.42, 0.62), edge * 0.42);

        // 左上月牙形主高光
        vec3 L1 = normalize(vec3(-0.58, 0.66, 0.48));
        float spec1 = pow(max(dot(N, normalize(L1 + vec3(0.0, 0.0, 1.0))), 0.0), uSpecPower);
        float crescent = smoothstep(0.52, 0.92, length(n2)) * smoothstep(0.15, 0.88, dot(normalize(n2 + 1e-4), normalize(vec2(-0.62, 0.78))));
        body = mix(body, vec3(1.0, 0.97, 0.99), clamp(spec1 * 0.72 + crescent * 0.55, 0.0, 0.92));

        // 右下柔和环境反光
        float rimBR = smoothstep(0.42, 0.95, length(n2)) * smoothstep(0.22, 0.92, dot(normalize(n2 + 1e-4), normalize(vec2(0.58, -0.76))));
        body = mix(body, vec3(1.0, 0.94, 0.97), rimBR * uRimStrength * 0.58);

        // 轻微时间高光微动（iTime = 0 时完全静止）
        float shimmer = 0.03 * sin(iTime * 2.2 + n2.x * 4.0) * smoothstep(0.0, 0.1, abs(iTime));
        body += vec3(shimmer);

        col = mix(col, body, mask);
    }

    fragColor = vec4(clamp(col, 0.0, 1.0), 1.0);
}
`;

  const PRIMARY_STAGES = [
    [0, "观察参考图", "运行中", "active", "观察角色读取固定原图与要求，记录元素 E、特征 F 与关系 R。", ["reference", "request"], []],
    [2, "发布观察报告", "已发布", "done", "观察包记录 3 个元素、8 个特征和 3 条关系，含 12 处像素测量锚点。", ["reference", "request"], ["elements", "features", "relations"]],
    [5, "发布整图方案", "已发布", "done", "规划把观察条目映射为 9 个实现方法 M1–M9，组织整图方案 S1。", ["elements", "features", "relations"], ["mechanisms", "sketches"]],
    [7, "门禁 A · 确认方案", "等待人工", "wait", "标准草案已整理。人工核对观察事实与缺口，选择整图/局部/对照路线并冻结标准。", ["sketches", "draft"], []],
    [9, "冻结评审标准", "已确认", "done", "操作者选定 S1 直接生成整图，并冻结 V2 六维评审标准。", ["sketches", "draft", "event:8"], ["frozen"]],
    [11, "生成整图", "运行中", "active", "生成角色依据选定方案编写单 Pass GLSL 并真实 WebGL2 渲染。", ["reference", "request", "sketches"], []],
    [13, "登记首轮候选", "已登记", "done", "生成角色选定首轮候选 C002，渲染预览与源码已固化。", ["reference", "sketches"], ["code", "preview"]],
    [16, "发布独立评审", "已发布", "done", "盲评角色对照双图、冻结标准与成对像素采样，发布 V2 评审报告。", ["reference", "preview", "frozen"], ["review"]],
    [19, "门禁 B · 审核候选", "等待人工", "wait", "首轮评审标出 3 项重大问题，诊断建议修订高光、底缘与投影结构。", ["review", "diagnosis", "code"], []],
    [20, "改派结构修订", "已提交", "done", "人工改派至 GLSL 结构修改，携带保护区与修订靶点进入下一轮。", ["review", "diagnosis", "code"], ["event:20"]],
    [24, "输出预算耗尽", "运行受阻", "error", "第二轮生成在登记新候选前触发输出 token 封顶。", ["frozen", "event:20"], ["event:23", "event:24"]],
    [26, "补充预算恢复", "历史操作", "plain", "实验补充输出额度后，从首轮已评审候选继续推进。", ["event:24"], ["event:26", "preview"]],
    [31, "登记修订候选", "已登记", "done", "第三轮返回新候选 C002，进入独立评审与回归检查。", ["event:27", "sketches"], ["code", "preview"]],
    [36, "诊断校验失败", "阶段异常", "error", "第三轮评审发现 1 项颜色回归，诊断归因校验未通过。", ["review", "code"], ["event:36"]],
    [38, "回滚首轮候选", "已回滚", "done", "操作者回滚至首轮 C002，清除回归分支作为新修订起点。", ["event:37"], ["preview", "review"]],
    [44, "登记最终候选", "已登记", "done", "第四轮选定 C001，等待复评。", ["event:40", "sketches"], ["code", "preview"]],
    [47, "门禁 B · 复核修订", "等待人工", "wait", "复评未见重大问题，各采样点通道误差在 ±3 以内，仅 1 项轻微差异。", ["preview", "review", "frozen"], []],
    [49, "验收并交付", "已交付", "done", "人工接受轻微差异，导出 shader.glsl、uniforms.json 与 shader.baked.glsl。", ["review", "event:48"], ["accepted", "finalPng", "finalCode", "uniforms", "baked"]],
  ].map(([index, title, status, tone, blurb, inputs, outputs]) => ({
    index, title, status, tone, blurb, inputs, outputs,
  }));

  const PAIRED_MAP = {
    "T-C4-03": "T-C7-R01",
    "T-C7-R01": "T-C4-03",
    "T-C6-14": "T-C7-R02",
    "T-C7-R02": "T-C6-14",
  };

  function buildInitialCatalog() {
    const map = new Map();

    // 1. 活态交互示例 A：停在门禁 A（支持双探针串联、隔离底色、双方案三联对照、六维标准编辑）
    const liveGateA = {
      run: "run-live-gate-a",
      title: "粉色光泽球 · 活态门禁 A 演练",
      kind: "live",
      target: "workflow",
      outcome: "等待门禁 A",
      phase: "gate_a",
      currentScope: "scene",
      interactive: true,
      width: archive.width,
      height: archive.height,
      frame: 0.0,
      round: 0,
      maxRounds: 4,
      remainingCalls: 86,
      remainingTokens: 214500,
      defaultAt: 3,
      events: [
        { time: "2026-11-30T09:10:00Z", event: "stage_start", stage: "analysis", phase: "analysis", round: 0, revision: 1, remaining_model_calls: 100, remaining_output_tokens: 256000 },
        { time: "2026-11-30T09:12:18Z", event: "stage_end", stage: "analysis", phase: "planning", round: 0, revision: 12, observation: "analysis/run-tdxkifde/report", remaining_model_calls: 94, remaining_output_tokens: 238400 },
        { time: "2026-11-30T09:15:02Z", event: "stage_end", stage: "planning", phase: "criteria", round: 0, revision: 25, observation: "analysis/run-tdxkifde/report", planning: "planning/run-2xzpe21v/report", remaining_model_calls: 89, remaining_output_tokens: 223000 },
        { time: "2026-11-30T09:16:10Z", event: "state", stage: "criteria", phase: "gate_a", round: 0, revision: 31, observation: "analysis/run-tdxkifde/report", planning: "planning/run-2xzpe21v/report", criteria: "criteria-draft-037.json", remaining_model_calls: 86, remaining_output_tokens: 214500 },
      ],
      stages: [
        { index: 0, title: "观察参考图", status: "已完成", tone: "done", blurb: "完成全图 E/F/R 与 12 处像素锚点测量。", inputs: ["reference", "request"], outputs: ["elements", "features", "relations"] },
        { index: 1, title: "微回路 · 锚点校验", status: "自动通过", tone: "done", micro: true, blurb: "观察与测量锚点一致，无阻断性观察矛盾。", inputs: ["elements", "features"], outputs: [] },
        { index: 2, title: "规划整图 M/S", status: "已发布", tone: "done", blurb: "生成方案 S1（含 1 个高光备选与 2 个高风险局部试验点）。", inputs: ["elements", "features", "relations"], outputs: ["mechanisms", "sketches"] },
        { index: 3, title: "门禁 A · 确认方案", status: "等待人工", tone: "wait", blurb: "请在右侧驾驶舱核对观察缺口，选择「整图 / 局部试验（支持双探针串联）/ 双方案对照」并冻结 V2 标准。", inputs: ["sketches", "draft"], outputs: [] },
      ],
      gates: { a: [3], b: [] },
      films: [],
      documents: {
        ...archive.documents,
        sketches: {
          ...archive.documents.sketches,
          body: [
            {
              ...(archive.documents.sketches.body[0] || { id: "S1", name: "单Pass糖果粉球整图方案" }),
              alternatives: [
                { reason: "用解析距离场月牙高光替代 Blinn-Phong，降低左上高光宽度漂移风险", changes: { F5: ["M5-alt"] } },
              ],
              risk_probes: [
                { probe_id: 0, target_ids: ["F5"], reason: "验证左上贴缘月牙高光的宽度与柔边衰减", default_region: { left: 78, top: 44, right: 245, bottom: 180 } },
                { probe_id: 1, target_ids: ["F7", "R2"], reason: "验证球底细弧与柔和接触阴影的过渡边界", default_region: { left: 105, top: 380, right: 410, bottom: 510 } },
              ],
              gaps: [{ refs: ["F5"], description: "贴缘高光弯曲弧度需通过渲染后实测校准" }],
            },
          ],
        },
      },
      candidates: {},
      anchors: archive.anchors || [],
      packages: archive.packages,
      criteriaDraft: structuredClone(archive.documents.draft.body),
      comparisonItems: null,
      promotedSnippets: [],
      queuedProbes: [],
      activeProbe: null,
      probeRegion: { left: 78, top: 44, right: 245, bottom: 180 },
    };
    map.set(liveGateA.run, liveGateA);

    // 2. 活态交互示例 B：停在门禁 B（含 2 个候选版本供测试历史候选防误锁 & 回滚，且带 escalation_routes 连败升级护栏）
    const liveGateB = {
      run: "run-live-gate-b",
      title: "粉色光泽球 · 活态门禁 B 演练",
      kind: "live",
      target: "workflow",
      outcome: "等待门禁 B",
      phase: "gate_b",
      currentScope: "scene",
      interactive: true,
      width: archive.width,
      height: archive.height,
      frame: 0.0,
      round: 2,
      maxRounds: 4,
      remainingCalls: 36,
      remainingTokens: 6034,
      defaultAt: 5,
      bestCandidateId: "run-cbcl20qq:run-cbcl20qq-c002",
      escalations: [
        {
          issueKey: "F5",
          from: "numeric_tuning",
          to: "code_structure",
          reason: "F5（左上月牙亮芯）经连续 2 次数值调参仍触发 structure_bottleneck，控制面建议升级至「修订 GLSL 结构」",
        },
      ],
      promotedSnippets: [
        { id: "probe-0", target: "R2 底部接触阴影", digest: "sha256:9f41e8" },
      ],
      events: [
        { ...archive.events[2], round: 0 },
        { ...archive.events[5], round: 0 },
        { ...archive.events[9], round: 0 },
        { ...archive.events[31], round: 1, candidate: "run-lx76dcs5:run-lx76dcs5-c002", review: "review/run-u0fbn8kt/report", label: "R1 历史候选（含 1 项回归）" },
        { ...archive.events[16], round: 2, label: "微回路 · 补齐采样 & 优化器探底" },
        { ...archive.events[19], round: 2, phase: "gate_b", candidate: "run-cbcl20qq:run-cbcl20qq-c002", best: "run-cbcl20qq:run-cbcl20qq-c002" },
      ],
      stages: [
        { index: 0, title: "观察 E/F/R", status: "已发布", tone: "done", blurb: "3 元素 · 8 特征 · 3 关系。", inputs: ["reference", "request"], outputs: ["elements", "features", "relations"] },
        { index: 1, title: "规划 M/S", status: "已发布", tone: "done", blurb: "整图方案 S1。", inputs: ["elements", "features", "relations"], outputs: ["mechanisms", "sketches"] },
        { index: 2, title: "门禁 A 冻结", status: "已确认", tone: "done", blurb: "已冻结 V2 六维标准并选择 S1。", inputs: ["sketches", "draft"], outputs: ["frozen"] },
        { index: 3, title: "R1 候选（历史）", status: "已评审", tone: "done", blurb: "点此节点可体验「历史候选防误操作锁」与回滚保护。", inputs: ["reference", "sketches"], outputs: ["code", "preview", "review"] },
        { index: 4, title: "微回路 · 寻优探底", status: "结构瓶颈", tone: "done", micro: true, blurb: "受控数值优化器返回 structure_bottleneck，触发连败升级提醒。", inputs: ["reference", "preview", "frozen"], outputs: ["review"] },
        { index: 5, title: "门禁 B · 审核候选", status: "等待人工", tone: "wait", blurb: "当前候选有 3 项重大问题。可去 GLSL 沙盒试调并一键回流决策，或按连败升级护栏执行结构修订。", inputs: ["review", "diagnosis", "code"], outputs: [] },
      ],
      gates: { a: [], b: [3, 5] },
      films: [3, 5],
      documents: {
        ...archive.documents,
        "candidate1-code": {
          ...archive.documents["candidate1-code"],
          body: PARAMETERIZED_SPHERE_GLSL,
        },
      },
      candidates: archive.candidates,
      anchors: archive.anchors || [],
      packages: archive.packages,
      declaredUniforms: ["uRadius", "uTopDepth", "uSpecPower", "uRimStrength", "uShadowAlpha", "uTopColor", "uBottomColor"],
    };
    map.set(liveGateB.run, liveGateB);

    // 3. 真实历史工作流：粉色光泽球复现（完整 50 条 trace 回放）
    const pink = {
      ...archive,
      title: "粉色光泽球复现（历史回放）",
      kind: "workflow",
      target: "workflow",
      outcome: "已交付",
      phase: "delivered",
      defaultAt: 19,
      stages: PRIMARY_STAGES,
      films: [19, 36, 47],
      gates: { a: [7], b: [19, 47] },
      maxRounds: 4,
    };
    map.set(pink.run, pink);

    // 4. 历史其他工作流（橙色圆形已交付 / 受阻）
    for (const rec of archive.otherRecords || []) {
      const stages = (rec.points || []).map(([index, title, status, tone, blurb, inputs, outputs]) => ({
        index, title, status, tone, blurb, inputs, outputs,
      }));
      map.set(rec.run, {
        ...rec,
        kind: "workflow",
        target: rec.target || "workflow",
        phase: rec.outcome === "受阻" ? "blocked" : "delivered",
        stages,
        maxRounds: 4,
      });
    }

    // 5. 父工作流的子 Agent 记录
    const taskInputs = {
      analysis: ["reference", "request"],
      planning: ["elements", "features", "relations", "request"],
      generation: ["reference", "sketches"],
      review: ["reference", "preview", "frozen"],
    };
    for (const child of archive.children || []) {
      const role = TARGETS[child.target];
      const inputs = taskInputs[child.target] || [];
      map.set(child.run, {
        ...child,
        title: `${role.label} · 粉色光泽球`,
        kind: "task",
        parent: pink.run,
        outcome: "已完成",
        phase: "completed",
        defaultAt: 1,
        events: child.sourceIndices.map((i) => pink.events[i]),
        width: pink.width,
        height: pink.height,
        frame: pink.frame,
        stages: [
          { index: 0, title: `${role.label} 开始`, status: "运行中", tone: "active", blurb: `读取固定输入：${role.from}。`, inputs, outputs: [] },
          { index: 1, title: "发布阶段产物", status: "已完成", tone: "done", blurb: `已发布：${role.to}。`, inputs, outputs: child.outputs },
        ],
        documents: pink.documents,
        candidates: pink.candidates,
        anchors: pink.anchors,
      });
    }

    return map;
  }

  function buildBenchmarkHistory() {
    const coreIds = archive.bench.suites.core;
    const baseline = {
      id: "batch-v0.9-baseline",
      label: "基线批次 v0.9（旧单轮生成）",
      date: "2026-11-22",
      model: "glm-4.5v · 无微回路",
      totalCalls: 412,
      totalOutputTokens: 1684200,
      avgRounds: 2.9,
      results: {},
    };
    const experiment = {
      id: "batch-v1.0-workflow",
      label: "当前批次 v1.0（双门禁 + 数值优化）",
      date: "2026-11-29",
      model: "glm-4.5v · 视觉记忆开",
      totalCalls: 318,
      totalOutputTokens: 1192400,
      avgRounds: 1.8,
      results: {},
    };

    const basePass = new Set(["T-C1-01", "T-C1-05", "T-C2-01", "T-C2-07", "T-C3-04", "T-C4-03", "T-C5-14", "T-C6-04", "T-C7-02", "T-C7-R01"]);
    const baseBlocked = new Set(["T-C4-15", "T-C5-10", "T-C6-14", "T-C7-06"]);
    const expPass = new Set(["T-C1-01", "T-C1-05", "T-C1-11", "T-C2-01", "T-C2-07", "T-C2-13", "T-C3-04", "T-C3-07", "T-C4-03", "T-C4-13", "T-C5-13", "T-C5-14", "T-C6-04", "T-C6-13", "T-C7-02", "T-C7-06", "T-C7-R01", "T-C7-R02"]);
    const expBlocked = new Set(["T-C5-16"]);

    coreIds.forEach((id, idx) => {
      baseline.results[id] = {
        status: basePass.has(id) ? "accepted" : baseBlocked.has(id) ? "blocked" : "needs_revision",
        rounds: 1 + (idx % 3),
        calls: 10 + (idx % 9),
        tokens: 38000 + (idx % 7) * 8500,
      };
      experiment.results[id] = {
        status: expPass.has(id) ? "accepted" : expBlocked.has(id) ? "blocked" : "needs_revision",
        rounds: expPass.has(id) ? 1 + (idx % 2) : 3,
        calls: 8 + (idx % 6),
        tokens: 26000 + (idx % 6) * 6200,
      };
    });
    return { baseline, experiment };
  }

  const records = buildInitialCatalog();
  const benchHistory = buildBenchmarkHistory();

  const state = {
    view: "studio",
    navCollapsed: typeof window !== "undefined" ? window.innerWidth <= 1120 : false,
    navUserToggled: false,
    cockpitCollapsed: false,
    drawerSize: "normal", // collapsed | normal | expanded
    openAccordions: new Set(["gatea-route", "gatea-criteria", "gateb-major", "gateb-diag", "delivered-pack", "blocked-pack"]),
    runFilter: "all",
    runSearch: "",
    activeRunId: "run-live-gate-b",
    cursor: 5,
    positions: new Map(),
    drawerTab: "artifacts",
    artifactSubTab: "efr",
    codeDiffMode: false,
    baselineCandidateId: "",
    logFilter: "all",
    playing: null,
    // 门禁 A 局部试验与对照状态
    gateATab: "generate_scene",
    probeFirstId: 0,
    probeSecondId: "",
    probeContextMode: "crop", // crop | solid | proxy
    probeSolidColor: "#14151c",
    probeProxyText: "保持球体主体遮罩，局部独立渲染高光层",
    // 门禁 B 改派与回滚状态
    gateBMode: "recommended",
    selectedReroute: "code_structure",
    selectedUniforms: new Set(["uSpecPower", "uRimStrength"]),
    selectedDisputedIds: new Set(["F5"]),
    rerouteReasonDraft: "",
    showRollbackPicker: false,
    // 连续审阅队列
    reviewQueue: null,
    // 评测中心状态
    benchSubTab: "gallery",
    benchPreset: "smoke",
    benchCatFilter: "ALL",
    benchCompFilter: "ALL",
    benchModeFilter: "ALL",
    benchPairedOnly: false,
    benchSearch: "",
    benchSelected: new Set(archive.bench.suites.smoke),
    benchDrilldown: null, // { cat, comp }
    activeBatch: null,
    // GLSL 沙盒与双向回流状态
    labCode: PARAMETERIZED_SPHERE_GLSL,
    labTitle: "粉色光泽球（参数外置版）",
    labWidth: 505,
    labHeight: 527,
    labRefId: "run-nfpsol7c",
    labCompareMode: "side", // single | side | wipe | diff4
    labBg: "grid",
    labOrigin: null, // { runId, runTitle, candidateLabel }
    // 新建运行抽屉状态
    newRunTab: "workflow",
    newRunAgent: "analysis",
    newRunHandoff: null,
    newRunRefImage: null,
    newRunRenderedImage: null,
    serial: 1,
  };

  const listeners = new Set();
  function subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); }
  function emit(reason = "change") { listeners.forEach((fn) => fn(reason)); }

  function toast(msg) {
    const region = document.getElementById("toast-region");
    if (!region) return;
    while (region.children.length >= 2) region.firstElementChild.remove();
    const node = document.createElement("div");
    node.className = "toast";
    node.textContent = msg;
    region.append(node);
    setTimeout(() => node.remove(), 2600);
  }

  function currentRun() {
    return records.get(state.activeRunId) || [...records.values()][0];
  }

  function isPendingRun(r) {
    return Boolean(r && ["gate_a", "gate_b", "blocked"].includes(r.phase));
  }

  function pendingRuns() {
    return [...records.values()].filter(isPendingRun);
  }

  function selectRun(runId, goLatest = false) {
    const next = records.get(runId);
    if (!next) return;
    if (state.playing) { clearInterval(state.playing); state.playing = null; }
    state.positions.set(state.activeRunId, state.cursor);
    state.activeRunId = runId;
    state.cursor = goLatest ? next.events.length - 1 : (state.positions.get(runId) ?? next.defaultAt ?? next.events.length - 1);
    state.baselineCandidateId = "";
    state.showRollbackPicker = false;
    state.view = "studio";
    emit("run-selected");
  }

  function setView(view) {
    if (!["studio", "canvas", "bench", "lab"].includes(view)) return;
    if (state.playing) { clearInterval(state.playing); state.playing = null; }
    state.view = view;
    emit("view-changed");
  }

  function getArtifact(run, cursor, key) {
    if (!run) return null;
    if (key.startsWith("event:")) {
      const idx = Number(key.slice(6));
      const row = run.events[idx];
      if (!row) return null;
      return { title: row.label || row.stage || row.event, path: `workflow-trace.jsonl #${idx + 1}`, kind: "JSONL", body: row };
    }
    const row = run.events[cursor] || run.events.at(-1) || {};
    const cand = row.candidate && run.candidates?.[row.candidate];
    if (["preview", "code", "review", "diagnosis"].includes(key)) {
      if (!cand) return null;
      if (key === "review" && !row.review) return null;
      if (key === "diagnosis" && !row.diagnosis) return null;
      return run.documents?.[cand.prefix + key] || null;
    }
    const doc = run.documents?.[key];
    if (!doc) return null;
    return doc.alias ? { ...doc, body: run.documents[doc.alias]?.body } : doc;
  }

  function getPoint(run, cursor) {
    const marked = (run.stages || []).find((s) => s.index === cursor);
    if (marked) return marked;
    const row = run.events[cursor] || {};
    return {
      index: cursor,
      title: row.label || row.stage || row.event || "状态快照",
      status: row.event === "stage_error" ? "阶段异常" : "事件节点",
      tone: row.event === "stage_error" ? "error" : "active",
      blurb: row.error || row.reason || `工作流记录了第 ${row.revision ?? cursor + 1} 版快照。`,
      inputs: ["reference", "request"].filter((k) => run.documents?.[k]),
      outputs: [`event:${cursor}`],
    };
  }

  function openArtifactModal(title, kind, path, content, isImage = false) {
    const dialog = document.getElementById("artifact-dialog");
    document.getElementById("artifact-dialog-kind").textContent = `${kind}${path ? " · " + path : ""}`;
    document.getElementById("artifact-dialog-title").textContent = title;
    const copyBtn = document.getElementById("artifact-dialog-copy");
    const body = document.getElementById("artifact-dialog-body");
    if (isImage) {
      copyBtn.hidden = true;
      body.innerHTML = `<img class="dialog-img" src="${content}" alt="${esc(title)}">`;
    } else {
      const text = typeof content === "string" ? content : JSON.stringify(content, null, 2);
      copyBtn.hidden = false;
      copyBtn.dataset.copyPayload = text;
      copyBtn.textContent = "复制内容";
      body.innerHTML = `<pre class="dialog-pre">${esc(text)}</pre>`;
    }
    dialog.showModal();
  }

  function parseUniforms(glsl) {
    const out = [];
    const re = /^\s*uniform\s+(float|vec2|vec3|vec4)\s+([A-Za-z_]\w*)\s*;(.*)$/gm;
    let m;
    while ((m = re.exec(glsl)) !== null) {
      const [, type, name, tail] = m;
      if (["iTime", "iResolution", "iFrame"].includes(name)) continue;
      const minM = tail.match(/min=([+-]?[\d.]+)/);
      const maxM = tail.match(/max=([+-]?[\d.]+)/);
      const defM = tail.match(/default=([+-]?[\d.,]+)/);
      const count = type === "float" ? 1 : Number(type.slice(3));
      const min = minM ? Number(minM[1]) : 0;
      const max = maxM ? Number(maxM[1]) : 1;
      let val;
      if (defM) {
        const nums = defM[1].split(",").map(Number).filter(Number.isFinite);
        val = count === 1 ? (nums[0] ?? 0.5) : Array.from({ length: count }, (_, i) => nums[i] ?? 0.5);
      } else {
        val = count === 1 ? 0.5 : Array(count).fill(0.5);
      }
      out.push({ type, name, count, min, max, value: structuredClone(val), defaultValue: structuredClone(val) });
    }
    return out;
  }

  function bakeUniformsToGlsl(glsl, uniformSpecs) {
    const map = new Map(uniformSpecs.map((u) => [u.name, u]));
    return glsl.replace(/^(\s*)uniform\s+(float|vec2|vec3|vec4)\s+([A-Za-z_]\w*)\s*;(.*)$/gm, (line, indent, type, name) => {
      const u = map.get(name);
      if (!u) return line;
      const fmtF = (n) => {
        const s = Number(n).toFixed(4).replace(/0+$/, "");
        return s.endsWith(".") ? s + "0" : s;
      };
      const expr = u.count === 1 ? fmtF(u.value) : `${type}(${u.value.map(fmtF).join(", ")})`;
      return `${indent}const ${type} ${name} = ${expr}; // baked`;
    });
  }

  return {
    archive,
    records,
    benchHistory,
    state,
    esc,
    fmt,
    fmtTime,
    DIM_LABELS,
    CAT_LABELS,
    MODE_LABELS,
    VERDICT_LABELS,
    ROUTE_SPECS,
    TARGETS,
    PAIRED_MAP,
    PARAMETERIZED_SPHERE_GLSL,
    subscribe,
    emit,
    toast,
    currentRun,
    isPendingRun,
    pendingRuns,
    selectRun,
    setView,
    getArtifact,
    getPoint,
    openArtifactModal,
    parseUniforms,
    bakeUniformsToGlsl,
  };
})();
