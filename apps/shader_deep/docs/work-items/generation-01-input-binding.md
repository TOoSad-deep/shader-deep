# 01 输入绑定与上下文实施方案

日期: 2026-10-03.

## 状态与目标

状态: 已实现输入准备与上下文, 收口验证见文末记录. 本文只覆盖第一个分支, 未接入报告生成执行.

目标: 将调用方明确选择的五库草图及可选局部备选, 固定为一个新生成任务和可逐轮复用的模型材料. 本阶段交付的准备入口只装配输入与上下文, 不调用模型或浏览器.

共同契约以[生成整体架构](../generation-architecture.md)为准; 五库字段沿用[五库数据设计](../analysis-five-libraries.md). 本文不另建一份执行状态或机制选择模型.

## 分支和依赖

- 计划分支: `TOoSad-deep/repo/generation-input-binding`.
- 前置: 当前五库读取修复和设计文档先独立交付, 从其已合并状态建立本分支.
- 下游: [02 生成执行闭环](generation-02-execution-loop.md)消费本阶段的私有准备结果, 并沿用已经分配的运行目录.
- 开始时核对工作区与 `read_sketch` 的实际行为, 保留其他工作的修改; 不顺带修改分析流程.

## 范围与文件清单

以下路径均相对于 `apps/shader_deep/`, 新路径使用代码标记表示拟新增.

| 文件或入口 | 本分支职责 |
| --- | --- |
| `src/shader_deep/domain/generation.py` | 定义精简 `GenerationBinding` 及纯业务校验 |
| [tasks.py](../../src/shader_deep/domain/tasks.py)、[blackboard.py](../../src/shader_deep/domain/blackboard.py) | 增加可选任务绑定, 沿用现有任务登记与引用校验 |
| `src/shader_deep/infrastructure/storage/generation_inputs.py` | 捕获报告、原图与可选基线, 保存副本并加载固定材料 |
| [report_package.py](../../src/shader_deep/infrastructure/storage/report_package.py)、[artifacts.py](../../src/shader_deep/infrastructure/storage/artifacts.py) | 复用报告读取校验、`read_sketch`、运行目录和快照写入 |
| `src/shader_deep/workflows/generation_from_report.py` | 装配输入、目标、任务和私有 `PreparedGeneration` |
| [context.py](../../src/shader_deep/agents/generation/context.py)、[middleware.py](../../src/shader_deep/agents/generation/middleware.py) | 让请求材料使用固定输入, 保留候选与错误的逐轮刷新 |
| [test_report_package.py](../../tests/unit_tests/infrastructure/test_report_package.py)、[test_context.py](../../tests/unit_tests/agents/test_context.py) | 复用现有报告和上下文夹具, 补充新增行为 |

若准备逻辑需要独立测试文件, 放在现有 `tests/unit_tests/` 的相应职责目录, 不另起测试框架. 本阶段不向公共 API 导出准备类型.

## 关键接口与结果

准备输入包括报告目录、草图 ID、可选备选索引、本次执行要求、可选基线和渲染配置. 单元素任务明确背景语义与输出尺寸; 报告模式默认采用固定原图尺寸, 显式尺寸可覆盖. `region` 继续作为文字范围, 不推导裁剪框.

`TaskRecord.generation_binding` 默认 `None`, 保持旧任务构造方式. 绑定只记录报告快照引用、内容身份、元素与草图 ID、可选备选索引; 有效方案从快照派生. 实施时说明公开记录字段的兼容性扩展, 核对现有调用与序列化.

`PreparedGeneration` 是工作流私有结果, 持有本轮目录、黑板、任务 ID、固定文本与图像材料、配置. 准备阶段分配唯一 `run-*`, 02 在该目录写候选及 `run.json`; 不能在接入执行时再创建第二个运行目录.

内容身份覆盖 manifest、五库正文和原图, 只计算一次并注明范围; 原图 hash 单独保留. 报告副本位于 `inputs/report/`, 可选基线代码与已有预览位于 `inputs/baseline/`. 固定材料在模型启动前加载进内存, 每轮不再回读原始用户路径.

执行方案明确采用 `selected.choices` 与 `selected.composition`, 带上选中备选的条件和理由. 全部公共 gaps 与 open_questions 保持可见, 必要正文按引用补齐. 原始默认方案、未选备选和作为条件依据的机制不自动变成本次采用方案.

目标要求来自调用方, 不从外部报告猜测原始用户要求. 已有目标、任务和候选按原身份保留; 固定文件映射由本轮材料解析, 不通过覆盖旧记录来替换路径.

