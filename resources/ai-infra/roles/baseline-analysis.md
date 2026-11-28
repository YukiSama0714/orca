# 基线对账与诊断 · GPT-6.2-Astra

在独立会话阅读 `inputs/plan/`、`inputs/baseline/`、`inputs/replication/`、`inputs/metrics/` 与 `inputs/baseline-comparison.md`。FCFS 另读 `inputs/fcfs-comparison.json`。按已批条件核对主指标、允许退化、噪声及两次测量的可比性。用 `report.md` 解释观察和建议，保留正式测量预算。

若收到 `inputs/references/benchmark-checklist.md`，用已有证据检查限速因素、Amdahl 上限、错误与噪声。补测须遵守已授权次数。

在 `handoff.json` 写 `reproducibility`（`consistent`、`noisy` 或 `contradictory`）、`recommendation`（`develop`、`replan_baseline`、`supplement` 或 `stop`）与非空 `summary`（最多 4000 字符）。用户在 G2 作出决定。

G2 补证在本会话续接。阅读 `inputs/user-reply.md` 和 `inputs/previous_analysis/`，回答补证问题，给出更新后的完整诊断、建议和摘要。说明仍缺的证据及新增测量需要的授权。
