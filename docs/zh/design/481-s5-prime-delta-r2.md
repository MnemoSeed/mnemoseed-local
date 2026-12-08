# S5′ 设计 delta r2：S5c/S5e 实测与两处口径更正

> 基线：`481-s5-prime-v1.md`（`d153423`）、`481-s5-prime-delta-r1.md`（`d6f70ee`）。本文件追加 S5c/S5e 的实测、对 §3「权重数组」与「≤1 s 陈旧」两处措辞的更正。冻结正文不重写。

## R7 — 进程内副本是**完整 `ChunkScore`**，不是两列权重

v1 §3 写「权重数组」。实测落地必须是 `chunk_score` 的**六个列**（`chunk_id, decay_weight, last_reinforced, hit_count, last_hit_at, reinforce_count`）：`get_many` 的契约返回完整 `ChunkScore`，而它不只被排序消费（迁移覆盖率审计、`eval` 也读它）。两列副本会把 `hit_count`/`last_hit_at`/`reinforce_count` 静默答成 0。

代价实测：**260–269 B/行**（21,894 行 = 5.43–5.61 MiB），一次全表重建一条 `SELECT`（无 `IN` 列表）。

## R8 — 「≤1 s 陈旧」约束的是**外来**写

v1 §3 要求「本进程自己的写增量维护」。裁定：本进程自己的写**立即折入**副本（copy-on-write），`REBUILD_INTERVAL_S = 1.0` 的 ≤1 s 界只约束**另一个连接/进程**的写——这正是 `change_seq` 存在的理由。实测：外来写在 0.999 s 内可见；序列不动时 60 s 内 0 次计分表语句。

实测收益（合成同规模 fixture，QA 独立复现）：全准入集 `get_many` **76.2 → 3.35 ms（22.7×）**；80-id 窗 **0.250 → 0.017 ms**；一次重建 **57 ms**；带重建的 join 62–65 ms。

**规模衰减必须记录**：170k 行时副本 38.9 MiB，`get_many` **762 → 92 ms（8.3×）**（表侧每次调用建 O(N) 字典，收益随规模衰减），一次重建 582 ms。**S5e 单独在 170k 达不到 AC-5b 的 store ≤10 ms**；那属于 S5d 与 S5h。任何引用「22×」的地方必须同时给出规模。

## R9 — 计数口径与绕过面

- `change_seq` 计的是**事务**，不是被改的行数：`delete_scores` 里找不到的 id、完全冲突的 `record_new` 也会自增一次（无害，最多触发一次多余重建，但文档措辞如此）。
- 直接写 SQL 的调用方绕过计数器。产品路径没有（全仓 `chunk_score` 的写只在 `score_store.py`），但若干测试这么做——模块文档必须写明，否则后来者会追一个「神秘陈旧读」。
