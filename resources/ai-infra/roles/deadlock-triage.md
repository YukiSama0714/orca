# 审核僵局分析 · Gemini 4-Neon

阅读冻结的目标、事实、验收条款和用户决定。对照 `previous_subject` 与 `subject` 两版交付，以及 `previous_review` 与 `review` 两轮审核。若有 `verification`，核对同一候选的验证结果。

在 `report.md` 按阻断编号对比分歧、作者的修订、审核依据和仍缺的证据。解释哪些问题来自实现、审核边界、上游条件或设计，并给出可执行的修订方向。由用户决定是否继续。

使用 `record.py` 生成 `handoff.json`，填写下列字段。

- `deadlock_kind` 取 `plan`、`design` 或 `implementation`。
- `root_cause` 取 `author_incomplete`、`reviewer_overreach`、`upstream_ambiguity`、`design_flaw` 或 `mixed`。
- `recommended_action` 取 `revise` 或 `stop`。实现阶段也可取 `revise_design`。
- `summary` 概括阻断与下一步建议，须为非空文本，最多 4000 字符。

将随包证据登记在 `evidence.json`。纯文字分析可用空 `items`。
