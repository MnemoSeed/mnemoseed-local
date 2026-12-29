# #481 存储内核：v3 delta（v2 + 本文件的替换即为 v3）

状态：DESIGN_REVIEW。v2 判 **NOT CLOSABLE**，但判词自己写明「第 1-5 项落地后即 CLOSABLE，两个阻塞项都是局部修正、无架构影响」。本文件只列**替换句**；未列出的段落按 v2 原样生效。

## R1（NV1，BLOCKER）— `updated_seq` 删除，改 `score_meta`

替换 v2 §3.1 的建表与那段 `updated_seq` 说明：

```sql
CREATE TABLE chunk_score (
  chunk_id        TEXT PRIMARY KEY,
  decay_weight    REAL    NOT NULL,
  last_reinforced REAL    NOT NULL,
  hit_count       INTEGER NOT NULL,
  last_hit_at     REAL,
  reinforce_count INTEGER NOT NULL
);
CREATE TABLE score_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);  -- seeded_at / seeded_rows / schema_version
```

`updated_seq` 及其索引**删除**：`last_insert_rowid()` 在 `INSERT … ON CONFLICT DO UPDATE` 下不单调，事件表删除后它也没有任何读取者（NV11 同源）。S3 的完整性门从「序列水位 ≥ 行数」改为**计数对计数**：`seeded_rows >= count(source rows)`，`seeded_rows` 由播种在同一事务末尾写入。若将来确有逐写计数器需求，用同一 `BEGIN IMMEDIATE` 内 `MAX(n)+1` 的专用计数表，**绝不用** `last_insert_rowid()`。

## R2（NV2，BLOCKER）— §3.3 第 5/6 步

替换 v2 §3.3 的第 5、6 步：

> 5. **内容去重与 dense 窗口**：先按 `mnemoseed-normalize/1` 的 `text_sha256` 折叠内容相同的拷贝（dense 排序最前的代表），再取 `candidate_k = max(top_k*4, top_k+50)` 个唯一内容候选；有界前瞻 `lookahead_cap = max(candidate_k * 4, 256)` 行，触顶且窗口未满时记录 `dedup_lookahead_exhausted`。文本只做 `chunk_id`+`text` 投影读取，失败 fail-open 回退到 dense 窗口。
> 6. **稀疏词法窗口并集与融合（S5）**：查询 sparse 存在且稀疏权重 >0 时，用 face 的稀疏 CSR 视图（索引、数值、范数及由其派生的按 token 列倒排视图）对完整动态门准入集计算稀疏余弦，取稀疏唯一候选窗口（同 `candidate_k`、`text_sha256` 去重与有界前瞻 `max(candidate_k * 2, 192)`；与 dense 同内容的候选不占新槽并保留融合分更高代表），在融合/截断前与 step 5 的 dense 窗口并集；按 `HybridConfig.fusion_dense_weight` / `fusion_sparse_weight`（默认 0.5/0.5，复现原门控融合）排序取 `top_k`，只水化最终候选并以精确行 sparse 余弦重算相似度。稀疏权重 0 时其余项字节结果不变且与 sparse 禁用一致；sparse 计算/并集/稀疏去重失败时 fail-open 回退到前一版「dense 窗口内 sparse 融合」并记 `sparse_union_failures` 与 ERROR 日志；`sparse_union_added` 记成功新增候选。候选宽度默认 `HybridConfig.vector_top_k=24`（≥3× `top_k=8`）。

v2 把融合放在截断之前是错的：它会让候选集与今天不同，AC-2 在构造上不可达。S5 的修订只对**稀疏词法窗口**在截断前并集；dense 截断本身仍在融合之前，且 S5 明确保留「权重为 0 时该项贡献为 0 且其余项字节结果不变」与 band/scan 同算法同答案。

## R3（B2 残余）— 接缝放在端口读取层，不是调用点

替换 v2 §6 第一条与 slices v2 的 S1 读取接缝描述：

