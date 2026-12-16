# 第三轮路线 A 复审修复记录

2026-12-15　[原设计](architecture-round3-correctness-20261214.md) · [首次实施](architecture-round3-implementation-20261215.md) · [评测协议](../round3-evaluation.md)

本次处理首次实施后复审发现的 R01–R10。A01–A15 仍沿用原设计的验收编号。未启动路线 B、真实模型实验、保留题和自动放行。未改写用户历史运行。

## 改动和复测入口

| 复审项 | 原反例与处理 | 回归 |
|---|---|---|
| R01 · P0 | 有无硬锁均保存已评整图，直至新整图正式交回门禁。规划、观察、试画和晋升、换帧、对照选稿及重试归因中断后可显式返回。原件和标准重核，保留实际消耗与未知预留 | [上游故障](../../tests/unit_tests/workflows/test_upstream_recovery.py)、[扩展中断](../../tests/unit_tests/workflows/test_exploration_interruptions.py)、[工作台进程锁](../../tests/unit_tests/workflows/test_interrupted_restore.py) |
| R02 · P0 | 有效回执仍须与派发前固定的参考、帧、操作、观察、规划、选择和标准一致。捕获后重建生效正文，并将正文摘要独立绑定到黑板任务，防止后续串换。双方案逐侧核对 | [交接与恢复](../../tests/unit_tests/workflows/test_generation_handoff.py)、[错图及同包替换](../../tests/unit_tests/agents/test_generation_capture.py) |
| R03 · P1 | 两道门禁的写入都绑定原版本及运行名。重复操作可查当时回执，不能领取后续待办。未结算的同帧生成不能直接接受或覆盖。归档后仍可识别原决定 | [各入口及重放](../../tests/unit_tests/workflows/test_gate_authority.py) |
| R04 · P1 | 从实际任务复核装配图文，核对模型输入与 SDK 发送前的关键正文、图像顺序和角色。撤掉图、代码、参数或比较内容会阻止相应操作 | [请求证据](../../tests/unit_tests/infrastructure/test_model_evidence.py)、[双路径继承](../../tests/unit_tests/agents/test_revision_inheritance.py)、[视觉记忆回看](../../tests/unit_tests/agents/test_generation_memory.py) |
| R05 · P1 | 主链按两份正式报告、请求证据与原图比较单独结算。关闭旁路也不能把缺证或缺陷换项计成解决或失败。争议和复核相当保留中性结果 | [结算与重评](../../tests/unit_tests/workflows/test_revision_settlement.py) |
| R06 · P1 | 跨选择复用纯色片段需要两端独立求值依据，绑定各自合成上下文。无依据或旧指纹只能留在原包原选择。声明不能证明画面语义 | [复用正反例](../../tests/unit_tests/workflows/test_upstream_review_criteria.py)、[规划回执](../../src/shader_deep/infrastructure/storage/planning_draft.py) |
| R07 · P1 | 按零容差锁逐通道计算区域并集。先确认 Alpha，再判断三个可见颜色通道。不同 L 仍逐个复核原图和比较方式。保留未锁区域和结构等价操作 | [联合覆盖](../../tests/unit_tests/workflows/test_lock_coverage.py) |
| R08 · P1 | 同一 PNG 的单边胜负或相互矛盾的必要项判断标为争议。有效平局继续计入，配对平局数与题级平局数分列 | [评测反例](../../tests/unit_tests/test_round3_evaluation.py) |
| R09 · P2 | 单会话模型与试改上限、全局额度耗尽、技术中断、主动保留分别保留真实原因，不能根据全局余额猜测 | [停因与预算](../../tests/unit_tests/workflows/test_revision_settlement.py) |
| R10 · P2 | 自主、人工指定、试画与直接整图最多报告 reached_only。分开统计到达、完成、独立确认的停因和有效提名 | [到达分母](../../scripts/round3_evaluation.py) |

## 复核中追加的检查

第一轮修复覆盖了原报告中的故障。另一轮检查进一步在提交前、预留后和交接后注入异常，发现同一问题还有其他入口。这些异常都在临时目录模拟，没有证据表明历史用户任务曾走到错误交付。

