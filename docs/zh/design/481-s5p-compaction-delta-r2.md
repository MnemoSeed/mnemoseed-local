# S5p 设计 delta r2：自动周期内的 prune 与读者 503 契约

> 基线：`481-s5p-compaction-v1.md`（`c16f14e`）、`481-s5p-compaction-delta-r1.md`（`71320aa`）。S5p2 的 delta QA 判 CLOSABLE，并指出：只做 attended prune，自动路径在每次触发后约 192 次非追加提交就会再次被 T2 关掉。本文件冻结 S5p3 的追加决定；不重写正文。

## R5 — 自动周期在闸门内同时 prune

`maintain(prune=True)` = 一次 `optimize(cleanup_older_than=timedelta(0), delete_unverified=False)`（v1 §7 已裁定「一个动词 `maintain(prune=)`、两种许可」）。自动循环在 T1∧T2∧T3 成立时调用 `prune=True`，因此每次触发都把深度重置到 ~2，循环自持；越出 T2/T3 的 home（真实首次迁移）**仍然**只记 `maintenance_due_manual`，由 attended `--prune` 处理。

安全前提（v1 §4 全部成立才允许）：

- 最新版本与活行永不删除；被删的只有旧版本。
- `MIN_CYCLE_SPACING_S = 20.0` > `2 × READ_WINDOW_MAX_S`（8.99 s，v1 §4 引用 #472 §6.4），一次 cycle 不可能落进另一个 cycle 的读者窗口。
- 读者在窗口内被删版本时走 R6 的 re-pin/503，不返回空集。

## R6 — 读者契约的精确形状

`snapshot_read` 取 `self._table.version` 后 `open_table(version=...)`。prune 会让该版本消失，所以：

- 读取失败（版本不存在/文件消失）时**重 pin 一次**：重读 `self._table.version` 并重开；成功后按新版本读完。
- 重 pin 仍失败 ⇒ 抛类型化 `SnapshotPinLost`（存储层异常），**绝不返回 `[]`**。
- HTTP 边界把 `SnapshotPinLost` 映射为 **503**，`detail` 携带稳定码串 `recall_snapshot_unavailable`（沿用仓库 `HTTPException(status_code=..., detail=str(exc))` 的形状）。
- 覆盖两个读点：召回侧（`retrieve/assemble.py` 的 `snapshot_read` 调用）与 `dream/snapshot.py` 的 `_capture`（v1 §4 明确要求同一读点）。
- 自动与 attended 路径的 prune 都受此契约约束（prune 不知道读者是谁，也不等待）。

## R7 — `--prune` 继承更严的闸门，并加固记录

- `maintain --prune` 是**破坏性**动作，继承 S5p1 的严格闸门（#512 N3）：服务必须 off，且基于 `endpoint.json` 记录判定；`/healthz` 能答就拒绝，记录不可解析也拒绝（fail-closed）。
- **#512 N2**：守护进程的 `endpoint.json` 在 teardown **最后**清除（stores 关闭之后），不可解析的记录按「未知」拒绝，不按「不存在」放行。
- **N3 残留（已记录）**：闸门里「`/healthz` 能答」这一半仍是**记录中介**的——若 `endpoint.json` 被带外删除而守护进程仍活着，`--prune` 会放行。带外删记录等于让产品误判自己没在运行，本片不做独立活体探测；需要时由后续切片裁定。
- `--prune` 先打印预估（可回收版本数、当前深度），再执行；结果写入 `maintenance` 状态与 `/healthz`（`pruned_at`、`versions_before/after`、`reclaimed_versions`）。