## 按顺序实施步骤

### 1. 落实任务绑定

在领域层定义绑定记录, 给任务增加默认空绑定, 并将必要校验接入既有登记边界. 领域层不读取文件, 不依赖模型框架.

完成条件: 旧任务仍能按原参数构造和登记; 新任务可序列化其方案来源, 同名草图 ID 由报告身份区分.

### 2. 捕获本轮输入

复用运行目录创建和报告包校验, 保存本轮副本后在副本上解析显式选择. 一次加载固定原图、方案正文以及存在时的基线代码与预览. 重新读取持久副本时沿用相应校验.

完成条件: 本轮材料可以追溯到副本与内容身份; 修改原报告或原基线文件不会改变已经准备好的材料. 缺少草图、有效引用或必需文件时在执行前明确失败.

### 3. 装配目标、任务和准备结果

先确定执行要求、背景、尺寸、目标与基线, 再登记新任务. 使用既有黑板函数接收返回的新状态, 将绑定和固定材料汇入私有准备结果.

完成条件: 调用方可检查任务和待执行材料, 原目标与基线记录保持原身份; 准备过程没有创建模型客户端、渲染线程或浏览器.

### 4. 接入逐轮上下文

让 Context Builder 复用准备结果中的固定要求、原图和方案, 从当前黑板刷新候选与错误. Middleware 继续通过请求级 `override` 注入, 保留有效历史与工具调用配对.

优先用私有装配 helper 保留 `build_generation_context` 的公开签名; 若确需新增材料参数, 仅作带默认值的关键字参数扩展, 在交付说明中明确告知签名变化并核对调用方.

完成条件: 连续两轮请求都含同一固定方案和真实图像内容, 第二轮能看到新增候选; 固定报告不重复累加到持久消息历史. 无绑定任务继续使用现有路径.

### 5. 收口交接说明

说明准备结果如何交给 02, 标明目录、材料与状态各自的归属. 仅更新实际落地部分的维护文档, 不提前宣称报告到生成已经贯通.

完成条件: 02 可以接入已准备目录和材料, 无需再设计一套输入协议; 分支改动与验证记录可单独审查.

## 最小必要验证

优先扩展现有报告与上下文测试, 用少量组合场景保护可观察行为:

| 场景 | 必须观察到的结果 |
| --- | --- |
| 默认草图及一项显式备选 | 实际请求采用正确的 selected 内容, 保留条件、引用正文和公共未知项 |
| 准备后改动原文件, 再装配两轮上下文 | 固定材料不变, 新候选正常进入请求, 历史不累积报告副本 |
| 无效选择或缺失必需输入; 旧任务无绑定 | 前者在准备时失败, 后者保持原有构造和上下文行为 |

复用原报告引用校验与旧任务测试, 不为每个字段新增镜像断言. `partial` 不作为统一拒绝条件, 有效引用与所需材料才是入口检查对象.

实现中先运行改动相关的无网络测试, 分支收口在应用目录执行 `make test`、`make lint`、`make repository_check`. 单纯新增准备与材料装配 helper 无需浏览器; 若实际改动了既有图像反馈链路, 按应用约定运行现有 `make integration_test`. 本阶段不安排真实模型实测或新增集成测试平台.

## 完成与明确不纳入

完成是固定方案已经成为可检查的生成请求材料, 且旧任务兼容. 单方案生成闭环要等 02 完成后才能宣称交付.

不纳入模型执行、工具新增、自动草图选择、ROI 标注、视觉评分、持续文件监控、崩溃恢复和独立状态账本. 保留现有引用规则, 不为简化实施取消正常校验.

## 实施记录

2026-10-03:

