# 存储内核：评分态拆分 + 静态准入带 + 精确扫描为默认（设计 v2，issue #481）

状态：DESIGN_REVIEW。v1 判 **NOT CLOSABLE**（5 BLOCKER / 13 IMPORTANT / 8 NIT），本版逐条作答；每条阻塞都在 §10 有对应修法，正文只写结论。
上游证据：`eval/2026-12-02T02-29-02Z-score-state-split.md`（#476）、`eval/2026-12-02T16-17-21Z-crossover.md`（#477）、`eval/2026-12-01T21-27-28Z-compact-probes.md`（#472 探针）。数字均为同机、21,894 行真实语料副本。

## 1. 问题（数字已校正）

可变评分列占一行 **0.343 %**（六列口径；K1 只移走其中五列，36.4 B/行）。每次召回发**两次**提交，各**整行重写**（2,715 B 评分态 vs 173,207 B 内容+向量+元数据）。**每 1,000 次召回**：**2,000 次提交、2,000 个新数据文件、352 MB 数据、602 MB manifest、约 2,063 s**（报告 `:88-90` 给的是每 100 次口径，v1 误作每 1,000 次，此处更正）。

同一负载改写到 SQLite：**p50 1.27 ms**（两缝）/ 0.62 ms（单事务），**57,433 B WAL（autocheckpoint 关）**，向量表 version/fragments/files/bytes **Δ=0**。

交叉点（单线程）：100k **27.9 ms** / 300k 82.1 / 1M **306.3 ms**；50 ms ≈ **170k** 行，100 ms ≈ **356k**。过滤 ANN（1M）：24 % 静态带 **95.1 ms**、48 % **141.7 ms**，recall 0.97–0.98 **只在 nprobes=全部**；后置过滤**静默截断 5/20**。静态预过滤 + 动态重排 **98.8 ms** vs 动态项进预过滤 **157.0 ms**。

## 2. 三个决定

- **K1 评分态出表**：`decay_weight`、`last_reinforced`、`hit_count`、`last_hit_at`、`reinforce_count` 移入 `scores.db`。`needs_reconcile` **留在向量表**（静态准入面，不属热写面）。
- **K2 准入与排序分离**：`ChunkFilter` 拆成 `StaticAdmission`（向量表上的列：profile、session/turn、ingest 窗口、entities、consolidated、rules）与 `DynamicRank`（decay 下限、pin 双带、reinforcement 权重）。**语义拆分先行**；物化带只在 S5 启用 ANN 时才需要。
- **K3 默认精确扫描**：双阈值（延迟交叉点 **且** 向量面 + 准入列 RSS 预算），任一越界才切 ANN 并明示。

## 3. 契约

### 3.1 评分库（`scores.db`，**只有当前态**）

v1 的 `chunk_score_event` 事件表**删除**：本批不引入跨调用 pin（§3.2），事件表没有消费者，却会随 sweeper 每天重写全表而无界增长。

```sql
CREATE TABLE chunk_score (
  chunk_id        TEXT PRIMARY KEY,
  decay_weight    REAL    NOT NULL,   -- f32 量化后写入，见 §3.1.1
  last_reinforced REAL    NOT NULL,
  hit_count       INTEGER NOT NULL,
  last_hit_at     REAL,
  reinforce_count INTEGER NOT NULL,
  updated_seq     INTEGER NOT NULL    -- 取自 last_insert_rowid()，唯一单调来源
);
```

- 文件与 `meta.db` 分开；pragma 与现有 SQLite 驱动一致（`journal_mode=WAL`、`busy_timeout=5000`、`foreign_keys=ON`、`isolation_level=None`），并**显式写明** `wal_autocheckpoint` 采用 SQLite 默认（1,000 页），不再用「关掉 checkpoint」的数字当基线。
- 批写用现成的 `BEGIN IMMEDIATE` 辅助（`sqlite_meta.py:1227-1236`），一次召回的 20 条命中在**一个事务**内完成；`updated_seq` 只在事务内由 `last_insert_rowid()` 赋值，这是两个写入线程（强化 worker + sweeper 的 DaemonExecutor）下唯一可行的单调来源。

