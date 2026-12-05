# #481 存储内核：v10 delta（S4 修复轮：退役留痕、覆盖面信号、关联 oracle）

状态：FROZEN-AMENDED。冻结件 v2/v3–v9 的字节不变；本文件记 S4 的独立 QA 判词（NOT CLOSABLE）带出的修订，全部落在「退役必须留痕、状态必须能看见、oracle 必须能变红」这一面，不改 S4 的机制。

标记纪律沿用 472 的 delta：**MEASURED** = 本轮实测并写明命令与副本；**INHERITED** = 由他批 / QA 给出、本批未重测的数字，不当作实测。

## R38（IMPORTANT）— v9 R37 重建分支的退役：为什么、以及补偿控制

v9 R37 把 `_require_complete_scores` 按 `_vector_schema_version` 分成两支：legacy 形状保留「起一次把播种跑完」的指引，重建形状改为「种子源已不存在，唯一的路是恢复迁移前快照」，并写明「S4 删掉 legacy 路径后，前一支随之消失」。S4 实际交付的是更彻底的收口：**两支都不再对重建形状生效**，水位闸门只作用于「仍带评分列」的数据集。QA 判此条为静默退役（NOT CLOSABLE 的 IMPORTANT-3），本行把它写下来并补上补偿控制。

- **为什么重建形状不能留闸门（机制事实，不是取舍偏好的表达）**：重建形状永远到不了 `seed_state == complete`。新鲜 home 没有任何列可拷，`ScoreStore.start_seed` 由 `Stores.start_score_seed` 直接跳过（`factory.py` 的 `score_columns_present` 判断）；迁移过的 home 的 `complete` 由迁移自己写入，而一旦 `scores.db` 被替换，它又回到 `None`。若对重建形状保留水位闸门，**每个 home 在第一次捕获之后的每一次重启都会被自己的水位拒绝**——闸门从数据完整性门变成自锁门。
- **代价（如实记账）**：重建数据集上一条「没有评分行」的向量行，读侧按 §3.1.1 的缺行语义解析成 `decay(ingested_at)`，即「从未强化」的默认值，而不再是拒绝启动。该状态只能**带外**到达：产品里没有任何操作在删除向量行的同时留下评分行（`delete_chunk` / `purge_range` 走 `_scores_dropped` 同删，迁移先播种后重建），所以它是「store 被替换或被手工编辑」，不是任何支持路径的产物。
- **补偿控制（本行新增，代码即契约）**：启动时在 `select_recall_path` 里比较 `row_count()` 与 `scores.count()`（`LanceDbEmbeddedStore.score_coverage`，一个计算两处消费）：
  - 缺行 → **ERROR 日志**，句子点明「N of M 向量行没有评分行 / 这些行按 decay 曲线默认值服务 / 没有任何操作会同删评分行 / 恢复 `mnemoseed-local migrate` 留在数据集旁的 pre-migration snapshot」（`_report_score_coverage`，每次启动一次，不随读放大）。
  - **不拒绝**：拒绝会让操作者同时失去服务和进程内恢复路径（`/healthz` 与 `/memory/audit` 都拿不到），而这正是「保留服务 + 大声点名」比「停机」更有用的场景。这一条是对 R37「拒绝」语义的**显式改判**，不是遗漏。
  - `/healthz` 新增 `score_coverage` 行：`{"rows", "score_rows", "missing"}`，由 `Stores.score_coverage` 在读时现算（不缓存），因此带外删除无需重启也可见；`missing` 为 `max(0, rows - score_rows)`。
- **新 home 不会误报**：捕获路径给每个写入的 chunk 记一条评分行（`stamper._seed_new_scores`），因此计数一致。oracle：`tests/test_score_coverage_signal.py::test_a_fresh_home_never_trips_the_coverage_signal` 与 `::test_a_fresh_home_keeps_its_coverage_after_capturing_again`（都是真实 `/ingest` + `/session/end` 走 drain，不是手写 `upsert`）；信号侧 oracle 是 `::test_a_score_row_lost_out_of_band_is_reported_at_boot_and_on_healthz`（带外删一行 → 启动 ERROR 恰好一次 + `/healthz` 报 `missing: 1`）。
- **变异**：删掉 `self._report_score_coverage()` 调用 → 上述信号 oracle 变红（1 failed / 2 passed）。

## R39（IMPORTANT）— 面向失效开放的退役（face 建不起来就回退直扫）

S4 删 `_legacy_search` 时，连带退役了 S2 §5 的「过期失败开放回退到扫描」：没有第二套扫描可回退。原交付未在 delta 里记这一条，本行补记。