- 无锁起点经局部试画、重规划后局部晋升、换帧评审、选择对照稿后归因或单独重试归因时，原来仍可能失去验收入口。五组用例的 14 条路径在补修前均失败，补修后均通过。显式返回保留已扣额度，不会重发结果未知的请求。重新提交原决定、放弃探索和接受原稿有独立的操作语义。
- 同帧修订已登记、尚未预留请求时模拟中断。即使没有 inflight，未结算的生成也不能通过新决定直接交付或覆盖。归档终态也可按原始 B 门禁 JSON 重放，不能混入其他门禁的条件。
- 以真实生成入口、离线模型和渲染替身，分别在捕获返回后替换参考 URL、调换同包备选、移除请求图片。普通和记忆模式的 6 个故障样本均未发送 HTTP、登记候选、送评或交付。两个未注入故障的对照完成交付。第二次只撤候选预览时，已发生一次请求，下一次发送被拒绝。
- 在捕获复核之后、会话接收材料之前再替换正文，补修前仍能错用备选。新任务登记独立的正文 SHA256，普通和记忆两条路径均在渲染和请求前拒绝。打包结果已再次检查。

## 用户可见变化

1. 工作台从当前视图带上身份。手写的门禁决定需要原 `run_id` 和 `expected_revision`，涉及具体稿件时还需相应候选 ID。CLI 的 `retry-criteria` 要求这两项，手工自主控制命令要求原版本。旧文件可先用 `preview-decision` 查阅。
2. Python 仍返回当前 `WorkflowState`，用 `workflow_decision_receipt(state, decision)` 读取原结果。CLI 写操作与 Studio 单列 `decision_receipt`，旧记录没有的结果保持未知。工作台中断恢复说明见[门禁文档](../../src/shader_deep/workflows/optimization_workflow/README.md#快照版本与恢复)。
3. `GenerationOptions.handoffs`、`verify_handoff(..., expected=...)` 等新增参数都有默认值。新任务和视觉记忆记录 `scheme_sha256`。规划可选 `solid_isolation`，从草稿回执复制系统计算的上下文摘要。旧规划可读，缺依据时会减少跨方案复用。
4. 到达组的 `reached` 从单个数量改为逐阶段的分子、分母、比率。读取方应识别 `reached_only`。相同 PNG 的单边胜出只记争议，重新编码后的近重复图片仍需独立判断。

## 历史证据与结论范围

[六份只读记录及复算明细](evidence/round3-a-fixes-20261215/historical.json)记录各自原始快照摘要，读取前后保持一致。用旧 PNG 和正式报告分别调用新版像素核验、逐成员比较及目标结算，没有补写旧的来源回执。

| 案例 | 与直接父稿比较 | 与本轮起点比较 | 结果 |
|---|---:|---:|---|
| 三朵云 c003 | 1,468 像素 | 5,440 像素 | 目标并集 5,206，框外 234。三个硬锁通过。旧框不足以判定视觉改善 |
| 四球 c003 | 868 像素 | 16,292 像素 | 黄球窗口零变化却改判，保留 disputed。两条 F51 同窗均为 15,011 像素，因缺陷描述无法对齐，均结算为 unknown，不累计失败 |

评测器的合成反例中，36 个相同 PNG 的单边胜负成为 36 个争议和 0 个可裁配对。另一个反例的 36 次运行全部失败，只有 1 次到达修订，结果只展示到达 1/36、完成 0/36。两者均不证明真实模型收益。

## 最终验证

已核对[版本和日志索引](evidence/round3-a-fixes-20261215/index.json)。应用源码树 SHA256 为 `c465a5f8aa82164ed65aa7acc509b15499c05293b4a66e10f982138c4d73d159`，评测器及依赖锁另行记录。索引还列出重点测试模块的文件摘要。

| 检查 | 结果 |
|---|---|
| [make check](evidence/round3-a-fixes-20261215/check.txt) | 1,036 项单测通过，Ruff、格式、应用源码及脚本 ty 通过，仓库检查 0 项问题。输出中的打包拒绝来自负例 |
| [make integration_test](evidence/round3-a-fixes-20261215/integration.txt) | 浏览器启动预检通过，整套 109 项通过。使用真实浏览器、WebGL2 和离线模型替身 |
| [复审重点复跑](evidence/round3-a-fixes-20261215/focused.txt) | 13 个模块 121 项，均在上述单测内。与首次实施记录的抽样清单不同 |
| 离线构建及安装包检查 | 从本地缓存构建 wheel，核对 253 份包内文件与源码一致。验证资源、导入隔离、公开 API、6 个命令入口、8 个 CLI 模块、旧档迁移和带回执归档 |
| 锁区交叉检查 | 固定随机种子 9907，2,000 组窗口与通道组合逐像素对照，254 组全锁、1,746 组存在可编辑空间，分类全部一致 |

程序可核验的最远边界是本地模型接口、缓存查询前的输入，或原生 SDK 发送前的实际材料。网络服务是否完整处理、模型是否正确理解、画面是否改善，仍需另外验证。仓库配置的 ty 检查范围是应用源码和脚本，额外抽查部分存量测试文件仍有类型诊断。本次没有签发独立上线凭据，也没有切换运行策略或迁移旧运行。
