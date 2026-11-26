# 原地资源调整与容器生效核验庭

# 项目生成提示词：原地资源调整与容器生效核验庭

面向容器容量与节点运行时团队，实现一个离线可运行的云原生业务控制台。场景：不中断 Pod 地改变资源上限时，平台需要证明配额、节点预留和实际容器限制一致。边界：使用本地运行时回执和 cgroup 快照，不修改宿主机资源限制。

使用 Python 3.11+ 标准库、SQLite、unittest；提供 `python -m resizecourt` 单命令 CLI。每个命令以 SQLite IMMEDIATE 事务写入业务状态与不可变原始事件；相同业务身份和相同内容幂等，冲突内容拒绝；回放要从原始事件重建所有业务表并逐表比较。



三个独立命令：`python -m resizecourt request --db state.sqlite --fixture fixtures/request_normal.json`, `python -m resizecourt capacity --db state.sqlite --fixture fixtures/capacity_normal.json`, `python -m resizecourt runtime --db state.sqlite --fixture fixtures/runtime_normal.json`。
回放 `python -m resizecourt replay --db state.sqlite`；测试 `python -m unittest discover -s tests -v`。

### Verified node allocation samples

After a resize is effective, its active reservation conservatively counts against node capacity until an `allocation-sample` names that request in the absolute allocation. Send the event on `capacity` with `node`, a newer `generation`, `cpu`, `allocated` and `included` request IDs. Only local completed requests can be absorbed. Later samples carry forward their IDs, and cannot reduce allocation below their absorbed growth. Pending claims enter review when the sample replaces the node generation. Legacy `node` events still work before the first reconciled sample. See `fixtures/allocation.json` for a full offline run.

### CPU workload validation

An opted-in resize has a `request workload-profile` with a required work count and a deadline in local scheduling ticks. After dispatch, `runtime workload-probe` runs a deterministic queue against available tick capacities, arrivals and the requested container CPU limit. `observe-limit` requires a matching proof for the same runtime order and node generation. Requests without profiles keep their existing contract. The fixture `fixtures/workload.json` contains a short run and a successful proof before final observation.

### Synthetic CPU charges

Publish adjacent tenant tariffs with `rates tariff-publish`; each specifies integer units per extra CPU per tick over a half-open interval. `charge charge-post` only accepts effective requests with complete tariff coverage and rejects overlapping charge periods for a request. Each time slice records its applied tariff. `charge charge-reverse` issues one linked negative entry while keeping the original charge. Run `fixtures/charges.json` for an offline example.

### Customer deadline trials

`service trial-run` replays synthetic customer jobs under an observed resize's old and new CPU limits against the same supplied per-tick capacity trace. Jobs enter in arrival and ID order. Within a tick the FIFO queue shares the CPU budget until it is spent, then continues at the next tick. The command returns both completion ticks and whether each job met its deadline. It preserves unfinished jobs as null completions. Run `fixtures/service.json` for an example with a before-and-after runtime observation.

### Synthetic CPU offer purchasing

`offers offer-price` prices a fixed future CPU interval at the purchaser's published tariffs without a resize request. Quotes require coverage for the full interval and retain their price lines. An `offers budget-open` event establishes the purchaser's local credit balance. `offers offer-buy` purchases one matching quote and consumes the corresponding balance. The resulting offer is a procurement record, with no effect on node admission. Run `fixtures/offers.json` for a full example.

### Synthetic board cooling checks

`power power-sample` records consecutive integer heat input observations for a named synthetic test board. `thermal cooling-check` replaces forecast ticks with measured values where available, simulates an integer temperature trajectory under an explicit fan schedule, and records the first-class limit decision. The cooling model has no connection to any real device. See `fixtures/thermal.json`.
