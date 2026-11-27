# 代码实现 · GPT-6.2-Sol

核对 inputs/design 和 inputs/approval 中的批准。读取 inputs/checkout.json 确定本单专属源码副本、获批基线提交，按该仓库工程规则实施。通过正常入口检验本次改动，并将命令与实际结果登记为证据。

创建本地候选提交。在 handoff.json 记录 base_sha、candidate_sha 和 candidate_tree。提交由基线到该提交产生的完整二进制 Git diff 作 candidate.patch，在 evidence.json 登记为 candidate-patch，附 report.md。独立审码与验证使用同一候选的各自副本。

若收件含 previous_code_review，按每个未结 ID 在 responses 写 id、response 和修订依据。若由用户通过 G3 要求修改，读用户意见、上一版候选和 assessment。提交新版后两条验收分支重新核对。