- **现契约**：face 建不起来 = 拒绝。`_rebuild_face` 在失败时做完计数与退避后抛 `StorageError`；启动路径（`select_recall_path`）因此**终止性失败**（守护进程不起来，而不是起一个不能排序的服务）；运行路径（`_current_face`）在退避窗口内拒绝读，窗口过后重试。`face_state` 只剩 `serving` / `degraded`，`recall_path` 只报 `split`。
- **为什么不是「返回空」**：空结果会被读成「语料里没有」，这是本系统最坏的失效模式；拒绝至少可被观察、可被重试。
- **oracle**：`tests/test_recall_path_parity.py::test_a_face_that_cannot_build_refuses_the_boot`、`::test_a_failed_face_build_is_retried_on_the_read_path`、`::test_a_failed_build_backs_off_instead_of_retrying_every_read`；解引用的 `tests/test_vector_face.py::test_a_failed_build_refuses_instead_of_ranking_differently`、`::test_a_failed_rebuild_after_a_mismatch_refuses_the_read`。

## R40（IMPORTANT）— `[recall] path` 键的终局，以及它取代的 S2 判据

`slices-v2.md:28` 的 S2 纪律 (c) 要求「S4 用 grep 证明代码中不再出现 `recall_path`」。S4 的实际决定是**键保留、取值唯一**，因此该判据被本行取代（这是判据的改判，不是没做到）：

- **键保留的理由**：用户 `config.toml` 里已有的 `path = "legacy"` 必须走到**具名拒绝**并带上恢复句（「recall 对评分库排序，所以 `[recall] path = "split"`；仍带评分列的数据集由 `mnemoseed-local migrate` 重建」），而不是被静默忽略（服务换一套排序）或抛裸枚举错（`ConfigError: must be one of ...` 说不清该怎么办）。
- **后果**：`recall_path` 的出现只剩「读一次配置 → 拒绝或进入」，不再构成双路径开关；`_legacy_search` 的删除与 R38/R39 承接了 S2 (c) 的**意图**（代码里不再有第二套排序）。
- **oracle**：`tests/test_recall_config_keys.py::test_the_retired_direct_scan_still_loads_so_the_refusal_can_explain_itself`（`legacy` 仍能加载并到达存储层拒绝）、`tests/test_recall_path_parity.py::test_the_direct_scan_refuses_the_boot_naming_the_setting`。

## R41 — AC-7 的文档面与测量面

- **文档面（已交付）**：`472-fragment-compaction-v1.md` 顶部与 `472-fragment-compaction-slices-v1.md` 顶部各加 supersede 横幅——碎片常量归 #481（`481-storage-kernel-v2.md` §3.6：`FRAGMENT_INTERVAL_S` 删除，`hard_fragments` / `cooldown_s` 重推导且不低于 `MIN_CYCLE_SPACING_S`），三条不变式（`MIN_CYCLE_SPACING_S`、读窗口、`SnapshotPinLost` → 503）仍归 #472；历史正文一字未改。
- **测量面（MEASURED，迁移后的真实语料副本）**：副本 `%TEMP%\opencode\481-s3\home`，先只读核对：`vector_schema_version = 2`、`rows = 21894`、`table.version = 16757`、评分行 21894、`seed_state = complete`、行内无评分列。命令：
  `uv run python -m mnemoseed_local.eval.read_path_parity --home <copy>`
  | 指标 | 值 |
  |---|---|
  | 端到端召回 p50 | **1762.56 ms**（n=120，p95 2114.29，min 1542.53，max 2905.16） |
  | 端到端 µs/行 | **80.504** |
  | 存储级 search p50 | **848.12 ms**（n=24，p95 961.57） |
  | 存储级 µs/行 | **38.738** |
  | matmul p50（21,894×1024 f32） | **4.56 ms**（AC-5a ≤ 8 ms ✓） |
  | face 构建 / 常驻 | 0.764 s / 94.1 MiB（21,894 行） |
  | 存储增长 | `chunks.lance` 树 **4,912,364,536 B** + `scores.db` **2,326,528 B**；迁移**峰值**磁盘占用 **≈1.87× 原 home**（快照 + 重写，非稳定态增长），峰值过后净回收 **788,184 B**（#492 实测） |
  | AC-5b 比值 | 1762.56 / 1693.55 = **1.041**（≤ 1.15 ✓） |
- **INHERITED**：#488 的 legacy 端到端 p50 **1693.55 ms** 由 QA / 该批报告给出，本批未重测——该路径在 S4 之后已不存在，无法再在同一副本上重跑；因此这里的比值只能作为「对 #488 基线」的对照，不作为独立复现。
- **归属未变**：碎片常量的重推导仍留 #472 的 v5；AC-7 因此无未交付项，`#472` 的去留仍由 owner 裁定。

## NIT 处置（同轮）

- `factory.start_score_seed`：重建数据集跳过播种时补一行 `debug`，不再无事发生地返回。
- `capture/stamper._apply_weights`：没有评分库时的消息改为「这些强化写入无处可落」，并注明「只有仍带评分列的数据集能接住它们」——在现行形状上 `update_weights` 会具名拒绝，该回退只在迁移前形状上活着（不是死代码，但也不再是回退：它是旧形状的最后一条路径）。
- `_recall_path` 死状态删除：`recall_path` 直接返回常量，`select_recall_path` 只做校验 / 水位闸门 / face 构建 / 覆盖面上报。
