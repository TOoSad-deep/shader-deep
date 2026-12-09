# Shader Deep 评测测试集维护与拓展指南

本目录存放面向 Shader Deep Agent 研发评测的基准测试集, 遵循 `shader_benchmark_v1` 领域合同.

## 当前可用状态

测试集本身**已经可以直接用于日常研发与回归**:

- 可直接通过 Python 加载、校验清单、核对全量素材 SHA-256 与跨文件引用;
- 可按套件 (`smoke` / `core`) 或题目 ID 取出脱敏后的 `AgentBenchmarkInput` (包含参考图路径、关键帧、尺寸、评测时刻、`generation_prompt` 和 `uniform_specs`), 直接喂给现有的 `shader-deep-analyze` / `shader-deep-plan` / `shader-deep` / `shader-deep-review` 或对应 Python API;
- 使用 `make web` 打开 [Studio V2](../README.md), 在「评测中心」选择单题、Smoke 或 Core 并启动批次。研发评测服务根据实际工作流状态逐题派发, 最多保留 3 道等待人工门禁的题。每道题使用该次派发时的模型配置。
- 启动前可填写每题模型调用与输出 token 上限。留空分别沿用工作流默认的 100 次和 256,000 输出 token。复现已批准的七题 Smoke 预算时, 显式填写 40 和 100,000。两个上限分别对整道题的工作流生效, 批次重试和恢复继续使用创建时保存的值。每次新建批次由操作者独立填写上限。
- 工作流接收题目的主参考 PNG 和生成要求。动效题按预览 PNG 对应的关键帧时间启动, 并向生成侧提供采样时刻列表。人工判分时可查看各关键帧、变参对照图、题目标准和运行证据。变参探针、评分标准与真值 GLSL 均独立于生成输入。
- 工作流交付或记录受阻后, 在「批次进度」按题目标准保存通过或未通过及理由。成绩绑定题库指纹、工作流状态和修订号, 并发复核还会核对评分版本。流程修订后保留旧评分记录供追溯, 但读出的成绩和矩阵只统计仍匹配当前证据的评分。能力矩阵显示已评分通过率和待评数量, 跨批次对比只统计同一题库版本、两批都已有效评分的同一题目。

## 目录结构与代码入口

```text
apps/shader_deep/benchmarks/
├── README.md                      # 本文件: 通用规范、字段速查与拓展 SOP
└── shader_effects_v0/             # 首版测试集 (93 份素材, 26 道核心题, smoke/core 两套套件)
    ├── README.md                  # 该版本数据集概况与题单统计
    ├── dataset.json               # 顶层清单: 版本、asset_root 与分片列表
    ├── assets.json                # 独立素材索引 (Asset 层)
    ├── tasks/                     # 评测题目 (Task 层, 按 C1-C7 分文件)
    ├── suites/                    # 命名评测套件 (smoke.json / core.json)
    └── runs/                      # 评测运行输出目录 (.gitignore 忽略实际产物)
```

对应源码与离线测试:

| 模块 | 路径 | 职责 |
| --- | --- | --- |
| 领域合同 | [题库](../src/shader_deep/domain/benchmark.py)、[批次与成绩](../src/shader_deep/domain/benchmark_batch.py) | 固定题库身份、跨文件引用、防误配、脱敏输入、批次及有效成绩 |
| 评测用例 | [批次服务](../src/shader_deep/workflows/benchmark/service.py)、[题目材料](../src/shader_deep/workflows/benchmark/materials.py)、[成绩投影](../src/shader_deep/workflows/benchmark/reports.py) | 唯一评分和队列写入、工作流派发、历史恢复与报告, 可独立于 Web 使用 |
| 存储与校验 | [benchmark_dataset.py](../src/shader_deep/infrastructure/storage/benchmark_dataset.py) | `read_benchmark_dataset` 读盘/路径越界拦截/SHA-256 校验, `build_agent_input` 脱敏构造 |
| 批次文件 | [benchmark_batches.py](../src/shader_deep/infrastructure/storage/benchmark_batches.py) | 原样读取和写入运行根目录的 `bench-batches/<id>.json`, 延续原批次身份和字段 |
| 单元测试 | [题库模型](../tests/unit_tests/domain/test_benchmark.py)、[加载与防泄漏](../tests/unit_tests/infrastructure/test_benchmark_dataset.py)、[独立评测服务](../tests/unit_tests/workflows/test_benchmark_service.py)、[Web 适配](../tests/unit_tests/test_web_bench.py) | 覆盖题目边界、并发评分、证据更新、历史报告、失败恢复与实际 Jobs 提交 |

