# 推理引擎正确性与热路径审码

## 按改动面选择四层正确性检查

| 层级                | 适用改动                               | 检查                                                                                                                                                     |
| ------------------- | -------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| L1 算子与数值       | Kernel、Attention、量化                | 以 PyTorch Eager 或 SDPA 为参考，用 `torch.allclose` 对齐输出，记录 FP16、BF16 或 FP8 各自的比较容差。                                                   |
| L2 Raw logprobs     | 模型、Attention、采样、量化            | 在温度变换和惩罚前提取 raw logprobs，用 `check_logprobs_close` 与 HF Transformers 等参考实现对齐。                                                       |
| L3 双模式与并发缓存 | KV Cache、RadixTree、Scheduler、Runner | 先用 `--enforce-eager` 跑通，再启用 CUDA Graph 或 `torch.compile` 检查一致性。构造 KV block 碎片、前缀驱逐、抢占和并发 `abort`，核对请求隔离与引用计数。 |
| L4 下游精度         | 量化、模板、解码逻辑                   | 用 `lm-eval` 或 `sgl-eval` 抽样对比 GSM8K、MMLU 等下游任务的精度。                                                                                       |

在 `design` 和 `design_review` 中逐层标记「计划验证」或「不适用（原因）」，仅选目标引擎支持的命令。

在 `implementation`、`code_review` 和 `candidate_verification` 中逐层标记「已执行」「环境不可用（原因）」或「不适用（原因）」。已执行项用 `evidence.py` 登记证据，并在报告中引用工具输出的 Markdown 链接。沿用 `record.py`、`criteria.json` 与 `review_proof_basis` 的现有交付字段。

## vLLM V1 与 SGLang 热路径审码

- Decode 热路径禁止新增隐式 CPU 与 GPU 同步，例如 `.item()`、`.cpu()` 和动态 `nonzero`，以及随请求规模线性增长的 Python 分配。
- CUDA Graph 依赖静态 shape 与缓冲区复用。检查新增动态控制流是否破坏这些条件。
- 对 Prefix Cache 或 RadixAttention，沿 `abort`、抢占、chunked prefill 核对节点引用与物理 KV block 分配和归还是否守恒。
- vLLM V1 遵循 `vllm/v1/core/` 的统一调度与执行解耦，保留 raw logprobs 语义。SGLang 检查 overlap scheduler 异步缓冲区的读写竞态。
