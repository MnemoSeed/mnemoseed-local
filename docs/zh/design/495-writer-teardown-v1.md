# 有界放弃写者的句柄所有权（issue #495）— 设计记录 v1

> 状态：**设计门 CLOSABLE**（2026-12-06，独立 design QA 两轮：SHIP-WITH-ADJUSTMENTS → QUALITY-CLOSABLE）。基线 `2ccf647`。
> 理论锚：**不借用（工程控制面）**。本设计是并发/生命周期控制面修复（句柄所有权、有界收尾、WAL 原子性），不引用任何神经科学或心理学规律，也不应在本文件或 PRD 中出现这类引用。

## 1. 问题

后台写者只在 deadline 前被等待，超时即**放弃**；被放弃的线程可能仍停在 store 写事务内部，而 `stores.close()` 会从**另一个线程**关闭它正在用的连接。已观测的失败形状是原生访问冲突（`0xC0000005`），不是可捕获异常。`#493` 只对种子线程做了结构性排除（`open_private()`），其余写者仍依赖顺序 + 超时。

写者与关闭路径（QA 逐条追踪）：

| # | 写者 | store / 写入 | 关闭路径 |
|---|---|---|---|
| 1 | sweeper executor worker | graph `batch_update_weights`、scores `apply`、meta `audit_append`/`set_config` | `app.py:1263` → `sweeper.close` → `daemon_executor.close` 放弃 |
| 2 | `DrainLane` worker | vector `upsert_chunks`/`update_chunk_state`、scores `record_new`/`apply` | `app.py:1291` → `lane.stop` → 放弃 |
| 3 | dream chain | lancedb + vector/meta | `app.py:1272` → 放弃 |
| 4 | **reinforcement worker（每次召回都写）** | scores `apply`、graph 节点写 | `memory.py:816-835`：flush → sentinel → `join(10)` → 排空残留 |
| 5 | `mnemoseed-track-*` | graph `traverse`、vector 读 | `retriever.close()` 有界放弃；fixture 的 `graph.close()` 与之竞态 |

## 2. 不变量（不得削弱）

1. 收尾**绝不挂起**（F2 根因）：只允许有界等待，不允许无 deadline 的 join。
2. 任何线程不得在别的线程已关闭的句柄上执行（原生崩溃类）。
3. WAL 原子性：被放弃的已完成写是一致的；半写事务必须回滚。
4. 进程内测试必须能在 Windows 上关闭并重开同一个临时 home；泄漏的句柄不得阻塞重开。
5. score store 的 `close()` 是 daemon 收尾与测试共用的池级闸门；改变其契约必须显式论证并同步文档/测试。

## 3. 机制：B+（owner-private 句柄 + 关闭后准入拒绝 + 属主自释放）

**选定。** 每个长寿命写者线程为它写入的每个 sqlite 池取得**属主私有**句柄（既有 `open_private()`，`_threadlocal.py:56-73`），持有到线程结束，并在自己的 `finally` 中释放。`close_all()` 因此**按构造**只会关闭非长寿命写者的句柄（私有句柄不在 `_open` 中）。

两个补强使它满足「关闭后不再开始新操作」：

- `ThreadLocalConnections.get()` 在池已关闭时**拒绝已 pin 的私有句柄**：先在**调用线程内**清空 `self._local.conn` 再 `close()`，然后抛 `sqlite3.ProgrammingError`。这既把「关闭后无处可停的写」变成「该写者的下一次 store 调用立刻报错」，也当场释放 Windows 锁。
- `open_private()` 在池已关闭时拒绝（已有行为）。

**被否方案**：

- **A（按 owner ident 拒绝关闭）**：句柄会泄漏到 wedge 线程整个生命周期，阻塞 Windows 重开临时 home；而 `close_all()` 是唯一释放路径。为保住不变量 2 而破坏不变量 4，不可接受。
- **C（写租约门）作为主机制**：在有界放弃语义下不健全——放弃时租约仍在，等于重新制造跨线程关闭。健全版仍需 B 兜底，且在每个 port 方法上加租约，收益为零。KISS 否决。
- **D 单独使用**：无法证明不 wedge（F2 的存在正是因为它可能 wedge）；`DreamWorker.stop()`/`HybridRetriever.close()` 本身就有意按 deadline 放弃。只保留既有的**顺序**（`app.py:1263,1267,1272,1291,1300`）。

## 4. 残余（逐字，必须出现在实现与文档中）

> `close()` 保证 `close()` 返回后不再**开始**任何 store 操作，但不保证没有操作**完成**：已经在写者属主私有句柄上在途的那一次写入可能随后落地，要么整体提交、要么不提交（WAL）。逐写者的影响有界且已记录——sweep：单调衰减在下一轮重算；drain：评分播种退化为读侧默认值；dream：journaled snapshot 重启后重新恢复；reinforcement：丢失一次回弹步；track：被放弃的读在其线程退出前持有 Windows 锁。

## 5. 逐写者覆盖