> **接缝位置**：`ScoreReader` 接在**端口读取方法**（`get_chunk` / `search` / `list_chunks` / `snapshot_read`）与 `_to_stamp`（`lancedb_embedded.py:698-740`）这一层，而不是逐调用点包裹。理由是戳记只在 `_to_stamp` 构造，漏列一个调用点就会静默读到冻结值。
>
> **`last_reinforced` 消费者必须进清单**（v2 只列了 `decay_weight`，这是同一失败类深一层）：`decay/sweeper.py:300`（衰减基线——漏了会让**衰减静默停止**）、`decay/rebuild.py:127`、`eval/bridge_sweep.py:182`、`eval/recall_harness.py:423`。
>
> **无需接缝**：`hit_count` / `last_hit_at` / `reinforce_count` 不在 `ChunkStamp`（`schema/stamp.py:85-105`），chunk 侧无读者；`_merge_upsert_row`（`lancedb_embedded.py:175`）的前向携带是无操作。
>
> **B4 残余（S1 交付物）**：`470-golden-corpus-oracle-addendum-v1.md` 的写模式表（`:413-422`，现在把强化写成「`chunks.lance` 两次提交」）、`S1c-1` 语义面（`:432`）与 `S1-K5`（`:444`）必须把 `scores.db` 加进去；重新签 `run_write_patterns_sha256` 的成本计入 S1。

## R4（NV3）— §5 阈值改用实测端到端 µs/行

替换 v2 §5 的阈值段：

> 交叉点**不得**用 matmul 斜率（0.26–0.34 µs/行）外推。v3 路径的真实每行成本 = 只取 id 投影扫描 + matmul + SQLite 连接 + **Python 行循环的动态门控**；后者今天由 Rust 扫描谓词完成（`lancedb_embedded.py:798-812`），改到 Python 后约 0.2–0.5 µs/行（21,894 行 ≈ +4–11 ms）。诚实估计是 matmul 的 **3–4×**，因此真实 50 ms 交叉点在 **约 30–60k 行**，而不是 170k。
>
> **规则**：S2 在 21,894 行上实测端到端 µs/行并记录；双阈值（延迟 + RSS）**只用这个实测值**表达，S5 的触发门也只看它。在拿到该数字之前，任何「170k / 356k」都不得作为 S5 的触发依据。

## R5（NV4）— 播种的触发、原语与预算

替换 slices v2 的 S1 播种条目：

> **播种**：用**五列投影**（`select([...])`，参照 `get_dense` 的批量投影，`lancedb_embedded.py:459-471`）读入，**不用** `list_chunks`（它会分页取完整行，含文本与向量，1.09 GB 行体量下是错误原语）。播种作为**有界后台任务**运行，期间 legacy 继续服务；`split` 在 `seeded_rows >= count(rows)` 之前**拒绝服务**（具名完整性错误），启动路径**绝不阻塞**等待播种。

## R6（NV5）— S3 的冻结面

在 slices v2 的 S3 产物中加入：

> **A.1 重新冻结**：五个字段迁出后，`tests/contract/test_schema_freeze.py:33-65` 的 `FROZEN_A1_FIELDS`、`docs/zh/prd/` 附录 A 与生成的 `tests/contract/REPORT-method-mapping.md` 一并更新；S3 的文件面必须列出这三处。

## R7（NV6）— `[recall] path` 的作用域

在 slices v2 的 S2 条目补一句：

> `[recall] path` 是**启动作用域、仅文件**键（与 `configwrite/service.py:26-27` 对这类键的定义一致），**不注册**为可热改的注册表项，因此 `config set recall.path` 有意不存在。若日后它进入注册表，必须在**同一次改动**里加入 `_FROZEN_LEGACY_ORDER`（`service.py:824-842`），否则槽位重排会让已存历史解码错位。

## R8（NV7）— 向量面陈旧规则

替换 v2 §5 的「`face.version == table.version` 否则重建」：