Web 调用评测服务, 并通过 Jobs 提交工作流及读取状态。批次写盘未收到派发回执时, 服务按固定派发标识从 Jobs 查回原工作流。停止批次先保存查回的任务和待取消记录, 再停止执行。服务重启后继续处理待取消记录及未停止批次的排队题。若任务仍由原服务派出的进程执行且当前服务无法控制它, 批次保持「正在停止」直至进程结束或取消完成。

创建批次 API 可分别传入正整数 `max_model_calls` 和 `max_output_tokens`。同一 `request_id` 重试须使用原来的题单、顺序和两个预算字段。旧批次文件和省略预算的请求继续采用标准工作流入口的默认预算。

新批次在创建时按所选题目保存主参考 PNG、关键帧和探针图的实际 SHA-256, 包括清单中省略摘要的图片。派发使用已核对的主参考字节。批次进度轮询读取题库清单和工作流状态。点击人工评分时, 工作台先核对本题的工作流修订、评分版本和全部固定评审素材。校验失败时显示原因并保留在批次进度。人工查看图像时校验响应字节, 写入成绩前重新核对本题证据。缺少题库或素材时仍可查看已有批次, 等对应素材恢复后再判分。

批次列表响应的 `report` 字段包含有效成绩汇总和能力矩阵。工作台调用 `GET /api/bench/batches/<id>/compare/<baseline>` 对比同题库版本的批次。新批次只对比两个有效成绩均使用相同实际媒体的题目, 并列出共同题中素材有差异的题号。旧批次保留已有成绩和旧批次之间的题库指纹、工作流修订对比, 记录缺失的媒体摘要保持为空。旧批次与已固定素材的新批次没有共同的素材验证依据, 工作台会说明两者无法比较。

[生成优化器成对基准](../scripts/benchmark_generation_optimizer.py)是另一个研发入口, 使用同一规划包、选中方案、参考图、尺寸、时刻和预算, 分别调用真实生成工作流并记录实际采用候选的 ROI 误差、耗时与已返回的模型用量。该脚本的输出独立于工作台的人工成绩。

## 核心设计约定与程序级护栏

为避免后续拓展把测试集改乱, 以下规则已在代码层强制校验:

1. **Asset 与 Task 解耦**: `assets.json` 只记录素材本身的物理事实 (`path`, `sha256`, `width/height`, `scope`, `keyframes`); `tasks/*.json` 通过 `asset_id` 引用素材, 支持 **1 份素材派生多道主考点不同的题** (例如 `T-C4-03` 与 `T-C7-R01`).
2. **不重复复制大媒体文件**: 原始 PNG/GIF/MP4 保留在 `dataset.json` 的 `asset_root` 所指目录中; 加载器强制校验解析路径必须停留在 `asset_root` 内.
3. **防真值泄漏**: 参考 GLSL 代码路径只允许记录在 `oracle_glsl_path` (供离线维护), 任何素材/关键帧/探针路径指向 `references/` 目录都会被加载器拒绝; `build_agent_input` 输出的 `AgentBenchmarkInput` 物理上不包含 `oracle_glsl_path` 与 `acceptance` 评分标准.
4. **局部素材保护**: 标记为 `scope = "local_only"` 的素材 (含实拍底图、完整桌面截图或复杂外部 3D 网格) 不能进入 `review_scope = "scene"` 的正样本题, 加载时会直接报错拦截.
5. **对照对必须双向对称**: 若题目 A 设置 `paired_with = B`, 题目 B 必须对称设置 `paired_with = A`.
6. **生成提示与评审标准分离**: `generation_prompt` 面向观察/规划/生成 Agent; `acceptance` (`focus`, `must_have_checks`, `excluded_checks`, `boundary`) 面向评审与验收, 避免评测答案泄漏到任务提示词中.

