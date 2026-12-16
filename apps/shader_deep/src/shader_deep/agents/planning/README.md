# 全图规划角色

[native.py](native.py) 的 build_planning_agent 装配一个原生 Deep Agents 角色。输入固定为原图、完整 E/F/R、用户要求、观察问题与 gaps，以及实际生成约束。

工具为 save_planning_draft、read_file、edit_file、finish_planning 和 stop_planning。模型首次保存 M/S 草稿，随后只编辑 /draft/planning.json。可见工具和执行白名单由角色及[共享草稿运行辅助](../draft_runtime.py)同时约束。

`stop_planning` 可附带阻断性 `observation_revision_request`，引用固定观察版本中待核查的条目及原图区域。`S.risk_probes` 描述需要人工判断的局部试验范围和上下文。模型交付这两项后，执行试验及复核由调用方调度。

[scene-planner/SKILL.md](../../resources/skills/scene-planner/SKILL.md) 直接进入专用角色 system prompt。复杂方法拆合、备选迁移和条件缺口通过条件参考读取。只读观察与约束也预置在 /inputs/ 虚拟文件中。

启用 `SHADER_DEEP_TEMPLATE_REUSE_PILOT=1` 时，角色同时加载[试点规则](../../resources/skills/scene-planner/template-reuse-pilot.md)，逐组选择完整共享、部分共享或独立绘制。`default` 记录 F/R 到 M 的选择，生效 `composition` 交代实例差异、层间合成与单 Pass 底层来源。运行记录保留实际规则文本与各文件的哈希。

每次实际主请求注入固定材料与原图，持久消息和摘要由 SDK 管理。草稿回读版本的完整正文实际进入后续请求后，工作流才允许接受。状态与发布见[规划工作流](../../workflows/planning/README.md)。

运行记录保存实际模型标识、请求生效的推理等级、资源哈希、调用计数和读取结果。推理配置未指定时记录空值。

最新草稿已完整回读且业务诊断归零后，模型若仅用普通文字收尾，原生图会在剩余调用额度内提醒一次，要求显式提交或说明停止原因。正式发布仍需模型调用 `finish_planning` 并通过接受时的校验。

备选改写合成正文时在 `dependencies` 记录求值层序、取样阶段与依据。规则及旧包处理见[合成依赖确认](../../workflows/planning/README.md#合成依赖确认)。

仅在确认局部特征不依赖其他层、且需要跨选择复用纯色试画时，规划角色才填写 `solid_isolation`。保存或编辑草稿后，按本次选择从工具回执 `validation.solid_contexts` 复制 `context_sha256`，再逐项填写局部输入与依据。详见[纯色试画的独立依据](../../workflows/planning/README.md#纯色试画的独立依据)。
