# 模型适配

## 职责

从用户配置创建模型客户端, 编码真实图像, 解析阶段输出预算, 适配 OpenRouter 及检查完整工具响应. 角色装配和框架中间件在[分析角色](../../agents/analysis/README.md), 业务提交由工作流与领域层负责.

## 阅读入口

1. [client.py](client.py) 的 `build_model`: 整组选用模型、地址与凭据, 仅创建客户端.
2. [options.py](options.py) 的 `resolve_role_options`: 把公开运行选项解析为最小传输配置.
3. [transport.py](transport.py) 的 `configure_analysis_model` / `validate_analysis_message`: 分析客户端配置及执行工具前的原文校验.
4. [openrouter.py](openrouter.py) 处理网关 Schema、推理块与结束帧; [messages.py](messages.py) 编码图片与多模态消息.
5. [usage.py](usage.py) 汇总观察、规划、生成与评审回调收到的实际用量; 无回执时保留未知。运行预算的预留和结算由 [budget.py](budget.py) 管理。

## 输入、输出与状态

输入为环境变量、已校验的阶段选项和框架消息. 输出为客户端、请求载荷或通过严格校验的消息; 服务密钥不进入业务记录.

每次流式请求独立持有 `ReasoningBuffer` 和 `StreamTerminal`. 客户端连接可以共享, 这里不持有任务槽位、报告版本或模型会话历史. 同步配置保留调用方已有连接, 不在某个子任务结束时关闭其他角色仍使用的连接.

## 常见改动

| 需求 | 修改入口 |
| --- | --- |
| 调整服务配置选择 | `client.py`; 三组环境变量始终整组选用 |
| 调整输出预算优先级 | `options.py`; 显式来源由[工作流配置](../../workflows/configuration.py)记录 |
| 处理提供方 Schema 或推理协议差异 | `openrouter.py` 与 `AnalysisChatOpenAI` 的请求/响应适配 |
| 处理截断、歧义 JSON 或流式结束 | `validate_analysis_message`、`decode_object`、`StreamTerminal` |
| 修改瞬断重试或图调用上限 | 角色图的 `ModelRetryMiddleware`、标准草拟与诊断所用的 `invoke_with_transport_retry` |

## 关键约定

- 配置优先级为 `OPENROUTER_*` → `DS_MICU_*` → `MICU_*`. 首个任一项非空的组必须完整, 不跨组借用地址或凭据; `.env` 由启动命令加载.
- 输出预算依次采用阶段 CLI、通用 CLI、显式阶段值、通用值. YAML/CLI 来源必须随原值核对, 不能让过期标签改变覆盖顺序.
- 分析客户端关闭 SDK 内部重试，由角色中间件处理有限请求重试。整体工作流关闭底层 SDK 隐式重试，生成经由角色中间件重试，标准草拟和诊断经由 `invoke_with_transport_retry` 退避重试。每次实际请求由 [budget.py](budget.py) 独立预留和结算 token，同一轮传输重试只计一次逻辑调用。独立生成沿用 SDK 的重试策略。
- 工作流默认单次输出上限取角色原默认值和本题初始输出总额度三分之一的较小值，最低 1 token。题目初始有 100,000 token 时，新账本能在两次默认请求均无回执后再分配一次 33,333 token。显式角色或客户端配置继续使用其原值，发送前仍受当时的输出余额和部署的上下文硬上界限制。独立角色不使用工作流分配规则。
- 并行请求因在途预留暂时缺少额度时，等活跃请求结束后再检查余额。账本在发送前把请求序号、所属阶段、输出和总量预留写为 `pending`。完整回执会结算真实用量并移除该条待确认记录。缺少回执、无效回执、主动关流、取消或请求异常会保留全部预留，写为 `unconfirmed` 并记录原因。异常仅保留有界的错误类型链。阶段结束时仍在途的请求以 `stage_closed` 保留预留，后续清理不会改写新阶段余额。进程直接退出时可核对最后的 `pending` 记录。历史快照的无回执总数继续可读，缺少逐条记录的历史请求保持未知。
- 保存原始工具参数, 拒绝截断、重复键、缺少正常结束标记或身份歧义。完整响应先校验结束标记; 若标记为 stop/tool_calls 而工具参数 JSON 非法, 记录角色、工具名、实际标记和行列号, 不记录参数正文. 流式解析器补出的 JSON 不能直接成为可执行参数.
- 评审角色向 OpenRouter 显式绑定严格工具, 适配层移除严格 schema 的默认值注解.
- OpenRouter 的普通和预算客户端统一移除外发字符串 Schema 的非空白查找正则 `\S`，保留长度、ID 正则和本地校验。各工具沿用调用方绑定的 strict 设置，使用分析传输适配的角色继续启用原有的严格工具策略。推理块保留原消息归属和稳定元数据。
- data URL 提供真实图片字节, 路径或 JSON 中的图像说明不能代替多模态内容块.

## 验证入口

[配置](../../../../tests/unit_tests/infrastructure/test_config.py)、[阶段预算](../../../../tests/unit_tests/workflows/test_phase_configuration.py)、[原始响应](../../../../tests/unit_tests/infrastructure/test_native_transport.py)、[OpenRouter](../../../../tests/unit_tests/infrastructure/test_openrouter_transport.py). 普通检查使用无网络夹具; 真实服务验证需单独限定范围. 命令与文档维护见[开发指南](../../../../docs/development.md)和[同步约定](../../../../AGENTS.md#文档同步).

OpenRouter 的 GLM-5.3-Flash 同时使用推理与工具。应用默认将这款模型的推理强度设为 `low`，可用 `OPENROUTER_REASONING_EFFORT` 显式覆盖。模型支持的强度与默认值来自[模型目录](https://openrouter.ai/api/v1/models)。