| # | 写者 | 机制 | 残余 |
|---|---|---|---|
| 1 | sweeper worker | 线程入口 claim 私有句柄；`finally` 释放 | 一批写可能在 close 后提交：单调衰减、下一轮重算；丢失的游标写使该 profile 下次启动重扫（幂等） |
| 2 | drain worker | 同上 | 在途批次整体提交（WAL）；`seed_new_scores` 可能错过 → 该 chunk 在下次 sweep 前读侧默认值；未 drain 的轮次由 B2.2 宿主侧重放吸收 |
| 3 | dream chain | sqlite 私有句柄；lancedb 无需（`close()` 是 no-op） | journaled snapshot 重启恢复 |
| 4 | reinforcement worker | 线程启动即 claim；`finally` 释放；close 后下一次调用抛错并自释放 | 丢失一次回弹 = 下一次 sweep 前权重偏低一步；已计 usage 不丢（`_reinforce_dropped`） |
| 5 | track worker | 每个 track 线程私有 graph 句柄，worker `finally` 释放；fixture 先关 retriever 再关 graph，并断言无存活 `mnemoseed-track-*` | 被放弃的读在退出前持有 Windows 锁 |

## 6. 验收标准与确定性 oracle

屏障一律用 `threading.Event`，禁止 sleep。

- **AC1** `open_private` 句柄不进 `_open`，且 `close_all()` 后仍可用（属主自用）。Oracle：`tests/test_threadlocal.py` 顺序单测。变异：删除 `_threadlocal.py:71` 的 `self._open.discard(conn)` → 红。
- **AC2** 关闭后的池拒绝一切新操作，**包括**已 pin 的私有句柄。Oracle：`close_all` 后 `store.apply(...)` 抛 `ProgrammingError`。变异：去掉 `get()` 的 pinned 路径关闭检查 → 红。
- **AC3** 属主自释放：`close_all` 后写者下一次 `get()` 先在当前线程关闭自己的句柄再抛错。Oracle：断言异常，且随后文件可删除/可重开。变异：无条件返回 pinned conn → 红。
- **AC4** 每个写者的 close 在有界时间内返回（写者被屏障停住时）。Oracle：沿用 `tests/test_retrieve_hybrid_concurrent.py:447-457` 的有界断言。变异：把有界等待改成 join → 红。
- **AC5** 「停在写内部」：测试专用 seam `_HeldHandle<Store>Port`——取到真实句柄后置 `entered`、等 `gate`、再委托。测试在 seam 停住写者，调用 `close()`，断言：close 在宿限内返回；`gate.set()` 后该次调用**完成**；写者的**下一次**调用抛错。变异：让写者走池化 `get()` → 红（活跃线程下句柄被关 / 原生 AV）。
- **AC6** 收尾后同一临时 home 可重开：close → 进程内 reopen → `count()`。变异：留下一个被追踪的活跃句柄 → Windows 上红。
- **AC7** track 竞态：seam `_HeldHandleGraphStore.traverse` + `retriever.close()` + `asyncio.run(graph.close())`；断言无崩溃，且释放后停住的读成功返回。变异：把 track 读改回 `pool.get()` → 在该屏障上确定性红。（原生 AV 是症状；AC1–AC3 是它的确定性单测 oracle。）

## 7. 切片（同一批，顺序 S1→S5）

- **S1** 池原语 + 模块文档：`storage/drivers/_threadlocal.py`（`get()` 的 pinned 关闭检查与属主自释放、`close_all` 文档），新增 `tests/test_threadlocal.py`。不得改动既有 pin（`test_score_store.py`、`test_cli_daily_run.py` 的相关断言）。
- **S2** claim 面：`storage/factory.py`（`Stores` 上的统一 claim 入口）+ `decay/sweeper.py` 的 worker 入口 + `daemon/memory.py` 的 reinforcement 线程；测试。依赖 S1。
- **S3** drain worker claim + dream 说明；`daemon/app.py` 中 `memory.close()` 走 `asyncio.to_thread`（既有 10 s join 不得阻塞事件循环）；测试。与 S4 相互独立。
- **S4** track 线程：`retrieve/hybrid.py` 的 track 入口 claim / `finally` 释放；测试 fixture 的关闭顺序守卫 + 无存活 `mnemoseed-track-*` 断言。**同批**（机制相同；没有它套件会红）。
- **S5** 文档：`storage/score_store.py` 的 `close` docstring、生命周期的残余表、本设计记录的最终措辞。

## 8. 停规则

- 任何 close 宿限为了通过测试而**抬高** → 停。
- 任何写者因为其 store 调用会**重入另一个线程**而无法持有私有句柄 → 停。
- 不得把「放弃」改成无界等待来换取绿色。

## 9. 实现期必须验证、不得假设的四项

1. `sqlite3.Connection.close()` 的双重关闭是否为 no-op（在 `get()` 中先清空 `_local.conn` 再 close，避免依赖它）。
2. lancedb 的 `close()` 在并发提交下确为 no-op。
3. uvicorn lifespan 收尾时没有在途请求线程（若有，按不变量 1/2 记录残余，不得宣称无写）。
4. chunk 重放幂等性（drain 未落盘时的宿主侧重放）。

未验证项要么由实现测试证明，要么在文档与报告中记为残余；不得写成已证明。

## 10. 判词链

- 设计门 v1：`solution-architect`（`ses_db5e2214dffe…`）→ **SHIP-WITH-ADJUSTMENTS**（B+ 需补关闭后准入拒绝 + 属主自释放；A/C 否决；S4 同批）。
- 冻结确认：同席 → **QUALITY CLOSABLE**，并给出 §4 的逐字残余句与「`get()` 先清 `_local.conn` 再 close」的非阻塞实现指令。
