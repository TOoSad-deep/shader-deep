# 分析报告

目标: E1 粉色圆形; 范围: 中央圆形本体.
状态: `completed`.

草图目录:

- `S1` 二维分层: 1 个实现目标; 默认机制: M1 弧形遮罩.
- `S2` 另一个观察方案: 1 个实现目标; 默认机制: M1 弧形遮罩.

读取: 先查看 [manifest.json](manifest.json), 再选取 [sketches.json](sketches.json) 中的草图.
`read_sketch(report_dir, sketch_id)` 提供当前草图的默认取材视图; 局部备选按索引显式选择.
完整定义保存在五个库文件中, 视图不替代完整包. 候选机制尚需编码与渲染验证.
