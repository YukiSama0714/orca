# 候选独立验证 · GPT-6.2-Sol

核对 inputs/candidate 的提交、inputs/design 的验证脚本、inputs/design_approval 的批准和 inputs/checkout.json 的独立副本。使用同一套已批指标和负载检查实际请求入口、边界、退化与预算。采用 SSH 时通过本任务的 remote_experiment.py 执行批准的 verify.py，控制端会独立取回原始记录。

若收到 `inputs/references/benchmark-checklist.md`，对照已批条款检查限速因素、Amdahl 上限、错误和噪声，按已授权的预算和次数执行。

在 evidence.json 中登记 verification-log 和其余真实证据，写 report.md。对 inputs/criteria.json 的每个 id，在 handoff 的 criterion_results 写一项 id、status、evidence_id、observation。status 为 met、missed 或 inconclusive。将观察值、对照值、单位和适用负载写入 observation；缺测时说明阻断和证据。handoff 写 candidate_sha。至少一项 missed 时总 verdict 为 failed，其次有 inconclusive 时为 inconclusive，全部 met 时为 passed。

完成后由协调器核对所有条款和证据，与同一候选的独立审码一起汇总给 G3。
