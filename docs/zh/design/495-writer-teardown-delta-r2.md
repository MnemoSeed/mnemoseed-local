# #495 设计记录 delta r2（QA 修复轮）

> 基线：`3dda107`（设计 v1 `b28b14f`、实现 `f072486`、裁定 r1 `3dda107`）；修复本轮 `ac52d48`。冻结设计未改动；`07-durability-and-reliability.md §4.1` 已同步。理论锚：**不借用（工程控制面）**。

## R5 — `MemoryService.close()` 的哨兵必须走有界队列（BLOCKER F1）

独立 QA 用「队列满 64 + worker 停在写里」实测：`close()` 的阻塞 `put(None)` 5 s 不返回，daemon lifespan 收尾会永久挂住——这正是本批要修的「被放弃写者」状态，而 r1 R3 的「有界」被这条路径证伪。

**裁定**：`close()` 的收尾改为

1. 有界 `_flush_reinforcement(flush_timeout)`；
2. 若仍有排队项，**丢弃并计入** `_reinforce_dropped`，再用 `put_nowait(None)` 放哨兵（最多重试 3 次，应对竞态入队）；
3. 有界 `join(join_timeout)`；
4. join 后清点竞态残留（丢弃并计数），若队列里还有哨兵则**放回**，使稍后解冻的 worker 能取到哨兵退出并释放自己的句柄。

上界因此是 `flush_timeout + join_timeout`（默认 15 s / 10 s，**不变**）；`close()` 末尾还会调用 `retriever.close()`，其自身宿限为 `RETRIEVER_CLOSE_TIMEOUT_S = 2.0`，严格最坏情况要把这 2 s 计入。AC4 新增「队列填满 + worker 停写」的用例；**让「移除丢弃步骤后仍用阻塞 `put`」的变异红**（实测如此）。单独的 `put_nowait`→阻塞 `put` 变异在丢弃步骤仍存在时**不会红**（丢弃已腾出空位）；`put_nowait` 的承重场景是「丢弃与放哨兵之间被竞态重新填满」，目前没有测试模拟，如实记录。用例用受监视线程 + `finally` 释放闸门，不得挂住套件。

## R6 — `mnemoseed-scan-*` 是已知残余，写者集合不因本批而完整（F5）

`daemon/ingest.py` 的 `scan_executor`（`mnemoseed-scan-*`）是模块级单例，导入期创建、早于任何 store 栈，无法取得 per-thread 属主，且从 `up` 到进程结束都不关闭。它执行 `MemoryService.note_user_prompt` 的只读 store I/O；实测只触及向量与评分池（评分经 `ScoreReader` 覆盖层），图/元数据池 0 次调用。因此：`close_all()` 可能在其只读语句在飞时等待（QA 实测约 20 s 的一次），或在其被放弃后短暂持有该池的 pooled 句柄。

**裁定**：如实记为残余（已写入 07 §4.1），不声称写者集合完整；不把模块级 executor 改造成 per-submit scope 塞进本批。是否给它一个可关闭的生命周期，另立 issue 裁定。

## R7 — 测试 fixture 的 track 守卫（F4）

设计 v1 S4 要求「测试 fixture 的关闭顺序守卫 + 无存活 `mnemoseed-track-*` 断言」，首轮只落在新测试里，共享 fixture 与 14 处无 scope 的 retriever 仍可复现 issue 点名的崩溃类（QA probe：停住的读 + 先关 retriever 再关 graph → `ProgrammingError`）。

**裁定**：新增 `tests/track_support.py`（`TrackRetrievers`、`HeldHandlePort`、`track_threads`）。4 个共享 stack fixture 把 retriever 绑定到 claim scope，teardown 时**先关 retriever、断言无存活 track 线程，再关 store**；14 处直接构造点改走 `TrackRetrievers`。新增回归用例用共享 fixture 配置复现 QA 的探针。测试支撑代码不属于产品面。

## R8 — QA 指出的 oracle 空洞已补

- **F2**：`release_thread_claim` 的 close 用「释放后 unlink 数据库」钉住；删 `conn.close()` 必红。
- **F3**：`test_daemon` 在真实 app 上断言 `drain_lane._executor._scope` 与 `dream_worker._executor._scope` 都是 `stores.claim_private`；删任一处生产接线必红。
- **F5**：07 §4.1 明记 scan 残余（见 R6）。
- **N7**：claimed 线程调用 `open_private()` 现在**响亮拒绝**（`RuntimeError`），不再覆盖 pin 泄漏两个句柄；非 claiming 线程的 #493 种子语义不变。
- **N8**：claim 原子性抽到 `factory.claim_writer_handles`，测试让第二个 store 拒绝并证明第一个已释放。
- **N9**：07 §4.1 修正计数口径——close 丢弃的队列项计入 `_reinforce_dropped`；close 之后**被拒**的在途写只记日志、不计入。
- **N10**：`claim_thread()` 在 `close_all()` 之后抛错的用例已补。

## 全量

修复 tip 全量 **5786 passed / 76 skipped**（修复席）；main 复跑结果见状态记录。QA 报告的一次冷跑 `test_host_adapters_e2e` 失败未在修复轮重现，仍记为**未归因**，不以任何修复声称已消除。