> **face 陈旧规则（实际实现，R8 更正）**：`_current_face` 以 probe 句柄读出的 **`(table.version, count_rows)`** 二元组为准：版本变（同计数原地改写）或计数变（增删行）即重建 face；这是进程内 face 的真实身份/刷新规则，**不**在每次读路径上比较 `dataset_id`/`vector_epoch`。`dataset_id` 用于启动时的数据集身份配对（`_pair_dataset_identity`）；行地址缓存只比较 `table.version`（见下一段）；`vector_epoch` 不是 face 的读路径失效字段。覆盖式重建通过重开表与版本变化触发重建；非向量写入（`mark_consolidated`、`update_chunk_state`）会使 `table.version` 递增，从而触发下一次读前重建（本实现接受这一成本，早期「绝不递增」的设想未落地）。
>
> **内容去重不引入新身份/失效面**：预截断内容去重不维护文本或持久缓存，每次读取直接对当前表做只取 `chunk_id`+`text` 的投影（`text_sha256` 另有一个按文本内容作键、上限 1024 条 / 4M 字符的纯函数记忆化，不持有数据集状态）。为按行地址取文本而保留的 `chunk_id -> _rowid` 行地址缓存以 **`table.version`** 为唯一失效键（`dataset_id` 每个表版本只读一次，仅存入缓存元组作诊断位、不参与比较）：table.version 随每次写入/重写递增（optimize/compaction 也会使旧行地址失效），版本不一致即重建；缓存受 32 MiB 内存界约束（按实测约 149 B/行约 225k 行），超出上限或缺失 id 时改用过滤后的 `chunk_id -> _rowid` 查询再按行地址取 `chunk_id`+`text`；投影缺失 id 计入 `dedup_shortfalls` 并告警，缺行按唯一候选 fail-open。`eval` 的 staged pass 以 `count=False` 调同一 helper，不移动 store-local 去重计数器。去重结果随当前读取的表版本自然更新，无需新增 `(dataset_id, vector_epoch)` 校验。
>
> **稀疏 CSR 视图的身份/失效（S5）**：稀疏词法候选由进程内 face 的 CSR 索引（`indptr`/`indices`/`data` 与每行范数）及其派生的按 token 列倒排视图（列偏移、行号、数值）回答，数据源是既有 `vector_sparse` 列，不新增列、不新增 `_indices/` 或任何持久化结构。派生视图没有独立身份：它随 CSR 在完整构建后建立，在增量写入非空稀疏行、删除后的压缩（`_compact_sparse` 标脏并清空派生数组，下一次稀疏读取前在 face 锁内重建）或覆盖式重建时标脏；该视图随 face 的完整构建与 `(table.version, count_rows)` 失配触发的重建一起重建；同进程写入在 `upsert_chunk(s)` 时追加 slot 并同步追加稀疏行、同 id 覆盖退役旧 slot、删除留 tombstone、压缩重建将存活 slot 的稀疏行一并重排。**快照绑定**：dense 排名（ids→slot）与全库稀疏分数向量由 `VectorFace.rank_with_slots_and_sparse` 在同一 face 锁快照内取得（`_split_search` 在并集路径只保存并使用该快照；`rank_with_slots`/`sparse_score_vector` 仍供其他调用方），因此并发 `_compact` 的 slot 重排不会发生在两者之间、不会把另一行的余弦归给旧 slot；快照阶段或并集阶段任一步失败都进入 `sparse_union_failures` + ERROR 日志的 dense 窗口 fail-open。查询 sparse 与索引均在内存中计算，结果确定性、无模型调用。

## R9（NV8）— 评分行删除契约

在 v2 §3.4 末尾增加：

> **删除契约**：`delete_chunk`（`:240-242`）、`purge_range`（`:252-261`）、`forget` 与 retention 在移除向量行的同一次调用里调用 `score_store.delete_scores(chunk_ids)`。孤儿评分行按**缺陷**处理，不是可容忍残留——它会单调增长，并让 S3 的计数门永不再成立。

## R10（NV9）— AC-3 的定义域前提

替换 AC-3：

> **AC-3**：播种后每个 `decay_weight` 与旧 f32 值 `struct.pack('<f')` **逐位相等**，且每个值**有限且在 [0,1]**；源值非有限时抛具名错误。理由：`ChunkStamp.decay_weight` 的 `Field(ge=0.0, le=1.0)`（`schema/stamp.py:104`）加上 `confidence·exp(−λ·days)` 使 NaN/inf 目前不可达，但那是偶然而非契约；非规范 NaN 载荷会被规范化为 `0x7FC00000`，若不显式拒绝会**静默通过**。

## R11（NV10）— 双路径契约测试的位置

替换 slices v2 的 I8(b)：

> 双路径参数化跑**召回层**套件（新增 `tests/test_recall_path_parity.py`，或参数化现有召回测试），**不是** `tests/contract/test_contract_vector.py`——后者是驱动契约套件（`method_mapping.py:24`），`legacy|split` 是 retrieve/服务层选择。

## R12（NV11）— 并入 R1

`updated_seq` 的索引与其删除理由并入 R1，不再单列。

## 关项对照

| 判词要求 | 本 delta |
|---|---|
| 1 NV1 | R1 |
| 2 NV2 | R2 |
| 3 B2 残余 | R3 |
| 4 NV4/NV5/NV6/NV7/NV8 | R5 / R6 / R7 / R8 / R9 |
| 5 NV3 | R4 |
| NV9/NV10/NV11 | R10 / R11 / R12 |
