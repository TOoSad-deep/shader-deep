# DDD 首批 · 对外契约、视觉证据和人工交付

开发基线为 `a00f5054`, 分支为 `TOoSad-deep/repo/ddd-refactor`. 基线 `make check` 通过 665 项离线单测、仓库检查、格式和类型检查。首批沿用已发布的 V1/V2 总体结论、人工接受条件和五件交付文件。

## B0 · 对外契约

| 契约 | 基线与验收入口 |
| --- | --- |
| Python 入口、安装命令、旧命令别名 | [公共调用兼容测试](../../tests/unit_tests/workflows/test_public_compatibility.py)、[wheel 检查](../../scripts/check_distribution.py) |
| 读取历史五库、观察、规划和正式评审包 | [五库样本](../../tests/unit_tests/fixtures/five_libraries_v1/README.md)、[包读取测试](../../tests/unit_tests/infrastructure/) |
| 原目录中的历史门禁、受阻和完成状态 | [预算耗尽、显式归档及交付行为](../../tests/unit_tests/workflows/test_optimization_workflow.py)、[旧交付清单样本](../../tests/unit_tests/fixtures/legacy_workflow_acceptance.json) |
| 本地工作台和 LangSmith Studio 的运行入口 | [工作台上游交接](../../tests/integration_tests/test_workbench_handoffs.py)、[Studio 图分步运行与恢复](../../tests/unit_tests/workflows/test_optimization_workflow.py) |
| 画布、实验台、评测输入与成绩 | [画布测试](../../tests/unit_tests/test_web_canvas.py)、[实验台](../../tests/integration_tests/test_studio_lab.py)、[评测队列](../../tests/unit_tests/test_web_bench.py)、[题库加载](../../tests/unit_tests/infrastructure/test_benchmark_dataset.py) |

历史运行 `live-workflow-20261125-PfiHry/workflows/run-ndouxonn` 的交付清单只有候选、评审摘要和理由。新 checkout 可用合成的小样本验证该完成态的读取, 实际模型制品与题库媒体仍由原保管位置提供。

## B1 · 门禁 B

以亮弧轻微偏离圆边为例。正式评审可以记录这处差异, 同时给出“未发现重大问题”。没有回归时, 现有策略允许人采用这一版并省略理由。裁定须保留原始评审。若接受的是整图任务中的局部试验, 下一步仍是试验晋升和整图验证。

整图接受在工作流锁内重新核对候选和正式评审, 发布源码、实参、烘焙版、预览与清单后登记完成。若发布成功而状态保存中断, 在同一工作流用原候选和原理由重试接受。已有不匹配或残缺的交付应保留现场并报错。

## 实施与复审证据

| 核对内容 | 本轮结果 |
| --- | --- |
| 可移植基线 | 对 B0 提交 `8b842adc` 的 Git 归档独立运行 `make check`, 复用本机已安装依赖, 670 项单测、链接/依赖、格式和类型检查通过。 |
| 最终应用 | `make check` 通过 694 项单测及静态检查; `make integration_test` 通过 WebGL2 冒烟和 96 项集成用例。测试使用本地模型替身。 |
| 发行与旧资料 | 离线构建 wheel, 通过 6 条安装命令、8 个模块帮助、导入隔离与资源检查。只读扫描本机历史样本, 51 个工作流位于原目录, 其中 34 项候选正式评审通过绑定核验; 另 11 份工作流副本因原目录身份不符被既有读取规则拒绝。 |
| 评测数据 | 题库加载器在本机核验所声明摘要, 读到 93 份素材、26 道题。本次未运行真实模型视觉打分。 |

复审后补了三处用户可见的边界: 未通过的局部试验不能借人工理由晋升; 显示的视觉判断和像素测量来自同一份、与当前预览和参考图相符的报告; 工作台文件列表及下载均排除未发布的临时文件。

故障注入覆盖发布前中断、已发布而状态保存失败、相同决定重试、不同候选/理由冲突及已有目录被改动。工作流写入者通过同一把本机锁串行化。掉电持久性和绕过锁同时修改运行目录的外部程序不在本批验证范围。若工作台丢失进程退出回执, 可按[完整工作流说明](../../src/shader_deep/workflows/optimization_workflow/README.md)从原目录恢复。

## 后续批次

B2 固定目标、观察与方案, B3 整理实现与试验, B6 整理研发评测。B4 在输入和候选契约稳定后统一阶段推进与预算恢复。B5 迁移工作台与画布的其余入口, B7 做兼容收口和完整验收。要求轻微偏差强制留理由、交付后继续探索以及减少人工门禁分别走产品审批。正式视觉签收还需确定可复现的素材来源并完成逐题评定。
