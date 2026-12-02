# `shader_effects_v0` 测试集

本目录存放 `shader_effects_v0` (v0.1.0) 基准清单、素材索引、核心题单与命名套件. 通用目录约定、字段速查、拓展 SOP 与校验/调用示例统一维护在[测试集总指南](../README.md).

## 当前规模与构成

- **素材库** ([assets.json](assets.json)): 93 份独立素材, 指向 `documents/png-to-shader/shader-effects-v0/` (`whole_image` 62 份、`local_only` 25 份、`boundary` 6 份), 其中 10 份为经 Shader Deep 单 Pass WebGL2 验证的解析样本, `C2-01..04` 默认绑定去字版 `-clean.png`.
- **核心题单** (`tasks/*.json`, 共 26 题):
  - [c1_color_fields.json](tasks/c1_color_fields.json): 3 题 (`T-C1-01/05/11`)
  - [c2_sdf_edges.json](tasks/c2_sdf_edges.json): 4 题 (`T-C2-01/07/13/15`)
  - [c3_noise_fields.json](tasks/c3_noise_fields.json): 3 题 (`T-C3-04/07/12`)
  - [c4_layer_coupling.json](tasks/c4_layer_coupling.json): 4 题 (`T-C4-03/13/14/15`)
  - [c5_pseudo_3d.json](tasks/c5_pseudo_3d.json): 5 题 (`T-C5-10` 外部几何壁纸 + `T-C5-13` `lightShiftX` 变参机理题 + `T-C5-14/15/16`)
  - [c6_temporal_motion.json](tasks/c6_temporal_motion.json): 3 题 (`T-C6-04/13/14`, 各含 4 个关键帧时刻)
  - [c7_contract_boundaries.json](tasks/c7_contract_boundaries.json): 4 题 (`T-C7-02/06` + 2 组双向对照对 `T-C7-R01 ↔ T-C4-03`、`T-C7-R02 ↔ T-C6-14`)
- **命名套件**:
  - [smoke.json](suites/smoke.json): 7 题快速烟雾集 (C1-C7 每类 1 题)
  - [core.json](suites/core.json): 26 题完整核心回归集
