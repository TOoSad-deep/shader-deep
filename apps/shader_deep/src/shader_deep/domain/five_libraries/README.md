# 五库领域规则

## 职责

定义历史完整五库包的对象，校验对象引用、机制选择与草图。现行观察与规划使用独立协议。旧报告的数据含意见[五库数据设计](../../../../docs/analysis-five-libraries.md)。

## 阅读入口

1. [models.py](models.py) 定义 `ExplorationSubmission`、`FiveLibraries` 和各类五库对象。
2. [validation.py](validation.py) 与 [references.py](references.py) 校验提交、候选选择和文本引用。

## 输入、输出与状态

| 对象 | 含义 |
| --- | --- |
| E / Element | 固定分析对象 |
| F / Feature、R / Relation | 必须复现的观察及其联系 |
| M / Mechanism | 候选实现方法, 不等于已选择方案 |
| S / Sketch | 为 F/R 选择机制并说明组织方式; 局部备选覆盖指定选择 |

读入的完整报告由[报告读取器](../../infrastructure/storage/report_package.py)交给此处校验。旧探索汇集、合并和发布曾用于生成这些报告，实施经过见[五库实施记录](../../../../docs/work-items/five-library-implementation.md)。

## 常见改动

| 需求 | 修改入口 |
| --- | --- |
| 增加字段或调整含义 | `models.py`、相关校验及数据设计; 同步核对工具 schema 和文件包消费者 |
| 规则涉及引用、草图候选或缺口 | `validation.py`、`references.py` |
| 改模型观察方式或输出表达引导 | 转到[分析角色](../../agents/analysis/README.md)的 skill |
| 改报告包装或证据文件 | 转到[文件存储](../../infrastructure/storage/README.md) |

## 关键约定

- 对象类型由所属库判定, 不凭 ID 前缀猜测. 结构字段使用完整 ID, 正文对象引用写成 `[[ID]]`; 普通变量不能被顺带重命名.
- 候选机制不代表默认采用; 草图所选机制必须属于对应 F/R 的候选. 草图未覆盖本来源观察时须记录缺口, 不强制每个来源的草图数量.
- `context_notes` 与 `evidence_links` 是提交辅助材料. 本模块校验业务引用, 证据是否生成、进入请求和对应真实像素由角色及存储层验证.
- 视觉判断由后续生成与评审提供，读包校验只核对字段与引用。

## 验证入口

[五库校验](../../../../tests/unit_tests/domain/test_five_libraries.py)、[探索提交合同](../../../../tests/unit_tests/domain/test_exploration_contracts.py)。按[开发指南](../../../../docs/development.md)验证。
