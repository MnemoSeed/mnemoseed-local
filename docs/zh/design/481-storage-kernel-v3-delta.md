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

> 5. **按稠密相似度**截断到 `candidate_k = max(top_k*4, top_k+50)` 的**唯一内容候选**：先按 `mnemoseed-normalize/1` 的 `text_sha256` 折叠内容相同的拷贝，保留 dense 排序最前的代表；有界前瞻 `lookahead_cap = max(candidate_k * 4, 256)` 行，触顶且窗口未满时记录 `dedup_lookahead_exhausted`。文本只做 `chunk_id`+`text` 投影读取，失败 fail-open 回退到 dense 窗口。
> 6. 只在这批唯一候选上做 sparse 融合，按融合分数排序，取 `top_k`（与今天的 `:370-377` 同序）。

v2 把融合放在截断之前是错的：那会让候选集与今天不同，AC-2 在构造上不可达。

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

> 向量面以 **`(dataset_id, vector_epoch)`** 为身份。`vector_epoch` **只**由 `upsert_chunk(s)` / `delete_chunk` / `purge_range` 递增；`mark_consolidated`（`:250`）、`update_chunk_state`（`:346`）、`optimize`/cleanup **绝不**递增。用 `table.version` 相等的写法是错的：非向量写入每次都会加版本（导致每次 reconcile 都重建 89 MB–4.1 GB），而 S3 的覆盖式重建会让「版本 1」与新建实例的「版本 1」内容不同却相等。
>
> **内容去重不引入新身份/失效面**：预截断内容去重不维护文本或持久缓存，每次读取直接对当前表做只取 `chunk_id`+`text` 的投影（`text_sha256` 另有一个按文本内容作键、上限 1024 条 / 4M 字符的纯函数记忆化，不持有数据集状态）。为按行地址取文本而保留的 `chunk_id -> _rowid` 行地址缓存以 **`(dataset_id, table.version)`** 为身份（`dataset_id` 每个表版本只读一次）：table.version 随每次写入/重写递增（失效频率不低于 `vector_epoch`，optimize/compaction 也会使旧行地址失效），键不一致即重建；缓存受 32 MiB 内存界约束（按实测约 149 B/行约 225k 行），超出上限或缺失 id 时改用过滤后的 `chunk_id -> _rowid` 查询再按行地址取 `chunk_id`+`text`；投影缺失 id 计入 `dedup_shortfalls` 并告警，缺行按唯一候选 fail-open。`eval` 的 staged pass 以 `count=False` 调同一 helper，不移动 store-local 去重计数器。去重结果随当前读取的表版本自然更新，无需新增 `(dataset_id, vector_epoch)` 校验。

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
