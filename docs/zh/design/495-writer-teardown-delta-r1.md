# #495 设计记录 delta r1（实现裁定）

> 基线：`2ccf647`；冻结设计 `495-writer-teardown-v1.md` 与设计提交 `b28b14f` 未改动。本文件只**追加**实现期由 main 裁定的四处偏差与 §9 的核对结果，不覆盖原判词链。
> 理论锚：**不借用（工程控制面）**。

## R1 — 私有句柄分两类：属主声明（claim）与 #493 的两页副本（open_private）

冻结设计 §3 写「`get()` 拒绝已 pin 的私有句柄」。**逐字实现会删掉 #493 的既有 pin**：`tests/test_score_store.py::test_seed_thread_public_calls_resolve_to_its_own_handle` 要求种子线程在 `close()` 之后仍能从自己持有的句柄回答一次公共读。S1 明确禁止改动既有 pin。

**裁定**：私有句柄按语义分成两类，二者都不在池的登记表里：

- `claim_thread()`：长寿命写者声明自己拥有的句柄；池关闭后**拒绝**该线程的下一次 store 调用，先清 pin、在调用线程内关闭，再抛 `ProgrammingError`（AC2/AC3）。
- `open_private()`：`#493` 的两页副本；它被要求停止后只完成当前页、不再开始下一页，因此关闭后仍可回答自己的读。**语义不变。**

#495 的目标写者全部走 claim 路径；`open_private` 的残余仍按 #493 的裁定（至多一个 insert-only 页事务在 close 后落地）。两条路径的 AC 与变异各自独立。

## R2 — claim 是声明，句柄在首次 store 读时打开

冻结设计 §3 写「持有到线程结束」，§5 写「线程入口 claim」。**裁定**：claim 在（writer 线程的）入口声明所有权，句柄在该线程**首次 store 读**时打开并从此属于它，直到线程释放。

理由有二：

1. 每个 worker 预开三个连接（graph/meta/scores）在真实 home 上给启动增加约 40 ms，而其中多数连接在该次工作里并不需要；
2. 预开把一个**既有**的 eval rig 竞态变成确定失败：`WarmRig` 在 daemon 启动后种入 1.7e9 基线的 chunk，若启动 sweep 在其后落地，sweep 会合法地衰减前两个 chunk，`test_eval_warm_harness` / `test_eval_rescue_calibration`（5 条，基线绿）转红。按需打开后，启动 tick 仍在种入前完成，5 条恢复绿。

**保证不变**：写者从**第一次 store 调用**起，句柄就是它自己的，任何收尾线程都关不到；如果池在它首次读之前已关闭，它得到的是普通的 closed-pool 错误——与拒绝路径对写者的可观测结果相同。该偏差已如实上报，不冒充「入口即打开」。

## R3 — `MemoryService.close` 的宿限可测

`close(*, flush_timeout=15.0, join_timeout=10.0)`：默认值不变，只为让「有界」可被测试证明，不引入 25 s 的测试。`memory.close()` 在 lifespan 中改走 `asyncio.to_thread`，既有位置不变。

## R4 — AC7 的屏障点

`traverse` 在第一条语句前就解析出自己的句柄，因此「停在写者自己的句柄上」只能停在连接的取值口 `_HeldHandleGraphPort`。若驱动改变读次数，该测试会**响亮失败**（设计使然），而不是静默错过窗口。

## §9 四项的核对结果

1. **sqlite 双 close**：已由 `tests/test_threadlocal.py::test_closing_an_already_closed_connection_is_a_noop` 钉为 no-op；拒绝路径仍不依赖它（先清 pin，再关一次）。
2. **lancedb 并发提交**：`lancedb_embedded.py` 的 `close()` 是空实现（库侧无客户端句柄），无可关闭对象。记为**代码事实**，不声称有行为测试。
3. **uvicorn 收尾在途请求**：**未证明**。按 §4 残余句处理（监听关闭、连接排空、再跑 lifespan 的顺序来自设计 07 §1.3，不是本批实测），不作已证明。
4. **chunk 重放幂等**：由既有 `test_crash_replay_of_host_history_is_absorbed_and_never_duplicated` 覆盖（同尾重放与重启后均零新增）。

## 实现席上报的域外发现（已转 issue，不在本批）

- `WarmRig` 与启动 decay sweep 的竞态（基线绿只因启动 tick 赢得赛跑）——rig 侧需要新鲜基线或禁用 decay。
- `MemoryService.close()` 的 15 s + 10 s 未计入设计 07 的收尾预算（≈9 s），wedge 的 reinforcer 可让该步独占 25 s——需要一次预算裁定。
