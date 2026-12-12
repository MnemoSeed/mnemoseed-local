# S5′ 设计 delta r6：S5g 的 golden parity 与陈旧权重 oracle

> 基线：`481-s5-prime-v1.md` §3、delta r1–r5。初稿（r6a）被独立设计 QA 判 **NOT CLOSABLE（3 B / 5 I / 4 N）**，三条 BLOCKER 都是「按字面实现会给出假结论或不可能失败」。本版按 14 条更正重写；判定为 **纯增**：不改任何必填参数、不改名、不动产品读路径。

## 代码现实（逐条核实）

- `eval/read_path_parity.py` 现在**只测成本**：`run()` 返回端到端/store/matmul/face 的分位与均值（`_stats` 给 p50/p95/min/max/mean，**没有 sigma 键**），`_TOP_K = 20`，`select_probes(..., page_limit=4000)` 从语料原文均匀取探针。**没有任何摘要或分支对比。**
- 强制扫描的开关**不是配置键**：测试里 `setattr(driver, "_band_covers", lambda a: False)` 并在 `finally` 里 `del`。配置面只有 `[recall] path ∈ {legacy, split}`。
- 陈旧权重的闸门在 `ScoreStore._snapshot_rows` 的 `score_store.py:601`（`seq = self.change_seq()`）；`REBUILD_INTERVAL_S = 1.0`；`_absorb` 把**本进程**的写折进副本（`_swap`/`_folded_tag`）。
- 语料：`eval/corpus-baseline-home` 有 `chunks.lance` 4,684 MiB + `meta.db` 145.7 MiB + `models/bge-m3` 587 MB，**无 `dataset.storage.json`、无 `scores.db`**，manifest 仍带五个评分列 ⇒ legacy（计分拆分之前）。
- 缺评分行的拒绝**不在** `_split_search`，而在 `select_recall_path` → `_require_complete_scores`（legacy 版本 + 行数≠0 + `seed_state is None` ⇒ 抛）。
- **磁盘副作用（R23 的真实理由）**：`build_stores` 无条件 `ScoreStore(score_db_path(...))`，其 `__init__` → `_ensure_schema()` → `sqlite3.connect` + `PRAGMA journal_mode=WAL`，**会在目标 home 里创建 `scores.db`（含 `-wal`/`-shm`）**；`run()` 更早还会覆写 `config.toml`。所以「baseline 只读」必须包含**新增文件**。

## R22 — parity 断言什么

对同一批查询、同一份数据，比较两条分支。**断言 1 是唯一承重的一条**：

| # | 断言 | 判据 |
|---|---|---|
| 1 | 准入集合与顺序 | `face.select(admission)` 与 `_admitted_ids(admission)` 的 id 列表**逐元素相同、含顺序**（真实语料上约 21,894 个 id 的整集） |
| 2 | top-20 的 id 与融合分 | `[(chunk_id, similarity)]` 逐字节相同（`json.dumps(sort_keys=True, default=str)`） |

**断言 2 是接线证人，不是第二个独立证人**：`_split_search` 的第 2–6 步、face 槽位、score join 两条分支**共享**，唯一输入差异是第 1 步的 id 列表 ⇒ 断言 1 通过即蕴含断言 2。不得把它写成本片的第二层证据。

**非空洞（新增，缺它则 120/120 可以空转）**：`len(probes) == 120`（`select_probes` 会静默少返回）、准入集非空、`len(hits) == min(20, gated) ≥ 1`。

**归因规则**：断言 1 红时，断言 2 的差异**归因给它，不双计**；准入集大小不同还可能让一侧走整矩阵 matvec、另一侧走 gather（`_DENSE_SELECTION_SHARE = 0.25`，r3 R11 已追认 ulp 级差异），那属 R11 不是本片证据。

**确定性前提**：第 4 步对「无评分行」调 `default_score(..., now=time.time())`，两次 pass 的 `now` 不同会**伪红** ⇒ 迁移必须覆盖**每一行**（R23 的第 4 项）。

**纯增约束**：`run()` 的签名被 `tests/test_eval_read_path_parity.py` 以 `run(home, queries=1, repeats=1)` 钉住，`read_path_stages.py` 从本模块导入 10 个名字 ⇒ parity 模式只能**新关键字带默认值**或新 CLI flag。

**无写侧**：parity 两个 pass 必须走 store 级 `search`，**不得**走 `service.recall`（后者会 `_record_hits`/`_record_served` 强化、改权重与 `change_seq`，使第二 pass 读到不同权重）。探针文本**嵌一次、两 pass 共用**。

## R23 — 语料：副本上的单向迁移；baseline 只读

