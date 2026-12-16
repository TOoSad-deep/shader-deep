# 单个全图规划工作流

[entry.py](entry.py) 的 `run_planning` 接收 `scene_observations_v1` 包、本次要求和可选运行设置。准备阶段校验并捕获同一次读取的观察正文、元数据与原图，创建原生规划会话并发布 `scene_planning_v1`。Python 可传入完整的 `GenerationOptions`，CLI 只传显式的渲染覆盖项。省略的宽高使用捕获原图的实际尺寸，省略的时刻为 0。

[session.py](session.py) 管理草稿版本、主模型调用预算、最新完整已见回执、接受快照和终态。模型历史、摘要及会话内文件由 SDK 管理。

固定请求与最终 execution 的 `draft_diagnostics` 保留最新草稿的 M/S 业务问题总数与最多四类代表路径。首次保存前为空，问题数归零后仍需通过完整回读与正式提交。

finish_planning 只接受已完整回读且正式领域校验合法的最新草稿。accepted 状态在结果快照写入成功后登记。预算耗尽、主动停止和模型普通文字结束会保留草稿与原因。

至少一套 S 没有上游必要观察缺口与本方案 gaps 时，正式发布为 completed。其余合法接受规划为 partial。正式包发布失败时公开结果为 failed，已有接受正文继续保留。

运行目录保存 inputs、draft、results、report、manifest.json 和 result.json。新正式包由[规划包存储](../../infrastructure/storage/planning_package.py)发布与读取。字段和语义见[业务设计稿](../../../../docs/work-items/five-library-planning-contract-20261111.md)。

主流程记录正式发布时的完整观察和规划摘要。草拟标准、确认方案、生成、对照与恢复旧候选会核对适用的已登记版本。即使用户要求、原图与 S 编号都相同，用别的 M/S 正文替换同一路径也会导致新运行拒绝继续。旧记录可以省略这些摘要，按其既有输入约定读取。

[级联范围](cascade.py) 从新旧观察中的归属、参与关系与锚点内容计算受影响目标。工作流记录计算时的完整观察身份，恢复计划或复用旧稿前均检查该身份。传入 `revision` 时预填旧稿，接受时保护其他目标使用的机制、默认和备选中的选择、缺口与局部试验。移除只涉及受影响目标的备选时，其余备选可顺延。原图变化影响整图。全图组合说明按新观察与实际机制选择重新校验。

规划暴露可选 `observation_revision_request`，同时将其保存到终态诊断中。传入 `revision_feedback` 可在新运行中提供前一次方法或局部试验的证据，用户要求仍由原参数传递。

[review_criteria.py](review_criteria.py) 只用固定参考 PNG、观察、上下文和要求生成整图标准草案。模型须填写六个具名维度。每个维度提交至少一条带来源的检查，或说明该维度不适用的具体原因。每条检查可附原图矩形和已有容差，程序将其编译为同一份整图标准。观察修订时从已有草案或人工冻结的标准中，仅替换受变更来源影响的检查。门禁确认后冻结 V2 标准。局部试验从冻结标准按来源派生对应必查项，并通过 [LocalProbeBinding](../../domain/local_probe.py) 固定生效方案、机制、上下文、原图坐标与预算。

新工作流以 `member_checks=True` 整理可独立判断的成员要求。每个成员的每项表现单列检查，可共用相同的 F 或 R 来源。模型提交的 `member_id` 须对应来源元素、特征的所属元素或关系参与者。整组要求及不能确定的成员填空。程序将其保存在同维度与 `required_checks` 一一对应的 `member_ids` 中，沿用 V2 逐项答题、覆盖预检和缺证合同。旧版逐维草案可直接读取，独立调用默认使用原工具格式。冻结后如何复测见[评审工作流](../review/README.md)。

`run_planning_generation_comparison` 并行执行两项不同的方案选择。两项共用固定包身份和渲染配置，可附同一份冻结标准和支持并行调用的生成模型。整图对照可复用与两项方案均兼容的已验证片段，局部对照在固定上下文中只替换方案和对应机制。每项保留自己的生成与盲评目录，评审从固定观察包获取参考锚点，并使用各自的调参区域。比较 JSON 和 README 供人对照。见[并行对照入口](../generation_comparison.py)。

[options.py](options.py) 提供有限调用和传输配置，[configuration.py](configuration.py) 读取包内 planning.yaml 或显式 YAML。CLI 显式参数覆盖 YAML，YAML 的相对输出目录基于配置文件所在目录。

规划默认最多 20 次主模型调用，每次请求输出上限为 32,768 token。`--max-output-tokens` 可显式覆盖该上限。推理 effort 读取模型客户端的生效配置。OpenRouter 的 GLM-5.3-Flash 默认使用 low，显式环境配置优先；其他模型沿用已有配置。接受草稿前截断的回复不会执行工具，完整工作流会记录规划阶段和当时的全局剩余额度。该输出上限控制单次请求的资源规模，实际消耗以 SDK 返回的 usage 为准。

