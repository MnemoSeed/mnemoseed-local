# 存储内核：工作分片 v2（issue #481）

配套设计：`481-storage-kernel-v2.md`。分片 S1→S4 严格串行（同一文件面）；S5 不在本批。

## S1 — 评分库：单一事实来源 + 播种（召回排序不变）

v1 的「无行为变化」不成立：写入离开向量表之后，所有读 `.decay_weight` 的地方会读到冻结值。S1 因此是**三件产物的组合**，而不是一次纯写入迁移。

- **产物**
  1. `src/mnemoseed_local/storage/score_store.py`：当前态表、f32 量化写入（`float(numpy.float32(v))`）、缺行默认解析、`BEGIN IMMEDIATE` 单事务批写、`updated_seq := last_insert_rowid()`。
  2. **播种**：首次打开时把五个评分列从向量表复制进来（真实副本 21,894 行 → 2,334,720 B），记录 `seeded_at` 与行数；幂等（已有 `seeded_at` 即跳过）。
  3. **唯一的读取接缝** `ScoreReader`：覆盖全部旧读者——`retrieve/hybrid.py:298,319`、`decay/sweeper.py:226,306`、`capture/stamper.py:337`、`decay/rebuild.py:87`、`daemon/memory.py:1174,2088,2173,2843,2954`、`eval/recall_harness.py:503`、`eval/rescue_harness.py:162`。
- **写入者**：强化队列（`decay/reinforce.py:137`）、sweeper（`decay/sweeper.py:235`）、`rebuild_pin_weights`（`decay/rebuild.py:94`）、drain 的近重复路径（`capture/stamper.py:362,390`）。**边界声明**：`capture/*` 在 #472 v4 的 denylist 上（`472-fragment-compaction-v1.md:156`）；本次改动只是把第 2/3 次存储调用换个目的地，不改一类语义，理由写进 PR。
- **AC**：AC-1（强化后向量表 Δ=0）；AC-3（播种逐位相等）；AC-4（缺行四种场景）。
- **不回滚**：旧向量列在 S3 之前仍然存在，但**已不再被写入**；因此 S1 的回滚只能是「删 `scores.db` 并重新播种」，而不是「删表回到原状」——这一点必须写进 PR，不许沿用 v1 的说法。
- **门**：全量 pytest + ruff + format + mypy；播种 oracle 必须在「把播种值改成 `round(v, 3)`」的变异下变红。

## S2 — 读路径拆分（静态准入 + 精确打分 + 完整集合上判下限）

- **产物**
  1. `StaticAdmission` / `DynamicRank`；读路径按设计 §3.3 的六步顺序（**下限在截断之前**）。
  2. `[recall] path = legacy | split`（默认 `legacy`）。**不能用 `[storage]`**：`LAYER_TYPES`（`config.py:37`）对未知键在加载时抛 `ConfigError`（`:622-624`）。默认值加进 `tests/test_recall_config_keys.py`。
  3. **向量面契约**（设计 §5 的五点），含 `face.version == table.version` 否则重建、过期失败开放回退扫描。
  4. **分页读者修正**：`_focal_scan`（`daemon/memory.py:2062`）与 `_non_focal_count`（`:2162`）在 `_SCAN_PAGE_LIMIT = 50`（`:158`）下不得因下限离开存储过滤而按密度截断。
- **双路径纪律（三条，缺一不可）**
  - (a) 开关只在启动时读一次，同时写入启动日志与 `/status`；
  - (b) `tests/contract/test_contract_vector.py` 在**两条路径**上参数化运行；
  - (c) S4 用 grep 证明代码中不再出现 `recall_path`。
- **基线前置**：S2 必须先测出 `legacy` 在 21,894 行上的**端到端召回 p50**（当前不存在这个数字），否则 AC-5b 无法判定。
- **AC**：AC-2（同 seed 同查询集 top-20 逐字节相等）；AC-5a/5b。
- **回滚**：开关切回 `legacy`（S1 的 `scores.db` 保留，两条路都不读旧列）。

## S3 — 迁移（独立 verb，daemon off 时运行）

- **产物**：`migrate` verb（`--dry-run`）；把五个评分列读入 `scores.db`；**重建**向量表为不含这五列的形状；迁移前快照；失败注入回滚；版本门。
- **前置完整性**：`split` 要求 `scores.db` 的播种水位 ≥ chunk 行数，否则以**具名**完整性错误拒绝启动（绝不静默降级为默认解析）。
- **时间预算**：`off` 的 15 s 轮询（`cli.py:422,531`）不等待迁移；迁移动手前必须先打印预计字节（磁盘 ≈ 3×）。
- **AC**：AC-6（dry-run 不写盘；真实副本跑通；失败注入字节级回滚）；AC-3 在迁移后复跑一次。
- **回滚**：只有恢复迁移前快照一条路（旧二进制无法读新表）。

## S4 — 切默认 + 文档收口

- **产物**：默认 `[recall] path = split`；删除 `legacy` 路径与旧列读取；碎片常量按设计 §3.6 重推导（且不低于 `MIN_CYCLE_SPACING_S`）；`472-fragment-compaction-v1.md` 顶部加 supersede 横幅（碎片常量归属 481）并在其 slices 指回；`#472` 的去留仍由 owner 裁定，不在本片断言。
- **AC**：AC-7（文档 diff）；全量门；一份前后对照（召回延迟 + 存储增长，真实副本同查询集）。
- **回滚**：S3 快照。

## S5 — ANN 与物化带（**不在本批**）

- 触发：AC-5 的双条件阈值被**真实观测**越过（不是外推）。
- 内容：物化准入带、ANN 后端选择、nprobes 与 recall 的明确契约（#477 已证 nprobes 不全时 recall 0.33/0.15）。
- 前置：先立独立设计门。

## 依赖

`S1 → S2 → S3 → S4` 串行。S2 的向量面契约与基线测量可在 S1 合并前开始**读/测**，但实现排在其后。

## 合并

每片一个 PR（`Part of #481`），全部落地后由 S4 的 PR 关闭 #481；S5 另开 issue。
