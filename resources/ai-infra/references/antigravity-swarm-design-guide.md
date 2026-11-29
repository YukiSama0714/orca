# Antigravity Swarm 协作设计指南

## 适用范围与授权

本阶段已显式授权使用原生 `swarm` 工具（等价于用户调用 `/swarm`）。仅用于方案设计与交叉审校，不替代 `AGENTS.md`、`assignment.json`、`inputs/role.md` 或任何烟测与证据规则。

## 精简编制（2–3 名只读成员）

按方案复杂度拉起 2 至 3 名只读成员，全部使用 `workspace:"inherit"`：

- `architect`：通读冻结输入与授权源码，提出核心架构、状态归属、接口契约及 `bench.py` / `verify.py` 设计草案。
- `critic`：专门挑刺与证伪，逐项核对验收标准、护栏、边界条件、性能假设与 `inputs/references/` 清单，暴露漏洞并给出替代权衡。
- `checker`（可选，仅当方案复杂或包含严格脚本合同时拉起）：对照 `assignment.json`、`inputs/role.md` 与 `inputs/references/benchmark-checklist.md`，核对脚本边界、证据项和 `handoff.json` 必填字段。

若本单为审核退回后的定向修订（`continue_from`），只拉 1 至 2 名成员聚焦复核全部 blocker 即可。禁止创建 `monitor` 或 `narrator`。

## 启动与消息板节奏

1. 首回合先通读本单核心输入，再通过 `swarm{action:"add", name:..., workspace:"inherit", brief:...}` 并行派发成员；未有明确必要时直接继承当前模型。
2. **首回合派发后直接结束本回合（不要再调用其他工具）**，让系统在下一回合加载 `read_board`、`post_message`、`swarm_wait` 并在成员回报后以 `[swarm]` 自动唤醒。
3. 后续回合用 `read_board` 审阅结论；仅在存在实质分歧或未解风险时用 `post_message` 发起最多 1 至 2 轮追问并用 `swarm_wait` 挂起等待，切勿循环轮询。

## 文件归属、烟测与收尾

- **成员严格只读**：所有成员不得修改项目源码仓库，不得直接写入任务目录 `out/`，不得执行正式计时性能测量，也不得发送 `worker_done`。
- **协调器独占写入与烟测**：由你汇总并裁决成员意见，统一撰写 `out/report.md`、`out/handoff.json` 及 `out/bench.py` / `out/verify.py`，按本单要求完成烟测（含远端 `remote_experiment.py smoke`）并运行 `evidence.py`。
- **提交前强制清理**：调用 `record.py` 发送 `worker_done` 之前，必须对每一名已创建的 swarm 成员执行 `swarm{action:"kill", name:...}`，并确认 `out/` 中无任何临时或多余文件。