OpenRouter 的多数提供方将推理 token 与可见正文共同计入请求输出预算。Chat Completions 使用 `max_tokens` 表达这一预算，推理占满时可能返回 `finish_reason="length"`。详见 [OpenRouter 推理 token 文档](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens)。

`request_timeout_seconds` 控制连接、读取、写入和连接池等待等传输操作的超时。活跃 SSE 可以持续返回数据，因此完整响应的墙钟时间可以超过该值。

验证通过 API、真实 SDK 图与无网络模型执行保存、局部修订、回读、接受及失败交付。工程命令见[开发指南](../../../../docs/development.md)。

自动整理评审标准时，数值约束和容差应直接引用用户要求的完整语句。模型在观察中估算的宽度、位置和角度只提供核对线索；草案改为要求在两图中分别核对相应部位。区域矩形仅供取样。人工在门禁中编辑的标准和历史已冻结版本按其原文读取。

自动整理评审标准时，数值约束和容差应直接引用用户要求的完整语句。模型在观察中估算的宽度、位置和角度只提供核对线索；草案改为要求在两图中分别核对相应部位。区域矩形仅供取样。人工在门禁中编辑的标准和历史已冻结版本按其原文读取。

## 合成依赖确认

同一个 M 可以对应不同实例参数。新规划包的 README 将按默认与每个备选分别列出生效 M、F 主归属和 R 参与者。生成的 `run.json.inputs.planning` 将观察声明、方法来源、测量、合成依据与实际选中候选的材料路径分开保存。程序没有证明共享几何时，`implementation.shared_geometry` 为 `unknown`。

省略备选的 `composition` 时沿用默认正文。实际替换时，规划可声明 `dependencies`，其中 `layers` 按求值先后列出全部 E 各一次，`sampling` 说明各层读取阶段与来源，`basis` 记录依据。程序核对层序引用和字段，语义仍由人或模型看图判断。提交替换正文且正文或方法与默认不同、缺少上述材料时，程序暂停并在门禁 A 的 `pending_composition_confirmations` 提示待确认的包与选择。原始包保持只读，可重新规划或明确解释。

门禁 A 的 `composition_confirmations` 列表中，每一项绑定原规划摘要和零基备选。确认须带原运行的 `run_id` 与 `expected_revision`。同一包、同一选择的解释保留到后续生成，变更解释需要重新规划。独立 CLI 的 `--composition-confirmation` 读取单个对象。以下只演示结构，需换成实际摘要、层序、条件和依据。

```json
{
  "planning_sha256": "<规划包 content_sha256>",
  "sketch_id": "S1",
  "alternative_index": 0,
  "dependencies": {
    "layers": ["E2", "E7"],
    "sampling": "先计算 E2 的颜色，绘制 E7 时取样 E2。",
    "basis": "R9 交叠区只有前层改变底色。"
  },
  "interpretation": "只在前层覆盖内部柔化后层。"
}
```

```python
from shader_deep.domain.scene_planning import CompositionConfirmation

confirmation = CompositionConfirmation.model_validate_json(confirmation_path.read_bytes())
result = run_generation_from_planning(
    report_dir, sketch_id="S1", alternative_index=0, composition_confirmation=confirmation
)
```

双方案 Python 入口使用 `composition_confirmations=(confirmation,)`，仅为缺少依赖的选择提供解释。任一侧未确认时不发出两侧生成请求。程序校验原包、选择、层次覆盖和字段完整性，不会证明自然语言解释成立。

## 纯色试画的独立依据

普通 `isolated_solid` 试画只有在原选择和新选择都明确记录独立依据时，才能跨规划、草图或备选复用。先保存草稿，在 `save_planning_draft` 或 `edit_file` 返回的 `validation.solid_contexts` 中，按 `sketch_id` 和 `alternative_index` 找到对应项。默认项的索引是 null，备选从 0 开始。核对当时的合成、取样和局部输入后，将程序计算的摘要复制到该 S 或备选自己的 `solid_isolation.context_sha256`，将每项 F 独立求值所需的局部输入写在 `features` 中。Python 直接构造规划时可用 `sketch.composition_sha256(index)` 取得同一摘要。

例如 F8 只用局部坐标和两个固定端点色，交换层序后该计算仍然成立。两次分别确认，且两端 `features.F8` 依据相同，就可以保留相同目标方法和帧下的验证结果。如果 F8 现在需要读取 E7 的实际底色，应省略独立声明，必要时改用代理试画。改写合成正文、方法选择、备选条件或取样安排后，旧声明不再进入生效视图。省略合成正文的备选也须单独确认其独立性。程序核对声明所指的版本与局部输入，无法证明声明的视觉语义。

新纯色绑定使用 `solid_v2`。没有完整依据的试画、旧版纯色指纹、涉及 R 或带条件方法的试画只在原包原选择下复用。元素试画要求该元素的全部 F 有依据。依赖包外人工解释的旧替换项不能核对当时的取样安排，跳过该片段。原始规划包和旧指纹算法保持不变。双方案工作流只回流两边都适用的片段，独立入口若显式传入不兼容片段，在生成前拒绝。