#### 3.1.1 数值保真（v1 的 AC-2 曾因此不可满足）

今天 `decay_weight` 以 `pa.float32()` 写入（`lancedb_embedded.py:306`），舍入发生在写入时。SQLite `REAL` 是 f64。**写入前统一量化**：`float(numpy.float32(value))`——每个 f32 都能被 f64 精确表示，因此迁移后的值与旧值**逐位相等**。播种与后续写入都走同一个量化函数。

**缺行语义**：评分行懒创建；缺行时按默认解析 `decay_weight = decay(ingested_at)`、`last_reinforced = ingested_at`、`hit_count = 0`、`reinforce_count = 0`、`last_hit_at = NULL`。导入因此保持一次提交。

### 3.2 快照：本批不引入 pin token

`snapshot_read` 今天在**一次调用内**铸版即用（`lancedb_embedded.py:433-443`：`version = table.version` 后立刻打开快照），三个调用点（`retrieve/assemble.py:485`、`dream/snapshot.py:235`、`retrieve/readview.py:130`）都不跨调用持有。golden pin 是**冻结的只读 home 树**，不是版本令牌。

因此本批：**保持一次调用内铸版即用的契约**，不引入 `PinToken`，不引入事件表，也不需要「pin 早于裁剪水位」的让步。评分态可能比向量快照新一个强化队列的滞后，这一点对现有调用者不可见，**写入文档**。

**将来**若出现跨调用持有者，才引入 `PinToken(vector_version, score_seq)` 并按当时预算协议签名（`ports.py:1181`）、契约映射（`tests/contract/method_mapping.py:24,172` 的 `"VectorStore": 16`）与事件保留规则。

### 3.3 读路径（默认，精确）——顺序是契约

v1 把动态下限放在 top-K **之后**，制造了「后置下限丢命中」的第一风险。正确顺序（也是今天语义的等价物）：