- 只复制 `eval/corpus-baseline-home` 到仓库外，在**副本**上跑 `mnemoseed-local migrate`（单向），产出 score-split 形状 + `scores.db`，再在副本上跑 parity。**baseline 一个字节都不写**——包括 `scores.db`/`-wal`/`-shm` 与 `config.toml`（见代码现实）。
- 预防式拒绝：`--home` 落在仓库 `eval/` 树下即拒（现有 `refuse_installed_home` 只拒 `~/.mnemoseed-local`），摘要校验保留为兜底。
- **磁盘**：`peak_bytes ≈ 副本 + 快照 + 重写`，快照由 `_take_snapshot` 写在**副本 home 内**（`migration-snapshot/`）且成功后不删 ⇒ 峰值 **14 GB 量级**，不是 4.7 GB。`G:` 余量 186 GiB 够；跑完副本与快照一起删。
- **数字可称「真实语料数字」的四项前置**（缺一不得这么叫）：
  1. baseline 文件集合 + 摘要**含新增文件**跑前跑后不变；
  2. 迁移报告落纸：`rows`、`score_rows`、`seed_state == complete`、`carried_forward == 0`、`orphan_scores == 0`、`already_migrated == False`、`restored == False`、`dataset_id` 非空；
  3. 迁移后形状：`score_columns_present` 为空、marker 为 split（`_verify_post` 已证，转写进记录）；
  4. 覆盖率缺 **0** + R22 的非空洞三条。
- **真语料与单元测试的一致性**：迁移自带 verify（每行解析到评分行、种下的行 f32 位级一致）与 post-verify（无残余评分列、行数与快照一致、marker split），这是「副本数字=真实数字」的根据，不需要另加一步；但报告字段必须转写。
- **不复用 corpus manifest 守卫**：`_require_manifest_entries` 会以 `unexpected={'scores.db','migration-snapshot'}` 拒绝**任何已迁移的真实 home**。本片 parity 不调用它；「给守卫加这两项」**另立 issue**（capture），不在本片改，因为那会改变所有已迁移 home 的 manifest 语义。
- **迁移失败** ⇒ 真实文本 parity 标 `[unverified]` 并写原因；合成集可作**测试** oracle，但不得冒充 v1 的 120 条真实 bar。

## R24 — 陈旧权重变异：点名 M2，对照物是 get_many vs _read_many

**变异 M2**：`score_store.py:609` 的 `if current is not None and current.seq == seq:` 改为 `if current is not None:`（保留 601 的计数器读取与 611-614 的首次建成路径）。等价备选 **M3**：601 改 `seq = 0`。
**禁止** M1（删掉 600-606+609-614 整块）：那让读恒走表读、陈旧永不出现，既有测试红的原因是「太新」，会被误读成「陈旧读无影响」。

**对照物不是投影扫描**：第 3 步 score join 与第 4 步 gate 两条分支**共享**，陈旧评分副本不可能让 band 与扫描产生差异。对照物是 **`get_many`（快照） vs `_read_many`（表读）**。

**floor 边界**：`rank.admits` 是 `>= min_decay`（`min_decay=0.4`、`pin_min_decay=0.15`），取值须跨过 `float64(0.4)` 与 `float32(0.4)` 的缝，否则随浮点抖动。

**oracle 必须两个 `ScoreStore` 句柄 + 注入单调时钟**（一个写、一个读）：同进程写会被 `_absorb` 折进副本、M3 下还会被 `_folded_tag` 解除早退，**单句柄观察不到翻转**——单句柄实现会得到「M2/M3 无差别」的假阴性。

**增量如实**：既有 `test_a_foreign_weight_change_reaches_the_admission_within_one_interval` 已是同一 oracle 的 0.2→0.9 粗版；新测试的增量**只有阈值面**这一层，必须在记录里这么写，不得读成重复劳动。

## R25 — 范围

产品读路径**一行不动**；只增 `eval/read_path_parity.py` 与 `tests/`。

**变异是临时动作**：三个变异要落的行（`score_store.py:609`、`vector_face.py:470`、`_split_search` 第 6 步）都在产品代码里，施加后必须 `git checkout` 复原，**不进本片 diff**。

**双份仪器是有意的**：`_forced_scan`/`_digest` 在 `tests/test_sorting_band.py` 与 eval 各留一份（两件仪器必须能各自错；共用开关会让同一个 bug 双方静默）。**序列化方式**必须同一（`json.dumps(sort_keys=True, default=str)`），**payload 允许不同**：eval 用 `[[chunk_id, similarity]]`，单测用整 stamp——两者不要求可互相比较。

## R26 — oracle 与变异清单

