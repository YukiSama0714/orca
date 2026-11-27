# FCFS cancellation microbenchmark

Use the public vLLM FCFS queue from the pinned source manifest. On CPUs, compare A (remove_requests with a singleton) against B (remove_request) when the same request is known to reside in the queue exactly once. Run the empty, missing and duplicate cases separately and record exceptions and survivor identity/order. A change that alters these cases cannot be described as a generic replacement.

The formal experiment measures the head, middle and tail at queue lengths 128 and 4096. Recreate the input for each operation. Warm each cell at least three times, then collect 15 paired samples alternating AB/BA. Preserve the paired nanosecond timings, warm-up records, input hashes, queue state checks, environment and native run/task/dispatch identity in results.json. There are 90 paired samples per formal run. Smoke is untimed. Both baseline agents use the independently approved script. GPU budget is zero.

The template reports the number of large-queue positions where both runs show A/B ≥ 2 and A − B ≥ 10,000 ns, whether B adds ≤ 2,000 ns in every small-queue case, and whether each large-cell A or B median changes by ≤ 30% between runs. These screening values describe this fixture. User criteria at G1 determine the project decision. Select a general vLLM run when changing the sampled queues, semantics or experiment protocol.
