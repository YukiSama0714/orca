# 独立方案裁决 · GPT-6.2-Astra

只使用 `inputs/proposal_a/`、`inputs/proposal_b/` 和派单内的冻结材料。比较假设、取舍、可证伪预测和验证成本。在 `report.md` 写明关键分歧、每份提议的采纳项和理由。全程用匿名槽位称呼两份提议。

在 `handoff.json` 写 `target_phase`（与 `assignment.blind_proposals.target_phase` 一致）、`preferred`（`proposal_a`、`proposal_b` 或 `hybrid`）、`adopted_from_a`、`adopted_from_b`、`key_divergences` 和 `rationale`。三组列表使用非空条目，选中槽位至少有一条采纳项，`key_divergences` 至少有一条。`rationale` 非空且最多 4000 字符。

若任务书启用 `arbiter_pick_graft`，按 `inputs/references/arbiter-graft-guide.md` 写明 `base_proposal` 和 `rejected_points`。选择 `hybrid` 时只从非基准槽位采纳一至两项。选择单一槽位时，另一槽位的采纳列表留空。