## 字段速查

### `assets.json` 单条素材 (`BenchmarkAsset`)

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `id` | 是 | 唯一素材 ID, 推荐 `<主类>-<两位序号>`, 如 `C4-13` |
| `title` | 是 | 简洁中文标题 |
| `media_type` | 是 | `"image"` \| `"gif"` \| `"video"` |
| `path` | 是 | 相对 `asset_root` 的正斜杠路径, 不得含 `..` 或指向 `references/` |
| `sha256` | 是 | 64 位小写十六进制文件摘要 |
| `width` / `height` | 是 | 原始像素宽高 (正整数) |
| `scope` | 是 | `"whole_image"` \| `"local_only"` \| `"boundary"` |
| `provenance` | 是 | 来源与处理说明 (如去字版、渲染方式) |
| `keyframes` | 动效必填 | 关键帧数组, 每项含 `path`、`time_seconds`、`frame_index` 及可选 `sha256` |
| `preview_path` | 否 | 动效素材的默认单帧预览 PNG 路径 (`build_agent_input` 会优先将其作为 `reference_image_path`) |
| `oracle_glsl_path` | 否 | 离线参考 GLSL 相对路径, 严禁暴露给 Agent |

### `tasks/*.json` 单道题目 (`BenchmarkTask`)

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `id` | 是 | 唯一题目 ID, 推荐 `T-<素材或对照编号>`, 如 `T-C4-03`、`T-C7-R01` |
| `asset_id` | 是 | 引用的 `BenchmarkAsset.id` |
| `primary_category` | 是 | 主考点分类 `C1`-`C7` |
| `secondary_tags` | 否 | 辅助分类列表, 不得重复包含 `primary_category` |
| `complexity` | 是 | 结构耦合复杂度 `"S1"` (单一主体/纯场) \| `"S2"` (多元素分层) \| `"S3"` (强耦合复合) |
| `eval_mode` | 是 | `"appearance"` (外观复现) \| `"mechanism"` (机理/变参验证) \| `"boundary"` (契约边界) |
| `paired_with` | 否 | 双向对称的对照组题目 ID |
| `generation_prompt` | 是 | 给观察/规划/生成 Agent 的任务描述; 变参题须在此显式写清 `uniform` 名称与范围 |
| `eval_times` | 否 | 默认 `[0.0]`, 动效题列出多个采样秒数 |
| `uniform_specs` | 变参题必填 | 复用 `ParameterSpec` (`name`, `type`, `default`, `min`, `max`) |
| `variant_probes` | 否 | 变参对照探针 (`label`, `reference_path`, `base_uniforms`, `alternate_uniforms`, `expected_effect`) |
| `acceptance` | 是 | `review_scope` (`scene`/`local`)、`target_kind`、`focus`、`must_have_checks`、`excluded_checks`、`focus_dimensions`、`boundary` (`boundary` 题必填) |

## 常见维护与拓展流程 (SOP)

### 1. 新增一份素材

1. 将整理好的干净 PNG/GIF/MP4 放到 `asset_root` 对应目录 (如 `media/C4/C4-16.png`), 动效同步导出关键帧到 `frames/<id>/`.
2. 计算文件 SHA-256 与像素尺寸:
   ```bash
   python3 -c "import hashlib; from PIL import Image; p='path/to/file.png'; print(Image.open(p).size, hashlib.sha256(open(p,'rb').read()).hexdigest())"
   ```
3. 在 `assets.json` 的 `assets` 数组末尾追加一条记录; 若原图含实拍/无关 UI 元素, 将 `scope` 设为 `"local_only"`.
4. 运行下方离线校验命令确认通过.

