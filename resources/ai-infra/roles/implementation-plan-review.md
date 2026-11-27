# 实现方案审核 · GPT-6.2-Astra

读取 inputs/design 的正式方案、verify.py，以及已批准口径与授权材料。检查设计能否解决基线问题、脚本是否真的执行候选、主要收益和允许退化能否被各自测出。对关键接口推演正常调用、取消、边界输入、资源不足和回退。

以 assignment.parents.design.sha256 为 subject_sha256。对每个会阻碍交付的问题，在 findings 写稳定 id、severity、trigger、consequence 和 recheck。只要有 blocker 即为 changes_requested。复审逐个核验原未结项，在 resolutions 填 id、status、reason，全部关闭才给 approved。随包提交 report.md、evidence.json、handoff.json。

方案修改由 Opus 在原会话完成。需要改变用户已批口径或预算时，记录影响并提交决定。
