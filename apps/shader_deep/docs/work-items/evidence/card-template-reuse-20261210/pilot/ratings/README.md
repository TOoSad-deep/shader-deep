# 卡片复用试点评分表

R0 的 [T-C2-01 冻结表](T-C2-01.json) 已撤用，原字节保留供审计。其参考绑定到含字的 `C2-01.png`，实际题库输入为 `C2-01-clean.png`，因此 R0 的该对照无可用判分。仅未来 R1 使用 [修订评分表](../ratings-v2/T-C2-01.json)，其余五张评分表继续使用本目录的原冻结字节。

评分表按原图像素冻结。裁片使用左上为原点的 `[left, top, right, bottom]`，右、下边界不计入裁片。每份表记录原图和采样帧，冻结记录以这些 JSON 文件的 SHA-256 为准。原图、评分表和结果身份由评测方保存，评分表及阈值须留在生成链外。

候选清单和揭盲映射留给评测组织者。正式清单为 JSON 数组，每项只提供唯一 `id` 和试点单元目录 `unit`。相对路径从清单目录解析。工具读取单元的 `input.json`、`input.png` 和唯一的 `workflow/*/workflow.json`，核对评分表、固定参考图、时刻和画布。已到门禁 B 或已完成的单元只有在当前整图候选的代码、PNG、门禁 A 冻结标准和正式评审包都通过回读核验后才纳入。失败、阻塞、尚无正式评审和材料身份错误分别登记在私有映射中。门禁 B 若已正式评审且阶段跟踪确认是该候选评审之后的归因失败，通过身份核验的候选仍进入盲评。归因失败另记于私有映射。文件包的视觉结论不影响纳入，评审者使用统一外部评分表重新作人工判定。

附加 `--smoke` 时可直接使用手工 PNG，输出带 `smoke_only` 标记。烟测清单的完成项提供唯一 `id`、`status: "completed"` 和 `png`。未完成项用 `status: "failed"`、`"blocked"` 或 `"partial"` 并填写 `reason`。烟测缺少正式来源校验，不可作为正式盲评证据。

从应用目录调用 [打包工具](../../../../../../scripts/template_reuse_blind.py)：

```sh
uv run --no-sync python scripts/template_reuse_blind.py \
  --ratings path/to/frozen.json --ratings-sha256 FROZEN_SHA256 \
  --reference path/to/reference.png --candidates path/to/private-candidates.json \
  --output path/to/anonymous-view --private-map path/to/private-mapping.json
```

评审方只接收 `anonymous-view`，其中包括参考与匿名候选的全图、同坐标原尺寸裁片、统一冻结评分表和空白 `review.json`。评分者填写逐项判定、裁片和可见依据，依据冻结规则填写整体判定后归档。私有映射在评审目录之外，权限为 `0600`，记录实际源路径、原 PNG 与匿名全图摘要及未交付原因。匿名目录应使用中性名称，不携带版本或组别信息。打包只接受 8 位静态 RGB/RGBA PNG，保存可比较的像素与固定显示色彩块，去除标注等来源元数据。包含可能暴露来源的 ICC 配置文件的候选会登记为不可评。

全部候选可评时退出码为 `0`，部分候选可评时为 `1`，没有发布评审目录时为 `2`。若每个尝试都不可评，只输出私有映射。若中途被强制终止，需核对完整评审目录是否已发布。复跑使用新的评审目录和私有映射路径，并保留同一评分表指纹。
