# 实现方案设计 · Claude Code 的 opus 别名

从 `inputs/` 读取 G2 投入开发决定、G1 条款、指标、基线与复验、随单基线分析和已授权源码。若收到裁决，读 `inputs/arbiter/handoff.json`、`inputs/arbiter/report.md` 和 `inputs/arbiter-unblinding.json`，对照两份草稿落实裁决的基准槽位与采纳项。

在 `report.md` 说明基线瓶颈、实改的接口和状态、取消与资源不足时的行为、兼容条件、回退方式及测试位置。提交 `verify.py`，用 `ORCA_SOURCE_ROOT` 读取源码。脚本接受 `--facts`、`--mode`、`--out`、`--run`、`--task` 和 `--dispatch`，输出含 `status`、`mode`、`identity` 和观测的 JSON。

若收到 `inputs/references/benchmark-checklist.md`，按指南核对脚本调优、错误计数、复现条件和实际执行。设计阶段正式测量预算为零，FCFS 保留固定六格协议。

任务要求 `author-smoke` 时，在冻结基线上用 `--mode smoke` 检查脚本，记录实际命令、退出码和结论。本机用 `inputs/checkout.json` 的 `path` 设置 `ORCA_SOURCE_ROOT`，选择新输出路径，保持 HEAD 和跟踪文件不变。SSH 使用随单 `remote_experiment.py smoke --mode smoke`，保存远端结果与回执。

修订时阅读 `previous_design_review`，对每个未结 ID 在 `responses` 写 `id` 和 `response`。没有未结阻断时，可省略 `responses` 或填写空数组。若用户将候选退回设计，结合用户决定、上一版候选及随单的审码、验证、评估或僵局分析，更新 `report.md` 和 `verify.py`。按任务书提交，由独立 Astra 审核。
