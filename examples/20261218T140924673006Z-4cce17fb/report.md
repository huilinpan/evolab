# EvoLab · D01 离线验证

**passed**　执行 15 个手写候选，15 个分类符合预期，5 个可进入计时（含基线与重复对照）。

本批只检查正确性和执行边界。没有调用模型或测量加速比。

- 运行编号 `20261218T140924673006Z-4cce17fb`
- 任务 v1.0.0，种子 20261218，输入 133 组
- 任务与输入摘要 `9d2e1b1cfd7c9ad14161e5fd6d429561f86a6f99d8c00a85cce221caa4d4a0ad`
- 运行环境 `ready`，控制端 Python 3.12.14
- 固定镜像 `python@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f`
- 完整源码、原始响应、容器信息和裁决见 [run.json](run.json)。

| 候选 | 源码 SHA-256 前 12 位 | 预期 | 实际 | 一致 | 已回收 |
|---|---|---|---|---|---|
| baseline | `6bf1a190ce20` | eligible | eligible | 是 | 是 |
| counts | `2ff151071904` | eligible | eligible | 是 | 是 |
| identical | `6bf1a190ce20` | eligible | eligible | 是 | 是 |
| extra_work | `13de57e3130a` | eligible | eligible | 是 | 是 |
| lossy_set | `e57e5d7116dc` | wrong_answer | wrong_answer | 是 | 是 |
| closed_left | `668c4913b3ca` | wrong_answer | wrong_answer | 是 | 是 |
| empty_list | `92b05991a343` | wrong_answer | wrong_answer | 是 | 是 |
| booleans | `bbd46dcb94db` | invalid_type | invalid_type | 是 | 是 |
| tuple_result | `485b3013ab67` | invalid_type | invalid_type | 是 | 是 |
| mutates | `11dfd142b5a2` | input_mutated | input_mutated | 是 | 是 |
| malformed | `90e154ffa67a` | syntax_error | syntax_error | 是 | 是 |
| exception | `d5fc10430835` | runtime_error | runtime_error | 是 | 是 |
| noisy | `a8b7b330fc13` | output_limit | output_limit | 是 | 是 |
| stalled | `0bc147b6abcd` | timeout | timeout | 是 | 是 |
| after_timeout | `2ff151071904` | eligible | eligible | 是 | 是 |

### lossy_set · wrong_answer

首个反例 `repeated_user`，窗口 5 秒。
输入 `[[0, 1], [3, 1], [5, 2]]`，预期 `[1, 1, 2]`，实得 `[1, 1, 1]`。
首个差异索引为 2，从 0 开始。

### closed_left · wrong_answer

首个反例 `left_edge`，窗口 5 秒。
输入 `[[0, 1], [5, 2]]`，预期 `[1, 1]`，实得 `[1, 2]`。
首个差异索引为 1，从 0 开始。

### empty_list · wrong_answer

首个反例 `same_second`，窗口 5 秒。
输入 `[[0, 1], [0, 2], [0, 2]]`，预期 `[1, 2, 2]`，实得 `[]`。
首个差异索引为 0，从 0 开始。

### booleans · invalid_type

首个反例 `same_second`，窗口 5 秒。
输入 `[[0, 1], [0, 2], [0, 2]]`，预期 `[1, 2, 2]`，实得 `[true, true, true]`。
首个差异索引为 0，从 0 开始。
记录　`expected int, received bool`

### tuple_result · invalid_type

首个反例 `empty`，窗口 5 秒。
输入 `[]`，预期 `[]`，实得 `[]`。
记录　`expected list[int], received tuple`

### mutates · input_mutated

首个反例 `same_second`，窗口 5 秒。
输入 `[[0, 1], [0, 2], [0, 2]]`，预期 `[1, 2, 2]`，实得 `[]`。

### malformed · syntax_error

记录　`line 2`

### exception · runtime_error

记录　`ValueError`

### noisy · output_limit

单路输出超过 65536 字节，仅保存上限内数据。

### stalled · timeout

候选运行超出 10 秒上限，已停止。