1. **静态准入**：在**向量表**上做**只取 id 的投影扫描**（`select(["chunk_id", …])`，不带向量），沿用现有 `ChunkFilter` 语义（`lancedb_embedded.py:796-850`）。`scores.db` 不承载准入列，因此不在这里查询。
2. **精确向量打分**：对准入集算余弦（§5 的向量面）。
3. **左连接** `chunk_score`（缺行走默认解析）。
4. **对完整准入集**应用 `DynamicRank`（decay 下限、pin 双带、reinforcement 加权）——**在截断之前**，与今天「低于下限的非 pin 永远不占 top-K」一致（`ports.py:121-124`、`hybrid.py:279-283`）。
5. **内容去重（预截断）**：在 step 4 之后、截断之前，按 `mnemoseed-normalize/1` 的 `text_sha256` 折叠内容相同的拷贝：按 dense 排序逐行前进，保留排序最前的代表，唯一候选凑满 `candidate_k = max(top_k*4, top_k+50)` 或达到 `lookahead_cap = max(candidate_k * 4, 256)` 行即停，触顶记录 `dedup_lookahead_exhausted`；得到 dense 唯一候选窗口（`candidate_k` 个）。重复行不删除，也不占用候选窗口槽位；文本只做 `chunk_id`+`text` 投影读取，投影/去重失败 fail-open 回退到 dense 窗口并记计数器与日志。
6. **稀疏词法窗口并集与融合（S5）**：当查询带有 sparse 向量且稀疏融合权重 > 0 时，用 face 的稀疏 CSR 索引与范数视图（以及由其派生的按 token 列倒排视图；派生物随 CSR 同步重建，不持久化）对**完整动态门准入集**（step 4 之后，不限 dense 窗口）计算稀疏余弦，按稀疏相似度排序并以同一个 `candidate_k` 窗口与内容去重 walk 取稀疏唯一候选窗口（`text_sha256` 折叠；稀疏臂有界前瞻为 `max(candidate_k * 2, 192)` 行，与 dense 臂的 `max(candidate_k * 4, 256)` 分开界定；与 dense 窗口同内容的候选不占新的稀疏槽位，保留两臂中融合分更高的代表）。**快照绑定**：dense 排名（含 slot）与全库稀疏分数向量必须在同一次 face 锁快照内取得（`rank_with_slots_and_sparse`），使压缩重排 slot 不能发生在两者之间；稀疏快照计算失败也进入同一 fail-open 回退。词法项的分词来自嵌入模型的 sparse 头（bge-m3 的 XLM-R tokenizer 覆盖中文/英文/代码；`bge_m3_onnx.py`，sparse 输出由 `tests/test_bge_m3_onnx.py` 钉住；混合脚本 token 空间 fixture 在 `tests/test_read_path_sparse_union.py`），词法项本身不另造分词。将 dense 窗口与稀疏窗口在融合与截断前并集（按 `chunk_id` 与内容去重）；以可配置融合权重（`HybridConfig.fusion_dense_weight` / `fusion_sparse_weight`，默认 0.5/0.5）计算融合分并排序取 `top_k`，仅水化最终候选行并以精确行 sparse 余弦重算输出相似度。**加权公式**：加权融合为 `fused = dense_weight * dense + sparse_weight * sparse`；`sparse > 0 且 dense_weight > 0` 时加 dense 下界门 `max(floor, fused)`，其中 `floor = dense`（`dense_weight >= 0.5`）或 `dense * (dense_weight / 0.5)`（`dense_weight < 0.5`）；`sparse <= 0` 直接返回 `fused`；`sparse is None 或 sparse_weight == 0` 时返回 `dense`（`dense_weight > 0`）或 `0.0`（`dense_weight == 0`）。因此默认 (0.5, 0.5) 复现原 `_fused_similarity`；该形式只对非负权重定义（`HybridConfig` 侧负值拒绝），且 `dense_weight=0` 时仍生成 dense 窗口（候选生成不关闭，只是 dense 贡献与下界门为 0）；稀疏权重为 0 时该项贡献为 0 且结果与 sparse 禁用逐字节一致；无 sparse 时走 dense-only 且与前一版逐字节一致。候选用量初值 `vector_top_k = 24`（≥3× 交付 `top_k=8`）。稀疏计算/并集/稀疏去重失败时 fail-open 回退到前一版「dense 窗口内 sparse 融合」答案，计 `sparse_union_failures` 并记 ERROR 日志，成功并集新增候选计入 `sparse_union_added`。band 与 projection scan 两分支共用同一算法与答案；稀疏 CSR 视图（含派生列视图）在进程内随 face 构建、增量写入、删除、压缩与重建同步，不持久化、不新增表列或数据集。

这个顺序使「后置下限丢命中」不再是风险（v1 的 AC-3 随之删除），并让 AC-2 的逐字节一致可以真正被检查。

**S5 对 AC-2 的 supersede 注记**：AC-2 写于 S5 之前（`split` 与 `legacy` 的 top-20 逐字节相等）。S5 将候选宽度改为 `vector_top_k=24`，并在 dense 截断/融合前并入全库稀疏词法窗口，因此旧的 top-20 逐字节相等不再成立也不再作为当前契约；当前 parity 契约是 band 与 projection scan 两分支同算法同答案（含 exact-scan 保证），以及权重为 0 时其余项逐字节不变。

### 3.4 写路径（v1 的「一次提交」是错的）

- 导入（drain）今天**最多三次**存储调用：`upsert_chunks`、`update_weights`、`update_chunk_state`（`capture/stamper.py:387-392`），与 #472 v4 的描述一致（「只有第一次产生碎片」，`472-fragment-compaction-v1.md:167`）。拆分后：第 1 次留向量表（产碎片），第 2 次进 `scores.db`，第 3 次（`needs_reconcile`）留向量表。
- 强化：只写 `scores.db`，一个事务。
- 衰减 sweeper：写 `scores.db`（见 §3.1 的量化与 seq）；**每次写入都要落库**，否则召回会读到过期权重。
- consolidation / 冲突：`needs_reconcile` 仍在向量表，路径不变。

### 3.5 迁移与回滚