- 分支: `TOoSad-deep/repo/generation-input-binding`, 基点 `b81e1c80`. 按本轮用户要求直接从前序提交建分支, 未等待前序合并; 不表示前序已经合并.
- 新增 `GenerationBinding`、输入捕获和私有 `_prepare_generation`. 捕获后登记新目标和任务, 旧黑板记录保持原身份; `run.json` 保存 `phase=prepared` 及基线副本映射. 准备失败清理由本次独占创建的目录.
- 摘要按固定文件顺序对文件名、长度及字节做 SHA256, 覆盖 manifest、五库和原图; README 作为导航随包复制但不计入内容身份. 当前没有持久会话恢复入口, 内存材料不会每轮重新做摘要或读取原文件.
- 方案只采用有效 `selected`, 保留已选备选条件与公共问题正文. 原图和可选基线在捕获时加载; 当前候选与结果在请求前刷新. 基线副本映射保存在 `run.json.inputs.baseline`, 未覆盖源候选路径.
- 兼容变化: `TaskRecord` 增加默认空的 `generation_binding`; `GenerationContextMiddleware` 增加关键字参数 `inputs=None`. 公开 `build_generation_context` 和旧生成函数签名保持不变. 已绑定报告的任务须经私有 `_build_generation_context(..., inputs=prepared.inputs)` 装配, 直接调用旧入口会报缺少准备材料.
- 参数取舍: 不传 `options` 时使用原图尺寸; 显式传入的 `GenerationOptions` 是完整渲染配置, 包括其宽高. 02 增加 CLI 时按“未指定尺寸则使用原图”构造该配置, 不能先把旧 CLI 的 512 默认值写入报告模式.
- 02 交接: 复用 `prepared.run_dir`、`state`、`task_id`、`inputs`、`options` 和 `asset_root`; RenderSession 后续保存快照时保留固定输入映射, 不新建第二个目录. 本阶段未修改 Agent 循环、工具或渲染器, 未导出报告生成 API/CLI.
- 兼容修复: 首轮完整检查发现旧回放 `TypeAdapter(TaskRecord)` 缺少新增字段的类型命名空间, 已在 `workflows/replay.py` 补齐 `GenerationBinding`; 19 项相关回放测试通过. 独立复审发现嵌套草图引用正文缺失, 已补至引用闭包收敛, 并复核有效选择不受参考草图影响.
- 验证代码状态: 基点 `b81e1c80` 加本分支阶段 01 工作区改动. 在应用目录设置 `UV_CACHE_DIR=/private/tmp/shader-deep-uv-cache` 后运行 `make check`: 524 项单元测试、Ruff、格式、ty 全通过, repository check 为 0 findings. 最终日志: `/private/tmp/shader-deep-generation-input-binding-check-final.log`; 首次失败日志保留在同前缀 `-check.log`.
- 图像反馈回归: `make integration_test` 在受限环境因浏览器初始化 `kill EPERM/SIGABRT` 停止; 获准切换宿主执行环境后, 相同命令的最小浏览器检查与 13 项集成测试通过, 保留 Chromium 自身沙箱. 日志分别为 `/private/tmp/shader-deep-generation-input-binding-integration.log` 和同前缀 `-integration-unsandboxed.log`. 集成测试使用模拟模型.
- 两个实施 subagent 分别负责绑定/捕获与上下文, root 完成准备工作流和交接测试, 独立只读复审已通过. 本记录保留实施与验证证据, 提交及远端交付状态以 Git 记录为准.
- 未覆盖: 真实模型、报告到生成执行、主动受阻工具和视觉验收属于后续 02.

## 旧版流程与分支

2026-10 的设计以完整五库报告作为生成源。下表和流程图记录当时的交付范围。现行整图流程见[生成架构](../generation-architecture.md#整体流程与职责)。

| 能力阶段 | 实施分支 | 方案文档 | 交付能力 |
| --- | --- | --- | --- |
| 一 单方案闭环 | `TOoSad-deep/repo/generation-input-binding` | [01 输入绑定与上下文](generation-01-input-binding.md) | 固定方案可成为完整生成请求, 暂不调用模型 |
| 一 单方案闭环 | `TOoSad-deep/repo/generation-execution-loop` | [02 生成执行闭环](generation-02-execution-loop.md) | 报告到 GLSL、预览及可解释结束 |
| 二 方案比较 | `TOoSad-deep/repo/generation-plan-comparison` | [03 多方案比较](generation-03-plan-comparison.md) | 相同输入条件下比较独立试验 |
| 三 整图组合 | `TOoSad-deep/repo/generation-scene-composition` | [04 多元素整图组合](generation-04-scene-composition.md) | 将选定元素方案合成为整图候选 |

```mermaid
flowchart TD
    A[现有分析流程] --> B[五库报告包]
    B --> C[执行准备 捕获输入并解析显式选择]
    U[用户执行要求 可选基线 渲染条件] --> C
    C --> D[固定任务与请求材料]
    D --> E[生成 Agent]
    E --> F[受限工具与 RenderSession]
    F --> G[真实 WebGL2 渲染]
    G --> H[代码 PNG 或错误记录]
    H --> I[下一次请求装配]
    D --> I
    I --> E
    F --> J[选中候选或结束原因]
    J --> K[代码 预览 来源 自检与未完成项]
    K -.-> L[后续方案比较与整图组合]
```
