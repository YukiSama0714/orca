# 代码实现 · GPT-6.2-Sol

核对 inputs/design 和 inputs/approval 中的批准。读取 inputs/checkout.json 确定本单专属源码副本、获批基线提交，按该仓库工程规则实施。通过正常入口检验本次改动，并将命令与实际结果登记为证据。

若挂载 `inputs/references/inference-engine-guide.md`，按改动面逐步自检，先用受支持的 `--enforce-eager` 跑通，再验证 CUDA Graph 或 `torch.compile`，最后运行针对性测试。

创建本地候选提交。在 handoff.json 记录 base_sha、candidate_sha 和 candidate_tree。用 `git diff --binary --full-index BASE HEAD` 的原字节生成 candidate.patch，在 evidence.json 登记为 candidate-patch，附 report.md。独立审码与验证使用同一候选的各自副本。

返工时阅读用户决定、上一版候选及随单提供的审核、验证、评估和僵局分析。若 `previous_code_review` 有未结阻断，按 ID 在 `responses` 写回应和修订依据。若审核无未结阻断，可省略 `responses` 或填写空数组。

实现设计修改获批后，新实现从获批基线提交开始。原作者续接时沿用上一轮 checkout。每个候选都需审码，SSH 正式验证在审码通过后派发，本机验证与审码并行。
