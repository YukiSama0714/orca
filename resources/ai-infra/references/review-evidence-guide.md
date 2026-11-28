# 审核发现的证明

对照冻结的 `subject_sha256` 审核当前版本。保留稳定的发现 ID，并写清触发条件、后果和复核办法。

## 选择 `basis`

- `executed` 表示已执行检查。`proof` 写实际 `command`（最多 500 字符）、整数 `exit_code`、`observed`（最多 1500 字符）和包内 `evidence_id`。
- `static_contradiction` 表示可直接核对的矛盾。`proof.location` 写冻结文件的行号或报告小节（最多 300 字符）。`proof.contradiction` 写违反的具体条款（最多 1500 字符）。
- `unverified` 表示线索，只能提交为建议。建议也可省略 `basis`。两种情况都省略 `proof`。

阻断项必须有 `executed` 或 `static_contradiction` 证明。登记证据原件，并用包内 ID 引用。代码审核可引用记录实际运行结果的附件。

## 烟测失败与环境中断

脚本或方案缺陷导致烟测失败时，保存实际命令和退出码。用 `changes_requested` 交 `executed` 阻断项，`evidence_id` 写 `reviewer-smoke`。证明里的命令和退出码要与 `smoke-log.json` 一致。

环境不可用且没有已证实的业务阻断时，在 `handoff.json` 写 `verdict` 为 `smoke_unavailable`，保留完整任务和被审版本身份，填写非空的 `operational_reason`（最多 1000 字符）。在 `smoke-log.json` 写 `status` 为 `not_run` 并填写 `reason`。用正常的 `worker_done` 结单，由协调器安排技术补件。

若已核实静态矛盾，可以提交 `static_contradiction` 阻断项。未执行的烟测记录只能说明原因，不能证明已运行的命令。

## 复审沿用原编号

- `closed` 只在 `resolutions` 写编号和关闭理由。
- `still_open` 和 `reopened` 同时更新 `resolutions` 与当前 `findings`，并提交针对当前版本的证明。
- 历史阻断项保留原 ID 和阻断身份。发现新的建议时使用新的 ID。
