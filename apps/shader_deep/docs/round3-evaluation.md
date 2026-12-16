# 第三轮离线证据核查

[应用入口](../README.md) · [判定依据](work-items/architecture-round3-validation-20261214.md) · [离线统计器](../scripts/round3_evaluation.py) · [临时夹具](../tests/unit_tests/test_round3_evaluation.py)

统计器读取已收集的原件，不创建实验、不调用模型、不写工作流状态。旧版脚本仍可读取旧题单。原算法的数字保存在 `legacy_diagnostics`，旧报告的 `checks` 不再赋予放行资格。

## 使用顺序

在应用目录执行。第一条命令输出当前版本和所有合同，第二条只枚举已登记的名额。最后一条需要单独取得复审者确认的摘要。

```sh
uv run --no-sync python -m scripts.round3_evaluation --schema
uv run --no-sync python -m scripts.round3_evaluation plan.json
uv run --no-sync python -m scripts.round3_evaluation plan.json results.json --archive evidence
uv run --no-sync python -m scripts.round3_evaluation plan.json results.json --archive evidence --review-sha256 "$REVIEW_SHA256"
```

1. **先登记**。把 `--schema` 的 `versions` 原样写入 `Registration`。源码范围是应用 `src/` 下除 `__pycache__` 外的所有文件，算法与母版试点一致。另核对评测器和 `uv.lock` 的实际字节。登记 `configuration` 原件需包含服务、采样、提示、规则、数据许可、盲法、停止条件及收费口径。仅填写批准的组。当前协议要求主样本全部覆盖，`replacement_rule` 仅支持 `none`，不剔除失败，补样需重新登记。
2. **保存原件**。每份原件存为 `evidence/<小写 SHA256>`，无扩展名。摘要按原始字节计算。不接受软链接。清单按 `--schema` 输出的 `Results` 填写，绑定登记表原始字节。各数组存制品摘要，不内嵌制品。登记和复审包另行保管，不能放入生成模型的可读目录。
3. **独立复审**。复审者核验每项原件，分别决定哪些组可以确认，记录各组系统性错误及独立意见原件。按 `Review` 保存外部回执，绑定登记表和结果清单的实际字节。由独立可信渠道提供回执摘要。程序核对文件完整性和引用关系，无法自行鉴别复审人、近重复图、盲法执行和账单真伪，必须人工审查。缺少外部回执时仅输出诊断。将自己构造的摘要传入命令行不能代替独立审核。
4. **按组读结论**。未安排为 `not_scheduled`，已登记为 `pending`，证据不足为 `unassessable`，违反判据为 `failed`。工程、执行、推荐观察和生成组经核对满足本组判据时为 `met`。另四组最多报告到达覆盖 `reached_only`。查看 `missing` 和 `failures`。组间互不代签，不能由某组满足直接推出可上线或可增加实验预算。程序始终返回 `automatic_release=false`。退出码只表示命令和输入校验，不能替代分组结论。

## 分组与原件

| 组 | 需要的原件和解释边界 |
|---|---|
| `engineering` | 不创建实验名额。登记 `{"group":"engineering"}`，结果引用 `Engineering`。版本必须与登记和当前工作区相同。每个 `round3/A/A01` 至 `round3/A/A15` 条目要有单独原件和复审理由。五条规则分别为 `hard_lock_selected`、`unauthorized_lock_change`、`baseline_lost`、`unchanged_credited`、`identity_conflict`，各自须有原件、正分母和零违规。可引用汇总日志的独立逐项摘录，保留上游日志身份。 |
| `execution` | 每题三次，每次 `legacy` 和 `proposed` 各一条 `Run`，送评双稿用 `Mapping` 关联左、右真实原件及 `Rating`。先按题汇总，再报类别与总体。每题三次均有可裁意见才给胜平负，必要项损失和成本单独核对。12 题对应 72 个运行和 36 次配对。 |
| `observation` | 登记每题固定 `Pair` 摘要列表，组 `repeats=1`，每个图对一条 `single` 运行。记录两种推荐、独立匿名意见及揭盲映射。`Run.repeat` 与 `Mapping.repeat` 是该题从 1 开始的图对序号。按题计算一致、已决一致、误推和弃权率，再取题均值。没有经外部确认的退步样本时不可评。 |
| `generation` | 每题每次登记 `legacy`、`verified`、`inherited` 各一条运行，三次重复。每个名额都要有首个有效稿前的失败数和退步判断。通过仅代表达到消融测量覆盖，不证明某一臂更优。 |
| `autonomous`、`manual`、`probe`、`direct` | 单独登记各自题目和重复数，臂均为 `single`，按所有计划任务统计到达阶段和停因。仅代表到达覆盖，没有独立比较证据时不推导自主能力或视觉收益。 |

实验组每组四类各至少三个独立来源，禁止 T-C5-15。每个原图提供 `Source`，附上人工核对开发集和家族的原件。运行引用同题条件摘要与 `Usage`，记录实际逻辑调用、物理尝试、输入输出、渲染、时间及费用。费用以登记币种的百万分之一为单位，盲评和复核开销按登记规则计入对应记录。无法核实物理请求或费用时将 `actual` 记为 null，不得填零。未确认预留 `unconfirmed_micros` 单列，未知或未结清均阻止确认。单次限制、组总费用和执行组允许成本倍数在登记时冻结。

## 相同原件的盲评

执行和推荐观察共用同一规则。两稿原件的 SHA256 相同时，单侧获胜或两侧必要项丢失判断不一致的配对记入 `pairs.disputed`，保留可比数与成本，等待复核。争议对不计入可裁数、必要项损失率或推荐正确率。该题缺可裁配对，不能贡献题级净胜。双方必要项判断一致时，明确的平局照常计入 `pairs.tie`，无法判断仍为 `unknown`。类别汇总的 `tied_pairs` 计配对数，`tie` 计平局题数。重编码产生的不同字节仍需人工复核。

## 到达、停止与完成

`autonomous`、`manual`、`probe` 和 `direct` 各自以全部计划名额为分母，保留未跑、停止和失败。所有名额均有记录、至少一次到达修订且通过原件、费用和独立复审核对时，结论限于 `reached_only`。例如 36 次全部失败，仅一次进入修订，修订到达率为 1/36，完成率为 0/36。即使全部完成也不据此认定自主成功或视觉收益。

- `Run.stage` 填最后到达的阶段。按 `gate_a`、`generated`、`reviewed`、`revision` 依序累计，未到任何阶段时留空。`reached` 各阶段及 `completed` 分别列 `numerator`、`denominator` 和 `rate`。完成需有 `completed` 状态、至少到达生成阶段且能核对 `final` 原件。保留原稿也可完成，失败后留下试稿不计完成。
- `stop_reasons` 统计停止和失败的原因。可选的 `Review.progress` 按 `run_id` 记录复审者对停因的判断 `stop_reason_correct` 和对有效修订提名的判断 `valid_nomination`，依据放在 `Review.original`。未复核的字段留空。停因只接受停止或失败的运行，有效修订提名须已到达修订阶段。
- `correct_stop_reasons` 与 `valid_nominations` 分别列复审确认数 `confirmed`、实际判断数 `assessed` 和全部计划名额 `denominator`。`assessed=0` 表示没有独立判断。到达和完成都不会自动增加这两项的确认数。

合成正反例均在测试临时目录生成，不能作为本项目的独立签收或真实模型收益依据。