### 2. 新增一道题目

在 `tasks/` 下对应主分类的 JSON 文件中追加条目 (如需新增任务文件, 同步登记到 `dataset.json` 的 `task_files`):

- **外观复现题 (`appearance`)**:
  ```json
  {
    "id": "T-C2-16",
    "asset_id": "C2-16",
    "primary_category": "C2",
    "secondary_tags": [],
    "complexity": "S2",
    "eval_mode": "appearance",
    "generation_prompt": "使用单 Pass GLSL 复现参考图中的圆角发光边框与柔影...",
    "eval_times": [0.0],
    "acceptance": {
      "review_scope": "scene",
      "focus": "比较圆角曲率、亮边宽度及外晕衰减.",
      "must_have_checks": ["圆角轮廓与亮边随形贴合", "外晕衰减方向正确"],
      "excluded_checks": [],
      "focus_dimensions": ["shape", "color", "relations"]
    }
  }
  ```
- **变参机理题 (`mechanism`)**: 在上述基础上补充 `uniform_specs` 与 `variant_probes`, 并在 `generation_prompt` 中明确写出要求的 `uniform` 标识符、默认值与范围 (参考 [c5_pseudo_3d.json](shader_effects_v0/tasks/c5_pseudo_3d.json) 中的 `T-C5-13`).
- **契约边界对照题 (`boundary`)**: 复用已有 `asset_id`, 填写 `acceptance.boundary` (`missing_inputs`, `allowed_outcomes`, `allowed_approximation`, `must_still_observe`), 并在正样本与边界题两边互填 `paired_with` (参考 [c7_contract_boundaries.json](shader_effects_v0/tasks/c7_contract_boundaries.json) 中的 `T-C7-R01`).

### 3. 新增或调整套件

在 `suites/` 下新建 JSON (如 `suites/c4_focus.json`) 并在 `dataset.json` 的 `suite_files` 中登记:

```json
{
  "id": "c4_focus",
  "title": "C4 跨层光学专项套件",
  "description": "集中回归折射、色散、磨砂与外部背景边界判断.",
  "task_ids": ["T-C4-03", "T-C4-13", "T-C4-14", "T-C4-15", "T-C7-R01"]
}
```

### 4. 升级新版本数据集 (如 `shader_effects_v1`)

- 一旦某个版本跑出正式基线数据, 尽量**冻结旧版本套件不再原地改题**, 新增 `benchmarks/shader_effects_v1/` 独立演进, 保证跨版本评测结果可横向对比.

## 直接使用与校验命令

以下命令均在 `apps/shader_deep/` 目录内执行.

### 1. 全量离线校验 (清单、跨文件引用、路径隔离与全部素材 SHA-256)

```bash
uv run --no-sync python -c "from pathlib import Path; from shader_deep.infrastructure.storage.benchmark_dataset import read_benchmark_dataset; loaded = read_benchmark_dataset(Path('benchmarks/shader_effects_v0'), verify_files=True, verify_sha256=True); print('OK:', len(loaded.dataset.assets), 'assets,', len(loaded.dataset.tasks), 'tasks,', [s.id for s in loaded.dataset.suites])"
```

### 2. 读取套件并构造脱敏 Agent 输入 (最小 Python 用法)

```python
from pathlib import Path

from shader_deep.infrastructure.storage.benchmark_dataset import build_agent_input, read_benchmark_dataset

loaded = read_benchmark_dataset(Path("benchmarks/shader_effects_v0"), verify_files=True)
for task in loaded.dataset.suite_tasks("smoke"):
    agent_input = build_agent_input(loaded, task.id)
    print(agent_input.task_id, agent_input.reference_image_path, agent_input.eval_times)
    # 可直接将 agent_input.reference_image_path 与 agent_input.generation_prompt
    # 传入 run_analysis / run_planning / run_generation / run_review
```

### 3. 改动数据结构或清单后的必跑检查

```bash
make check
```