- `migrate` 是**独立 verb**，只在 daemon **off** 时运行；`off` 的 15 s 轮询（`cli.py:422,531`）**绝不等待**迁移。迁移在 4.9 GB Lance 目录上不可能塞进那个预算。
- 前置：写前打印 `--dry-run`（行数、目标路径、预计字节）；正式运行先落迁移前快照（复制向量目录 + 新库）。
- **回滚只有一条路**：恢复迁移前快照。v1 的「保留旧目录即可回滚」与同节的列重写相矛盾——重建后旧二进制无法读新表（`_to_stamp` 依赖 `decay_weight`）。磁盘倍率如实写：旧目录 4.91 GB + 重写后约 2.67 GB + 保留快照 ≈ **3×**。
- 版本门：迁移后旧代码拒写新库。

### 3.6 维护常量：#472 的间距不变式不由本设计继承

- 本设计**只接管碎片来源**：碎片只由 ingest 产生（实测每次提交 1.00；强化每次提交 0.00–0.01），因此触发条件是「有导入」，`FRAGMENT_INTERVAL_S`（按 drain 墙钟推导的假代理）删除，`hard_fragments`/`cooldown_s` 重新按「一次 compaction 预算 / 单 drain 产碎片」推导。
- **不动** `MIN_CYCLE_SPACING_S = 2 × READ_WINDOW_MAX_S + 2.02` 与「裁剪不得落在进行中的读窗口」这条不变式（`472-fragment-compaction-v1.md:791`、`:286`、`:914`）；`cooldown_s` 的导入侧重推导**不得低于**该值。`SnapshotPinLost` → 503 的 oracle 边保持原归属。
- **#472 v4 的去留由 owner 裁定**（修订 v5 或撤换），本设计不把它写成一条 AC。

## 4. 验收标准（每条都是可跑或可 diff 的）

- **AC-1**：一次召回后向量表 version/fragments/data files/bytes **Δ=0**；`scores.db` 每次召回的持久增长量在**默认 autocheckpoint** 下 ≤ 基线（基线由 S1 实测给出，不引用「关 checkpoint」的 57 KB）。
- **AC-2**：21,894 行副本、同 seed 同查询集，`split` 与 `legacy` 的 top-20 **逐字节相等**（排序与命中集合；允许 manifest/时序字段差异）。**前置**：S2 必须先测出 `legacy` 的端到端召回 p50 作为基线。
- **AC-3（新）**：播种保真——迁移后每个 `decay_weight` 等于旧 f32 值**逐位相等**（`struct.pack('<f')` 比较）。
- **AC-4**：缺行默认解析在四种场景下取值正确：从未强化、强化后清空、sweeper 后、consolidation 后。
- **AC-5**：拆成两半——(5a) 进程内 matmul，21,894 行单线程单次 p50 **≤ 8 ms**；(5b) 端到端召回 p50 对同语料 **legacy 基线**的比值 ≤ 1.15。
- **AC-6**：迁移 `--dry-run` 不写盘；正式迁移对真实副本跑通；失败注入后按快照恢复（字节级）。
- **AC-7（文档可 diff）**：`472-fragment-compaction-v1.md` 顶部加 supersede 横幅（碎片常量归属 481），并在 `472-fragment-compaction-slices-v1.md` 指回本文；不要求「grep 无残留」（v1 的写法在任何工作开始前就已通过）。

## 5. 精确扫描的约束

向量与**准入列**都必须在进程内可读：

- 向量：21,894×1024 f32 ≈ 89.7 MB；170k ≈ 700 MB；1M ≈ 4.1 GB（实测 RSS 4,097 MiB）。
- 准入列：provenance/metadata 14.0 MB + 标量 2.7 MB / 21,894 行 ≈ **0.77 KB/行** → 1M 行再 **≈ 770 MB**。pin 双带需要 `explicit_pin` / `provenance['source']`，就在这批字节里。
- **向量面必须被写成契约**（S2 前钉死）：产物形式（mmap 文件或按 profile 分块）、构建者、与 Lance 的刷新规则（`face.version == table.version` 否则重建）、过期时的**失败开放**回退到扫描（陈旧向量面会静默丢掉新捕获的 chunk——这是本系统最坏的失效模式）、冷启动构建耗时与常驻内存实测。

## 6. 风险与 UNKNOWN

