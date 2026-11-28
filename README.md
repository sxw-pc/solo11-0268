# 原地资源调整与容器生效核验庭

# 项目生成提示词：原地资源调整与容器生效核验庭

面向容器容量与节点运行时团队，实现一个离线可运行的云原生业务控制台。场景：不中断 Pod 地改变资源上限时，平台需要证明配额、节点预留和实际容器限制一致。边界：使用本地运行时回执和 cgroup 快照，不修改宿主机资源限制。

使用 Python 3.11+ 标准库、SQLite、unittest；提供 `python -m resizecourt` 单命令 CLI。每个命令以 SQLite IMMEDIATE 事务写入业务状态与不可变原始事件；相同业务身份和相同内容幂等，冲突内容拒绝；回放要从原始事件重建所有业务表并逐表比较。



三个独立命令：`python -m resizecourt request --db state.sqlite --fixture fixtures/request_normal.json`, `python -m resizecourt capacity --db state.sqlite --fixture fixtures/capacity_normal.json`, `python -m resizecourt runtime --db state.sqlite --fixture fixtures/runtime_normal.json`。
回放 `python -m resizecourt replay --db state.sqlite`；测试 `python -m unittest discover -s tests -v`。

### Verified node allocation samples

After a resize is effective, its active reservation conservatively counts against node capacity until an `allocation-sample` names that request in the absolute allocation. Send the event on `capacity` with `node`, a newer `generation`, `cpu`, `allocated` and `included` request IDs. Only local completed requests can be absorbed. Later samples carry forward their IDs, and cannot reduce allocation below their absorbed growth. Pending claims enter review when the sample replaces the node generation. Legacy `node` events still work before the first reconciled sample. See `fixtures/allocation.json` for a full offline run.

### In-place swap orders against a synthetic device

The runtime can rebalance two running groups (`X`, `Y`) over physical pairs `a`/`b`/`c` plus a staging pair `s` without dropping either group's probe traffic. The synthetic device is an independent durable library (`resizecourt/device.py`, its own SQLite file): the court may only read the real masks, replace one group at a time and run one probe round.

`capacity` opens the order with `swap-open` (binding the device path and the target board) and the staging owner signs a borrow contract via `slot-borrow` / `slot-return` / `slot-withdraw`. Every `runtime` `mask-replace` is gated on a tokenized real device read: each group keeps at least one runnable pair, physical pairs stay exclusive on the real masks, and any instruction still queued on the device (including an unanswered `unknown` write or an old write queued before a disconnect) blocks the move until it is drained (`recover`) or fenced at the device (`fence`). A new console event id cannot rewrite an unfinished device entry. `probe-send` records insert-only receipts attributed to the group that actually answers; `swap-complete` requires a successful probe on the actual target masks and the staging pair returned. See `fixtures/swap.json` for the instruction-by-instruction run and `tests/test_swap.py` for the queued-old-write restart variants, lost-response recovery and replay-without-device-writes.