1. **parity**：120/120 逐字节相同（断言 1 + 非空洞三条）。**变异**：删 `vector_face.py:470` 的 `rows.sort(key=_chunk_id)` → 由既有单测 `test_the_band_keeps_the_order_the_scan_returns` 变红；**真实语料 parity 对该变异为绿是预期**（只读语料 slot 序 == id 序），不得据此判 oracle 失效。（若有人把「排序键」理解成第 6 步的 `_rank_key`：那是共享代码，删了两侧一起错、parity 仍绿，属错靶。）
2. **分支诚实**：在产品路径上装 spy，强制 pass 断言 `_admitted_ids` 被调用 N 次且 `face.select` **0** 次，banded pass 相反。**不用** `stages.counts["banded"]`——它事后重读 `_band_covers`，强制模式下恒 `False`，断言恒真。
3. **陈旧权重**：M2/M3 → `get_many` 快照陈旧 → floor 边界的行准入翻转（R24）；证人 = 既有 `test_a_foreign_weight_change_reaches_the_admission_within_one_interval` **必须变红**。
4. **baseline 只读**：跑前跑后摘要（含新增文件）相同；预防式拒绝 + 摘要兜底两层。
5. **证据耐久**：`/eval/` 整个被 gitignore，工件不会进仓 ⇒ 冻结文档里必须留**聚合摘要**：120 条 per-probe digest 的 sha256、首个分歧（若有）、迁移报告字段。不得让 CLOSABLE 依赖一个谁也审计不到的临时文件。

**变异证据是记录型程序**：仓库没有变异工具，所以流程固定为「事先点名测试 → 施加变异 → 跑 → 复原 → 把测试 id 与红输出转写进记录」。

## S5g 实测记录（2026-12-12，写入冻结文档以满足 R26.5）

**运行环境**：仓库 baseline `eval/corpus-baseline-home` 的**副本** `G:\tmp\s5g-481\home`（5.26 GB），在副本上单向迁移后跑共识比对；副本与 `migration-snapshot/` 用完删除，峰值磁盘 9.84 GB，`G:` 余量回到 186.3 GiB。

**R23 四项前置（全部满足）**

1. **baseline 只读**：`BEFORE files=54,620 tree_sha256=83e2af374632c6f6dc7ec3ec00165442bec0267e7668300e29c63ae5d26b4ee7`；`AFTER` 与 **BEFORE 完全相同**（文件集合与逐文件 sha256，含新增文件）。main 另行核查：baseline 内**无 `scores.db`、无 `migration-snapshot/`、仍无 marker**，文件数 54,620。
2. **迁移报告**：`rows 21,894`、`score_rows 21,894`、`seed_state complete`、`carried_forward 0`、`orphan_scores 0`、`already_migrated False`、`restored False`、`dataset_id cde96be3b3f747fca5570eaca41685b6`。
3. **迁移后形状**：`score_columns_present=[]`、`vector_schema_version=2`、marker 与 `scores.dataset_id()` 一致。
4. **覆盖率缺 0 + 非空洞**：`weights_missing=0`；探针 `120 == 120`；准入集 `21,209 ≠ 0`；每探针 `hits 20 == min(20, 10,459)`。

**三个跑前 UNKNOWN（全部良性）**：NULL `consolidated` = **0**（true 685 / false 21,209，`rows − splits = 0`）⇒ 120/120 在正确实现下可达，不需要例外；`select_probes(stores,120)` = **120**；`min_decay=0.4` 准入集 = **21,209**。

**parity 结果**：`probes 120`、`admission banded 21,209 == scanned 21,209, agrees true, first_divergence null`、`hits min 20 / max 20`、**聚合摘要 `8e95ce8712189c270a4c37f2a9b69d8f7dc78a12a90842c8abc246ab7bcd4351`**（`sha256("\n".join(per_probe_digests))`）、`first_divergence null`。成本：forced **96.416 s** / banded **66.181 s** / 合计 201.381 s（含带构建与 120 次 bge-m3 嵌入）。

**分支诚实**（产品路径 spy）：forced pass `_admitted_ids` **2** / `face.select` **0**；banded pass 相反。`stages.counts["banded"]` 未在任何地方使用。

**变异（记录型程序，全部红后复原）**：`vector_face.py:470` 删 `rows.sort` → 单测 `test_the_band_keeps_the_order_the_scan_returns` 红（真语料 parity 对此变异**预期为绿**，只读语料 slot 序 == id 序）；`score_store.py:609` 改 M2 → **既有** `test_a_foreign_weight_change_reaches_the_admission_within_one_interval` **与**新 seam oracle 同时红；强制分支 spy 两个反向变异（override 泄漏 / override 缺失）均红。

**已知残留（本片不解除）**：`consolidated` NULL 分歧在这份语料上不可达（0 行），故未被本片覆盖；聚合摘要绑定**这份语料 + bge-m3 运行时**，不是普适常数。

## 跑前三个 UNKNOWN（已实测，见上一节）

1. 真实语料是否存在 **NULL 的 `consolidated`**：本副本实测 **0 行**，故 120/120 在正确实现下可达，无需例外。
2. `select_probes(stores, 120)` 在该语料上是否真返回 120 条（取决于前 4,000 chunk 里 ≥200 字符的条数）。
3. 真实权重分布是否让准入集非空（`min_decay = 0.4` 是硬门槛）。
