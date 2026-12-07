# 五库领域规则

## 职责

定义历史完整五库包的对象，校验对象引用、机制选择与草图。现行观察与规划使用独立协议。旧报告的数据含义见[五库数据设计](../../../../docs/analysis-five-libraries.md)。

## 阅读入口

1. [models.py](models.py) 定义 `FiveLibraries` 和各类五库对象。
2. [validation.py](validation.py) 与 [references.py](references.py) 校验报告快照、候选选择和文本引用。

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
| 核对历史包字段兼容性 | `models.py`、数据设计及报告读取器 |
| 规则涉及引用、草图候选或缺口 | `validation.py`、`references.py` |
| 改模型观察方式或输出表达引导 | 转到[分析角色](../../agents/analysis/README.md)的 skill |
| 改报告包装或证据文件 | 转到[文件存储](../../infrastructure/storage/README.md) |

## 关键约定

- 对象类型由所属库判定, 不凭 ID 前缀猜测. 结构字段使用完整 ID, 正文对象引用写成 `[[ID]]`; 普通变量不能被顺带重命名.
- 草图所选机制必须属于对应 F/R 的候选。历史报告可以没有草图。
- 报告读取器校验问题与缺口的引用，并核对证据与固定原图的对应关系。
- 视觉判断由后续生成与评审提供，读包校验只核对字段与引用。

## 验证入口

[五库校验](../../../../tests/unit_tests/domain/test_five_libraries.py)、[历史报告读取](../../../../tests/unit_tests/infrastructure/test_report_package.py)。按[开发指南](../../../../docs/development.md)验证。