- **S1 的「无行为变化」不成立**：只要写入离开向量表，所有读 `.decay_weight` 的地方都会读到冻结值（`retrieve/hybrid.py:298,319`、`decay/sweeper.py:226,306`、`capture/stamper.py:337`、`decay/rebuild.py:87`、`daemon/memory.py:1174,2088,2173,2843,2954`、`eval/recall_harness.py:503`、`eval/rescue_harness.py:162`）。S1 因此被重新定义为「新存储 + 播种 + 唯一读取接缝」。
- **分页读取者会被静默截断**：`_focal_scan`（`daemon/memory.py:2062`）与 `_non_focal_count`（`:2162`）用 `_SCAN_PAGE_LIMIT = 50`（`:158`）；下限一旦离开存储过滤，页上限就从「按页扫可存活总体」变成「按密度取前 50」。S2 必须显式处理。
- **`capture/*` 在 #472 v4 的 denylist 上**（`472-fragment-compaction-v1.md:156`）；S1 改动 `capture/stamper.py` 的写入路径，必须显式声明越过该边界并说明理由。
- **UNKNOWN（实现前必须补测）**：1M 行「只取 id 的元数据投影扫描」成本；向量面冷启动与常驻内存；LANCEDB 0.36 在无 `pylance` 时能否做列删除重写及其峰值磁盘/耗时；`semantic_digest_v1` 是遍历枚举还是白名单枚举（若是白名单，新库会静默失明）。

## 7. 分片

见 `481-storage-kernel-slices-v2.md`。

## 8. v1 → v2 对照（逐条作答）

| v1 finding | 处置 |
|---|---|
| B1 准入 SQL 查了不存在的列 | §3.3 改为向量表只取 id 的投影扫描；真实 UNKNOWN 改为该扫描的成本 |
| B2 S1 声称无行为变化 | §6 明说不能成立；分片改为「新存储 + 播种 + 唯一读取接缝」 |
| B3 删掉 #472 的间距不变式 | §3.6 明确不触碰 `MIN_CYCLE_SPACING_S` / 读窗口 / 503；#472 去留交 owner |
| B4 pin 语义针对不存在的消费者 | §3.2 本批不引入 token/事件表；golden 影响改为 S1 的具体交付项 |
| B5 下限后置制造风险 | §3.3 重排为「完整准入集上先判下限再截断」；AC-3 删除 |
| I1 1,000 次召回算术 | §1 改为 2,000 提交 / 2,000 文件 |
| I2 WAL 基线含 pragma 与事件表 | §3.1 写明默认 autocheckpoint；AC-1 改为「由 S1 实测的基线」 |
| I3 matmul 当读延迟锚点 | AC-5 拆 5a/5b，并要求 S2 先测 legacy 端到端基线 |
| I4 AC-3 不可证伪 | 该 AC 删除（B5 后不需要） |
| I5 内存漏准入面 | §5 加入 0.77 KB/行与 1M ≈ 770 MB |
| I6 向量面只是纸面 | §5 列出必须钉死的五点 |
| I7 配置键冲突 | 分片改用 `[recall] path`（`LAYER_TYPES` 在 `config.py:37`，未知键在 `:622-624` 抛错） |
| I8 双路径静默漂移 | 分片加三条纪律：启动读一次并记录、契约测试双跑、S4 grep 证明移除 |
| I9 未迁移就切默认 | 分片加完整性前置：水位 < 行数即拒绝启动；`migrate` 独立 verb，`off` 不等待 |
| I10 漏写入者与分页读者 | §6 点名四个写入者、两个分页读者与 `capture/*` 边界 |
| I11 drain 非一次提交 | §3.4 改为「最多三次」，并说明拆分后各归何处 |
| I12 事件表增长/保留 | 事件表删除（§3.1） |
| I13 f32→f64 破坏 AC-2 | §3.1.1 量化写入；AC-3 改为播种逐位相等 |
| N1–N8 | 行号 `:362`、百分比六列口径、5.57–7.44 ms、删除「2 s 刷」、0.00–0.01/commit、AC-7 改为文档 diff、回滚只走快照、状态行改 DESIGN_REVIEW |
