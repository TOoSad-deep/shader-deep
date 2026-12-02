# Shader Deep Studio v2 前端原型开发与使用指南

要提交实际任务, 在 `apps/shader_deep` 运行 `make web` 并打开终端显示的 HTTP 地址。服务端版本使用[工作台入口](../../../src/shader_deep/web/assets/studio.html)和[本地工作台运行说明](../../../README.md#本地可视化界面)。本目录保留可独立打开的演示。

本目录存放 Shader Deep 新信息架构的**离线可交互前端原型**（纯原生 HTML / CSS / ES + 浏览器原生 WebGL2，**零构建步骤、零外部 CDN 依赖**），供开发者与 AI 编码代理查阅架构、继续迭代，或作为迁移至 [`src/shader_deep/web/`](../../../src/shader_deep/web/server.py) 真实前端的蓝本。

> 旧版对照入口 [`../workbench.html`](../workbench.html) 与数据目录 [`../studio/`](../studio/snapshot.js) 保持只读未改动；本原型直接复用 [`../studio/snapshot.js`](../studio/snapshot.js) 中的真实历史运行记录与 `shader_effects_v0` 26 道核心基准题。

---

## 1. 快速打开与 URL 路由

- **直接打开**：浏览器打开 [`../studio-v2.html`](../studio-v2.html)（兼容 `file://` 与本地静态 HTTP 服务）。
- **本地静态服务**（推荐，便于 Playwright 自动化验证）：
  ```bash
  python3 -m http.server 8766 --directory apps/shader_deep/docs/prototypes
  # 访问 http://127.0.0.1:8766/studio-v2.html
  ```
- **支持的 URL 查询参数**：
  - `?view=studio|canvas|bench|lab`：直达对应一级工作区（默认 `studio`）。
  - `?run=<run-id>`：在工作台直接打开指定运行（如 `?run=run-live-gate-a`、`?run=run-live-gate-b`、`?run=run-nfpsol7c`）。

---

## 2. 真实执行 vs 本地模拟边界

其他 AI 或开发者在验收与二次开发时，必须区分以下两类能力：

| 类别 | 能力范围 | 说明 |
| --- | --- | --- |
| **浏览器本机真实执行** | WebGL2 ES 3.00 片段着色器编译、链接、实时渲染与 PNG 导出；全图 RGB `MAE` / `\|ΔLuma\|` 与 `Diff ×1 / ×4` 逐像素计算；2D Canvas 原像素窗口裁剪探针；`uniform` 声明解析与 `const` 单文件烘焙 | 在浏览器端真实运行，不依赖后端服务 |
| **前端离线模拟** | 工作流阶段推进、门禁 A/B 决策流转、自由画布中 5 大认知 Agent 的拓扑执行、评测批次进度与历史跨批次对比 | 复用真实运行制品格式与脱敏题目结构；**零真实网络请求、零真实 LLM 扣费** |

---

## 3. 文件结构与模块职责路由

按 [`../studio-v2.html`](../studio-v2.html) 中的 `<script>` 加载顺序排列（无打包器，模块通过 `window.SD*` 命名空间显式挂载）：

| 文件 | 全局挂载 / 自定义元素 | 职责与修改入口 |
| --- | --- | --- |
| [`../studio-v2.html`](../studio-v2.html) | — | 顶栏 4 个一级工作区导航、环境状态 Popover、常驻视图容器与 3 个原生 `<dialog>`（新建运行 / 制品详情 / 快捷键） |
| [`styles.css`](styles.css) | — | 暗色工作台设计令牌、三栏/四栏自适应布局、抽屉三档高度、自由画布节点与贝塞尔连线样式 |
| [`data.js`](data.js) | `window.SD` | 全局 `state`、运行目录 `records`（含 2 条活态门禁演练 + 历史回放）、评测基线 `benchHistory`、发布/订阅总线、`uniform` 解析与烘焙工具 |
| [`inspector.js`](inspector.js) | `<shader-inspector-v2>` | 升级版双图视觉检验台（并排 / 卷帘 / `Diff ×1` / `Diff ×4`、4 种底板、同步缩放平移、吸管 `ΔRGB/ΔLuma`、锚点/保护区叠加、拖拽框选 `target_region`） |
| [`webgl-lab.js`](webgl-lab.js) | `window.SDLAB` | **GLSL 沙盒**：真实 WebGL2 渲染器、`#line 1` 同步行号槽与错误行跳转、外置参数滑块/拾色器、`eval_times` 关键帧、与门禁 B 的双向回流条 |
| [`studio-view.js`](studio-view.js) | `window.SDSTUDIO` | **工作台**：运行收件箱、单行流水线（含自动微回路与终态/节点状态分离）、底部四标签抽屉、门禁 A/B 驾驶舱与连续审阅队列 |
| [`canvas-view.js`](canvas-view.js) | `window.SDCANVAS` | **自由画布**：10 类原生节点、5 色强类型端口与盲评隔离、DAG 环路校验、Kahn 拓扑执行器、脏状态传播、整卡自由拖拽与交互式小地图 |
| [`bench-view.js`](bench-view.js) | `window.SDBENCH` | **评测中心**：`shader_effects_v0` 26 核心题画廊、批次启动与排队题自动唤醒、`C1–C7 × S1–S3` 热力矩阵点击下钻与未通过题一键重跑 |
| [`new-run-drawer.js`](new-run-drawer.js) | `window.SDNEWRUN` | 全局右侧模态抽屉：完整工作流、4 类单 Agent 调试（含独立评审双图拖拽与 JSON 双向编辑）、导入外部 CLI 报告包 |
| [`app.js`](app.js) | — | 顶栏导航同步、半屏自适应收折、`<dialog>` 外部点击关闭降级与全局键盘快捷键分发 |

---

## 4. 四大一级工作区与核心交互契约

### 4.1 工作台（`view="studio"`）
- **门禁 A（方案与标准冻结）**：支持整图生成、1～2 项局部高风险探针串联（`run_probe`，含 `crop / solid / proxy` 隔离上下文与左图框选 `target_region`）、双方案并行三联对照（`compare_plans`）；V2 六维必查项支持可逆勾选与回车追加。
- **门禁 B（审核、归因与交付）**：支持重大问题定位至画布样区、控制面连败升级护栏（`escalation_routes`）、历史候选防误操作锁与显式回滚选择器、局部片段晋升并自动回流整图（`verified_probes`）。
- **视觉检验台持久化**：在 `J / K` 连续审阅或切换运行时自动复用 `<shader-inspector-v2>` 实例，保留用户的底板色与双图比对模式偏好；框选回填 `target_region` 仅在活态门禁 A 生效。

### 4.2 自由画布（`view="canvas"`）
- **5 类强类型端口与契约守卫**：`PNG`（蓝）、`观察 E/F/R`（青绿）、`规划 M/S`（紫）、`GLSL`（琥珀）、`评审/归因`（珊瑚红）。拖拽或单击输出端口时实时高亮兼容输入端并淡化不兼容端，阻断跨类型连接与有向环路。
- **盲评物理隔离**：`④ 独立评审 Agent` 仅暴露 `参考 PNG` 与 `候选 PNG` 输入口，物理隔离上游观察、规划与 GLSL。
- **10 类节点与 3 套模板**：涵盖 `参考图像 PNG`、`局部裁剪探针`、5 大专精 Agent、`受控数值优化器`、`两元素整图组合`（对应 `run_scene_generation`）及内嵌实时渲染的 `WebGL2 实时预览`；内置双路线并行探索、局部裁剪整图组合、寻优盲评诊断全闭环 3 套模板。
- **自由操控与状态一致性**：
  - 节点整卡除端口外任意区域可自由拖拽（按住 `Shift` 以 `16px` 网格吸附；`⋮⋮` 按钮聚焦支持方向键微调）；左侧组件库支持点击或直接拖入画布指定坐标；左下角小地图显示实时视野框并支持点击/拖拽定位。
  - 修改上游配置或调整连线时，下游已产出节点自动标为 `已过期·待重跑`（`status-stale`）；单跑下游节点自动按拓扑补跑未就绪祖先；执行中支持 `■ 停止执行`。
  - 节点产物可一键送入 `GLSL 沙盒` 或按实际产出类型纯净导出至 `工作台`（`live_webgl` 节点实时截取 WebGL2 帧）。

### 4.3 评测中心（`view="bench"`）
- 仅向 Agent 暴露脱敏 `AgentBenchmarkInput`，隔离真值 GLSL 与评分标准。
- 启动批次后前 3 题立即进入门禁，点击 **「进入 Studio 连续审阅」** 在工作台看全图证据拍板；每完成 1 题自动唤醒批次内下一道 `排队中` 题目；支持在工作台顶部一键退出队列。
- `能力矩阵与跨批次对比` 支持点击任意 `C1–C7 × S1–S3` 单元格下钻查看明细，并一键勾选本组或全部未通过题重跑。

### 4.4 GLSL 沙盒（`view="lab"`）
- 遵循单 Pass GLSL ES 3.00 `mainImage(out vec4 fragColor, in vec2 fragCoord)` 契约（外层自动注入 `#version 300 es`、`iResolution`、`iTime` 与 `#line 1`，详见 [`../../../src/shader_deep/rendering/webgl2.js`](../../../src/shader_deep/rendering/webgl2.js)）。
- 自动解析 `uniform float|vec2|vec3|vec4` 注释中的 `min= / max= / default=` 生成实时滑块与颜色选择器，支持导出 `uniforms.json` 与 `const` 烘焙单文件。
- 从工作台进入时展示顶部双向回流条，可将试调后的参数名或结构瓶颈结论一键带回原运行门禁 B。
- 播放动画时缓存参考图像素并将全图 MAE 误差计算节流至 `160ms`；代码编辑器支持 `Tab` 插入 4 空格（按 `Esc` 后再按 `Tab` 可无障碍移出焦点）。

---

## 5. 全局快捷键速查

| 快捷键 | 作用域 | 功能 |
| --- | --- | --- |
| `1` `2` `3` `4` | 工作台 / GLSL 沙盒 | 切换比对模式（工作台：并排 / 卷帘 / `Diff ×1` / `Diff ×4`；沙盒：仅画布 / 并排 / 卷帘 / `Diff ×4`） |
| `B` | 工作台 / GLSL 沙盒 | 循环切换画布底板（棋盘格 / 暗房 / 纯黑 / 纯白） |
| `[` / `]` | 工作台 | 切换流水线上一个 / 下一个阶段节点 |
| `J` / `K` | 工作台（连续审阅队列） | 切至下一题 / 上一题 |
| `D` | 工作台 | 循环切换底部抽屉高度（收起 / 标准 / 高视图） |
| `Delete` / `Backspace` | 自由画布 | 删除当前选中的节点或连线（执行中锁定） |
| `Shift` + 拖拽节点 | 自由画布 | `16px` 网格吸附定位 |
| `N` / `?` / `Esc` | 全局 | 打开新建运行抽屉 / 开关快捷键面板 / 关闭当前弹层 |

---

## 6. 二次开发与维护不变量（AI / 开发者必读）

1. **不要改动旧原型基准**：保持 [`../workbench.html`](../workbench.html) 与 [`../studio/`](../studio/snapshot.js) 原样，方便回归对比。
2. **禁止在 3 列 CSS Grid 媒体查询中对子栏使用 `display: none`**：如 `.flow-shell` / `.studio-shell` 在 `≤ 1120px` 下通过 `.palette-collapsed` / `.nav-collapsed` 配合 `0px` 列宽与 `visibility: hidden` 收折，避免后续网格子元素错位挤入 `0px` 列。
3. **单行输入回车提交必须防中文输入法误触**：任何自定义 `keydown` 的 `Enter` 提交均须同时检查 `if (e.isComposing || e.keyCode === 229) return;`（兼容 Safari WebKit 顺序反转）。
4. **局部更新优先于破坏 DOM**：在 `pointerdown` 阶段不得重建会接收后续 `click` 事件的目标按钮（例如自由画布端口引脚通过 `syncPortHighlights()` 原地切换类名，确保拖拽连线与原地单击连线同时可用）。
5. **保持零外部构建与 CSP 兼容**：不引入远程字体/脚本 CDN，以便后续直接迁移至 [`src/shader_deep/web/server.py`](../../../src/shader_deep/web/server.py) 的严格 `Content-Security-Policy`。

---

## 7. 接入真实后端（`src/shader_deep/web/`）的替换映射

将本原型接入真实后端时，UI 层（`studio-view.js` / `inspector.js` / `webgl-lab.js` / `styles.css`）可直接复用，仅需替换 [`data.js`](data.js) 与提交处理函数中的数据源：

| 原型模拟位置 | 真实后端接口（见 [`server.py`](../../../src/shader_deep/web/server.py)） | 契约来源 |
| --- | --- | --- |
| `window.SD.records` 初始快照与轮询 | `GET /api/jobs` + `GET /files/{job_id}/{relative_path}` | [`jobs.py`](../../../src/shader_deep/web/jobs.py) |
| `new-run-drawer.js` `submitRun()` | `POST /api/jobs`（需带请求头 `X-Shader-Token` 与同源 `Origin`） | `Submission` |
| `studio-view.js` 门禁 A / 门禁 B 提交、回滚与归档 | `POST /api/advance/{job_id}` | [`contracts.py`](../../../src/shader_deep/workflows/optimization_workflow/contracts.py) 中的 `GateADecision` / `GateBDecision` |
| 中止运行中的任务 | `POST /api/stop/{job_id}` | `Jobs.stop()` |
| 自由画布拓扑执行与 `scene_compose` | 需在后端补充 DAG 编排执行端点，复用现有单模块入口与 `run_generation_comparison` / `run_scene_generation` | [`api.py`](../../../src/shader_deep/api.py) |

---

## 8. 变更后验证命令

修改本目录代码或文档后，在仓库根目录执行以下检查：

```bash
# 1. 全量 JS 语法校验
for f in apps/shader_deep/docs/prototypes/studio-v2/*.js; do node --check "$f" || exit 1; done

# 2. 离线文档相对链接与 Python 层级依赖检查（必须 0 findings）
cd apps/shader_deep && make repository_check
```

涉及布局、拖拽、连线或 WebGL2 渲染交互改动时，使用应用环境中的 Playwright（`cd apps/shader_deep && uv run --no-sync python ...`）启动本地 HTTP 服务，检查 `1440×900` 与 `≤ 1120px` 半屏视口下控制台零 `pageerror / console.error` 并核验关键交互断言。
