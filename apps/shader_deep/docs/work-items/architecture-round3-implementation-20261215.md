# 第三轮路线 A 实施记录

2026-12-15　对应[正确性修复第 2 稿](architecture-round3-correctness-20261214.md)和[验收设计](architecture-round3-validation-20261214.md)。实施范围限于 A。B 的几何证明、受控视觉干预与经验策略不在本轮。

> 本文保留首次实施时的证据。后续独立复审发现了额外失败路径，处置及复测见[路线 A 复审修复记录](architecture-round3-review-fixes-20261215.md)。

## 行为变化

- 先核对用户确认的原运行、版本、操作和候选，再核查当前材料、锁和权限。历史评审可以继续用作比较依据，旧稿能否被采用单独判断。
- 一次人工修订只批准一个已评起点 B。P 是实际父稿，C 是所选稿，L 是各区域原先锁定的稿件。程序分别展示上一步、整轮和锁区变化。独立评审可能把未变区域改判，系统保留原报告和争议。
- 修改目标按冻结检查区分。模型清空待办不能清除程序仍未核实的要求。非全幅窗口保守标记为部分覆盖。缺少参数归属、软保护或明确的锚点许可时，数值搜索受限。
- 旧快照默认只读。升级及异常恢复见[工作流说明](../../src/shader_deep/workflows/optimization_workflow/README.md#快照版本与恢复)。本轮未迁移任何用户运行。

## 逐项实施与复核入口

下表是本轮改动和回归的定位表。每一行对应 `round3/A` 的一个验收编号，保留原设计中的证据分级。旧运行的离线重算、替身执行和真实模型新运行分别对待。

| 编号 | 已接入路径与关键变化 | 回归入口与判据 |
|---|---|---|
| A01 | [范围保护](../../src/shader_deep/workflows/optimization_workflow/protection.py)与[排序](../../src/shader_deep/workflows/optimization_workflow/candidates.py)分开管理可信历史、合法候选和动作 | [范围回归](../../tests/unit_tests/workflows/test_scope_protection.py)覆盖旧稿越锁、仍可使用旧报告、重规划失败、跨帧重绑和切回旧图。已锁目标无法映射到局部试验时暂停 |
| A02 | [决定校验](../../src/shader_deep/workflows/optimization_workflow/decisions.py)绑定原始版本、对象及完整负载。网页按编辑后的标准重新预览范围 | [授权回归](../../tests/unit_tests/workflows/test_gate_authority.py)覆盖缺字段、过期、并发改锁和重复提交。[浏览器回归](../../tests/integration_tests/test_studio_live_history.py)核对实际发出的确认决定 |
| A03 | [主流程](../../src/shader_deep/workflows/optimization_workflow/entry.py)在人工修订后不再自动开启下一次数值修订。主动保留和处理失败分别记录 | [原有参数化瓶颈用例](../../tests/unit_tests/workflows/test_optimization_workflow.py)原先要求三次数值调用，现在只允许首轮一次，并核对两个独立批准起点。保留已发布报告恢复和零预算验收用例 |
| A04 | [规划表达](../../src/shader_deep/domain/scene_planning.py)追溯方法与成员。[生成输入](../../src/shader_deep/infrastructure/storage/generation_planning_inputs.py)记录实际所选稿，区分声明与证据 | [实现证据](../../tests/unit_tests/agents/test_composition_evidence.py)验证共享方法后几何仍可未知，统计不自动归给某个成员 |
| A05 | [局部依赖](../../src/shader_deep/domain/local_probe.py)与生效方案绑定。旧替换缺少合成依据时先确认，普通独立片段保留可复用路径 | [上游回归](../../tests/unit_tests/workflows/test_upstream_review_criteria.py)及 A04 用例验证取样依赖、层序、备选缺口和旧片段 |
| A06 | [诊断索引](../../src/shader_deep/workflows/diagnosis.py)向真实请求装配冻结键和参数证据。[结算](../../src/shader_deep/workflows/optimization_workflow/revision_state.py)区分起点、结果、失效原因及分支 | [目标与结算](../../tests/unit_tests/workflows/test_round3_targets.py)覆盖同一 F 的不同要求、指定轻微项、空结果及重复结算 |
| A07 | [选稿对照](../../src/shader_deep/agents/generation/comparison.py)与[中间件](../../src/shader_deep/agents/generation/middleware.py)只在本次选择请求通过时承认相应图像 | [请求回归](../../tests/unit_tests/agents/test_revision_tools.py)覆盖普通与视觉记忆、旧 C 回看、同批读后立刻选、无剩余额度 |
| A08 | [像素核验](../../src/shader_deep/imaging/visual_revision.py)按原图计算变化和窗口并集，区分待核实与仍可行动的要求 | [像素回归](../../tests/unit_tests/test_visual_revision_pixels.py)和 A07 回归验证零变化、部分进展、未知覆盖及锁定目标。未测属性不能自动记作改善 |
| A09 | [逐项比较](../../src/shader_deep/workflows/optimization_workflow/visual_decision.py)复测保护成员，保留原报告、争议和独立历史损失 | [比较回归](../../tests/unit_tests/workflows/test_visual_decision.py)验证冻结键相同但缺陷不同、零变化改判、匿名复核和历史保护。程序无法证明自然语言要求已全部拆开 |
| A10 | [旁路归档](../../src/shader_deep/workflows/optimization_workflow/observe.py)独立写入对照，不触发盲评。未启用旁路和旁路失败都不占用行动预算 | A09 回归核对主状态、诊断材料、次数和停因。向人展示过的对照不作为未揭示组 |
| A11 | [结构目的](../../src/shader_deep/domain/revision_structure.py)提前核对参数模式、源码和起点。声明错误而无法局部修正时允许在原预算内重写 | A07 回归与[继承测试](../../tests/unit_tests/agents/test_revision_inheritance.py)验证已有同名参数、无效范围、不可行输入及补救路径 |
| A12 | [优化准入](../../src/shader_deep/optimization/revision_scope.py)核对参数、原目标、依赖范围、锚点和保护。默认不继承全部统计锚点 | A06 和 A11 回归覆盖锚点反转、统计原件及显式空集。[真实渲染](../../tests/integration_tests/test_optimization_workflow.py)分开测有绑定的优化、缺绑定和缺保护时暂停 |
| A13 | [封存](../../src/shader_deep/infrastructure/storage/revision_receipt.py)、[数值输出](../../src/shader_deep/workflows/numeric_revision.py)、[工作流核验](../../src/shader_deep/workflows/optimization_workflow/receipts.py)核对真实 P、外部 B、原 L、胜者、拐点和评分 | [交接回归](../../tests/unit_tests/workflows/test_revision_receipt.py)覆盖无摘要首稿、替换同图源码、改实参、改分及主动解除保护后旧证据损坏。独立改尺寸可封存来源，但不据此签发同帧变化 |
| A14 | [请求证据](../../src/shader_deep/infrastructure/llm/evidence.py)分别记录装配、客户端发送尝试、响应状态、工具与结算 | [离线拦截](../../tests/unit_tests/infrastructure/test_model_evidence.py)覆盖撤图、缓存、注入、断流、裁片和无效选稿。无法证实网关处理、真实账单或模型理解 |
| A15 | [离线验收器](../../scripts/round3_evaluation.py)按登记组、独立题源、原件与费用分别判断，旧算法只供诊断 | [统计回归](../../tests/unit_tests/test_round3_evaluation.py)拒绝 11/12 题双侧无结果等反例。仅登记执行组不会追加生成和自主名额。见[签收条件](../round3-evaluation.md) |

## 旧制品交叉验证

使用原目录的 `workflow.json`、VISTA 历史、参考图、实际 PNG 和已发布报告。新程序打开六份 v1 记录，均为只读，未改变快照字节。12 月 11 日的云球各为版本 209。12 月 10 日两卡片题为版本 105 和 70。12 月 14 日四球为版本 53，云为版本 33。

| 历史记录 | C 对 P | C 对 B | 目标并集与框外 | 可得结论 |
|---|---:|---:|---|---|
| 云 `run-zaddwcdp`，旧 B 为 `run-5rp2kpfp-c004`，比较 `run-k5hrq4b0` 的 c002 与 c003 | 1,468 | 5,440 | 5,206 与 234 | 3 个硬锁通过。旧框不足以证明属性改善。实际选择保留 B，c003 仅是试稿 |
| 球 `run-60becmp7`，旧 B 为 `run-tl_vh2ko-c006`，比较 `run-vimt2qxa` 的 c002 与 c003 | 868 | 16,292 | 15,011 与 1,281 | 1 个硬锁通过。两条 F51 共享窗口，不能把 15,011 算两次，也不能用改折射证明开孔移位 |

- 两份四球报告 `run-uut5ip7p`、`run-f59ofstl` 的黄球 E2 局部变化为零，改判归入争议。两条 F51 的缺陷描述未能一一对齐，比较保持未知。云的 F7 仍可显式定位，旧报告原先没有将它列为重大问题。
- 三卡的 `run-73e2zryl` 有 2 项定位、4 项数值测量。磨砂双卡的 `run-7dq0ccvc` 默认和备选均选 F12 → M5，替换中的取样依据仍须确认。离线模拟确认后保留 F3/R4 缺口。没有新画面或盲评结果。
- 旧记录没有新版源头摘要，以上是按旧材料做的再测量，不能倒推当年模型确实看到了新提示。原图对照见[云球历史](evidence/visual-revision-live-20261214/index.html)和[母版试点](scene-template-reuse-pilot-20261210.md)。

## 本轮验证与剩余风险

应用源码树摘要为 `73040eb2df10cd78c2ae33f779247cb2e71e95351e8cfe6d1b89c3cac10a424a`。计算范围为应用 `src/`，排除字节码缓存，包含工作区未提交修改。评测器、依赖锁和日志另有摘要，见[验证索引](evidence/round3-a-20261215/index.json)。

| 实际执行 | 结果 |
|---|---|
| [make check](evidence/round3-a-20261215/check.txt) | 968 项单测通过，仓库检查 0 项问题，Ruff 规则、格式与 ty 通过。日志中两处打包拒绝来自负例 |
| [make integration_test](evidence/round3-a-20261215/integration.txt) | 先通过浏览器启动检查，随后 108 项集成测试通过。真实浏览器、WebGL2 和本地服务配合模拟模型。启动检查不重复计入总数 |
| [重点用例逐项输出](evidence/round3-a-20261215/focused.txt) | 从单测另取 121 项复跑，全部通过。与 968 项存在包含关系 |
| 历史输入 | 只读打开 6 个运行。两组云球原件重新计算，两个卡片题核对旧观察、规划和依赖。没有发起真实模型推理 |

五项抽查的分母按[重点测试日志](evidence/round3-a-20261215/focused.txt)行号计算，每个测试方法计一次，允许同一测试覆盖多条规则。选例用于定位回归，未作独立预登记。分子是这些测试中未通过的个数，不能推算生产事故率。

| 抽查规则 | 失败数 / 测试方法数 | 行号 |
|---|---|---|
| 现行硬锁 | 0 / 5 | 3、4、9、27、67 |
| 改锁授权 | 0 / 7 | 1、5、7、10、14、29、83 |
| 保留可恢复起点 | 0 / 8 | 2、6、8、30、31、32、33、103 |
| 无变化不得记功 | 0 / 3 | 28、74、100 |
| 身份冲突 | 0 / 16 | 11–13、17、21、24、81、85、86、98、103–105、107–109 |

### 实施期间修正的反例

- 原参数化工作流允许在两次人工修订后各追加一次调参。改为只允许首轮自动调参。无归属参数与缺少保护的全局项分别触发暂停。独立正例验证绑定完整后真实优化仍可选出改进稿。
- 已锁旧稿重规划失败一度失去门禁入口。提前保存恢复点，失败和主动放弃均可回原稿。换帧后同步更新实际时刻。网页编辑标准后，先预览新范围再确认。
- 仅凭登记时读取磁盘，可能错过选稿至登记间的替换。现核对外部父稿、最初锁图及数值优化原始值和诊断。独立生成的改尺寸首稿只封存来源，保留同帧比较不可用的事实。
- 真实统计锚点的区域是数据类，不能调用模型对象的导出方法。已改为比对四边坐标，回归覆盖同名锚点换图及缩窄区域。

### 未签收范围

本次完成代码、离线和本地浏览器验证。独立复审者尚未签发工程放行凭据。没有运行付费模型、保留题或路线 B 消融。真实模型是否会使用新信息、视觉收益和成本变化都待验证。旧目录整体连同指针一起回退无法靠该目录自证。保留原件且停止续写是缺证时的处置方式。软保护的最大漂移上界可能拦下能抵消历史偏差的修改。未能关联的复合视觉要求仍需人工判断。
