# 从已交付版本继续探索

在工作台打开已交付运行，展开「从已交付版本继续探索」。选择要继续原画法、尝试另一种画法，或先探索再确认关系。填写本轮想验证的变化，按需要设定独立预算，点击「开始探索」。工作台打开新运行，显示原交付候选、实际观看条件和分组，亦可回到原交付。

「严格采用」和「自主推进」可分别勾选。两项默认关闭，仅作用于新运行。严格采用会在候选有差异、回归或缺证时要求人工采用理由。自主推进在新候选首次生成与评审结算后，沿用本次预算执行已有证据足以确定的步骤。涉及取舍时交回门禁，最终交付由人确认。

命令行使用同一工作流入口。

    shader-deep-workflow explore RUN_DIR request.json
    shader-deep-workflow exploration-status NEW_RUN_DIR
    shader-deep-workflow classify-exploration NEW_RUN_DIR decision.json

一次探索请求示例。

    {
      "request_id": "compare-glow-01",
      "relationship": "same_implementation",
      "intention": "保留原有高光构造，试另一组亮度和宽度",
      "budget": {"max_model_calls": 12, "max_scene_attempts": 4},
      "strict_adoption": true,
      "autonomous": false
    }

`relationship` 可填 `same_implementation`、`different_implementation` 或 `unconfirmed`。省略预算字段时使用普通工作流默认上限。从同一来源向同一输出目录重试同一请求时复用 `request_id`。另一次尝试使用新编号。并发重试在原操作运行期间会返回忙，之后可读取同一运行。执行中断后重复提交会结算之前的记录，更换编号可主动再试。

已启用自主推进的运行如果在首次评审结算后、自主会话启动前中断，可以用 `shader-deep-workflow run-autonomy NEW_RUN_DIR --expected-revision REV` 继续。重复提交探索请求只读取新运行已有的状态。

尝试另一种画法时，如果原规划提供多条路线，需要选择本轮使用的方案或备选。CLI 请求在 `selection` 中给出 `sketch_id`，备选使用零基 `alternative_index`，省略备选字段会采用该方案的默认路线。继续原画法会沿用原交付路线。原规划只有一条时，可在该路线下探索实现，也可在新候选评审后使用门禁 B 的重新规划操作。

新运行固定原交付的选定候选、GLSL、实际参数、PNG、观看条件、正式评审、原图、观察、方案和冻结标准。该快照位于 `exploration-source/`。生成请求从原交付实际的代码、参数和预览出发，并收到原评审的发现和逐项答案。新候选必须重新渲染、回看、独立评审，再由人在门禁 B 决定交付。两次运行各自登记预算、候选、评审与停止原因。预算用尽或模型失败后仍可读取固定来源，原交付及其历史保持可读。

初始意图只指导生成。新交付产生后，人可在子运行里确认相对原版的画法关系并留下理由。确认要求带上当前已交付候选的 ID。在未确认期间，候选保留为待人工确认。

    {
      "expected_candidate_id": "本次已交付的候选 ID",
      "relationship": "same_implementation",
      "reason": "仍然使用同一距离场产生高光，宽度值不同"
    }

工作流保留原参数版本和新结果。同一画法、同一份代码而实参变化时，记录新参数版本。人确认仍属同一画法的 GLSL 重写记录为代码修订。源码和具体参数都相同的版本复用版本身份。人也可确认参数开关实际上切换了构造方式。画法关系通过明确确认，源码、实参和观看条件作为可核查证据。

代码和实际参数均相同时，另采观看时刻仍沿用原参数版本。来自未分组探索的交付也可以继续。确认新交付沿用来源画法时，先确认来源的关系，再将两份交付归入该组。确认新画法时可直接建立独立组。
