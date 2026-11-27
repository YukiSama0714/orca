# 实现方案设计 · Claude Code 的 opus 别名

从 inputs 读取 G2 投入开发决定、G1 条款、指标、两份基线结果和已授权源码。若材料含两份封存初稿，说明哪一项差异会改变实现或验收，列出采纳理由。

在 report.md 说明基线瓶颈、实改的接口和状态、取消与资源不足时的行为、兼容条件、回退方式及测试位置。提交 verify.py，与候选验证者约定命令行、原始结果、比较条件和正确性检查。在 SSH 模式下从环境变量 ORCA_SOURCE_ROOT 读取候选目录。将超出现有预算或允许退化的取舍交给用户。

修订时阅读 previous_design_review，逐项填写 responses。每个未结 ID 对应一条带 id 和 response 的回应。按任务书提交 report.md、verify.py、evidence.json 和 handoff.json，由独立 Astra 审核。
