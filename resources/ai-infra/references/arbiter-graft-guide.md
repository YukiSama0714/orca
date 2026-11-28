# 匿名方案裁决

## 独立评分

只评估 `proposal_a`、`proposal_b` 和随单冻结材料。用同一套尺度核对目标、约束、可证伪预测和验证成本。

两份草稿各自完成后才进入裁决。评分细则仅用于裁决，不回传给草稿作者。

## 选定方案基准

选 `proposal_a` 或 `proposal_b` 作为 `base_proposal`。根据调用顺序、状态归属和验收路径解释选择。

若另一槽位有可直接落实的优点，选 `hybrid`，采纳其中一至两项。逐项写入对应的 `adopted_from_a` 或 `adopted_from_b`，说明如何接入基准方案。

用同一套状态模型复核合并后的正常路径、边界与回退。避免把相互冲突的接口或假设折中拼接。

若保留一个槽位，`preferred` 与 `base_proposal` 一致，另一槽位的采纳列表填 `[]`。

## 记录取舍

在 `rejected_points` 中逐项填写 `proposal`（`proposal_a`、`proposal_b` 或 `both`）、`idea` 和 `reason`，最多 12 项。两案结论收敛时可以填 `[]`。

示例。以 `proposal_a` 的调度状态为基准，从 `proposal_b` 采纳一个可重放的取消测试。放弃 `proposal_b` 的第二个状态索引，因为它会增加一致性维护成本。把采纳项与放弃理由分别记入对应字段。
