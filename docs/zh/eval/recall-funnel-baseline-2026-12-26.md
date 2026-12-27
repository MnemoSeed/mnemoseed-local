# 门控感知召回漏斗诊断基线（S1b，#596）

> **Supersede 注记（S5 之后）**：本记录测量时的产品默认窗口为 `vector_top_k=20`（k=20、2k=40、4k=80；`window: 20`），产品默认在 S5 之后为 `vector_top_k=24`（k=24、2k=48、4k=96）。本文件的原始数字与结论保留不改写，仅作为历史诊断记录；不得把 `window=20` 当作当前产品默认，也不得把本记录的窗口成员关系直接与 S5 后的读数逐项比较。

- 日期：2026-12-26（本地日期；测量 UTC 时间为 2026-12-25T23:19:34Z–2026-12-25T23:28:17Z，报告 `generated_at` 为 `2026-12-25T23-28-15Z`）
- 性质：**诊断记录，非签署、非产品声明、无质量结论**。不使用读者所见的“签名探针集”；不宣称达到 PRD-549 的 95% 目标；不改变产品行为或在线 home。
- 依据：PRD-593 D4/证据/停止条件/S1b 行；issue #596 及其评论；S1 已合并的共享漏斗助手（commit `82fb8a4`）；遗留 `src/mnemoseed_local/eval/recall_coverage.py` 路径。
- 被测代码版本：
  - 基线与代码 revision：`6744c1c7ad50facc3237907ae62301a752d72d2d`（分支 `batch/596-funnel-baseline`，基 commit `6744c1c`）。
  - 已合并的 S1（门类 fate、放宽窗口、基于 ScoreReader 的目标事实）：`82fb8a4`。
  - **S2（显式召回去掉衰减/合并门）与 S3（预算截断）尚未合入**；本次测量运行在仍保留显式衰减门与 `consolidated=False` 过滤的产品版本上。
  - 本次 S1b 改动仅在评测侧：`eval/recall_coverage.py` 接入 S1 的实时目标事实/门控语义与放宽窗口、兼容当前 home 布局（`scores.db`/SQLite 临时边车），以及测试；未改产品排序、存储或在线 home。

## S7 基线时钟协议

历史 S1b 结果为非中性，不能直接作为 S7 基线。新流程每次运行使用全新且一致的还原副本，固定同一种子、代码、模型与配置，采用备用回环端口，不复用已写入副本。

遗留 `recall_coverage` 启动已核查的中性应用，不执行启动衰减清扫或服务强化，记录 `method.decay_clock = snapshot`，并在服务前从复制分数生成目标事实。`_recency_cuts` 按语料纪元计算三分位。墙钟 `generated_at` 仅为元数据，不是衰减时钟。归因前先比较逐目标衰减事实与 fate 计数。

不采用全局冻结时钟，也不主张排序对墙钟不变、逐字节输出或 S7 质量结论。已测合成证据为第 1 天与第 365 天、相同夹具并启用衰减，遗留目标衰减为 1.0 对约 0.0000158，修正后两者均为 1.0，fate 同为 FLOOR_KILLED。没有真实语料结果。

## 1. 来源副本与指纹

- 冻结语料源：`G:\Development\MnemoSeed\mnemoseed-local\eval\corpus-baseline-home`（只读；未改动）。
- 隔离临时副本：`G:\Development\MnemoSeed\mnemoseed-local-596\.eval-rigs\s1b-596\corpus-s1b\corpus`（由冻结副本 `copy_corpus` 复制；54,620 个文件，5,651,825,724 字节）。
- 源副本快速指纹（路径/大小/mtime，`_store_state_digest`）：`4aca6064b23243e64617864134a9312d0cb04bad5b2d6c0bebee69c408040f82`，54,613 个文件。
- 复制后完整内容清单（`copy_corpus` manifest，`code_revision` 固定为上述 revision）：
  - `corpus_manifest_sha256`：`ce31fabcdcc22ea924cb89bff6a93effdd92cd3878e9ba200f066b6edd074d6d`
  - `config_sha256`：`843b677c83766f69486c2a16d2176ed4993b55922a3534a18beda5b96d2662f8`
  - `embedder_model_version`（清单生成时）：`bge_m3_onnx@c00203729b8e08bb`
- 运行前副本可写状态指纹（`copy_state`，path/size/mtime，排除 `models/` 与 `config.toml`）：`5d8fd426d521997b7d20deb29f895d115bcc16acee947b019a85f1593035e85e`，54,612 个文件，`recorded=true`，`matches_baseline=true`。
- 运行时 embedder 身份（记录 `model_staging`）：`bge-m3@d4aa68e380735465`（3 个文件，前后一致 `changed=false`，`resolved=true`，`disposition=cached`）。
- 副本准备记录（仅临时副本内操作，冻结副本只读）：
  1. 清理复制自冻结副本的 SQLite 临时边车文件（`isolated.db-shm`、`isolated.db-wal`、`meta.db-shm`、`meta.db-wal`；旧清单校验不接受这些传递文件）。
  2. 冻结副本为 score-store 拆分前的旧布局，当前产品内核拒绝启动（`score store seed is None (0 score rows) for 21894 vector rows`）。因此在临时副本上执行 `MNEMOSEED_LOCAL_HOME=<copy> uv run mnemoseed-local migrate`：`rows=21,894`、`seeded_now=21,894`、`carried_forward=0`、`orphan_scores=0`、`dataset_id=51089048f11c4567a4bb1b9dba5d33ea`；迁移快照已移出副本到 `.eval-rigs\s1b-596\migration-snapshot`。

## 2. 命令与运行时间（预登记）

- 临时副本指纹/清单与 `copy_corpus`：`uv run python .eval-rigs/s1b-596/prepare_copy.py`（复制+清单 491.7 s；含全量内容哈希）。
- 旧快照迁移到当前 score-store 布局：`MNEMOSEED_LOCAL_HOME=<copy> uv run mnemoseed-local migrate`（51.5 s）。
- 诊断命令：

```powershell
uv run python -m mnemoseed_local.eval.recall_coverage `
  --home .eval-rigs\s1b-596\corpus-s1b\corpus `
  --out .eval-rigs\s1b-596\out `
  --seed 20261127
```

  （实际执行使用绝对路径；`MNEMOSEED_LOCAL_HOME` 与配置均指向该临时副本；不使用端口 7788，不触碰在线 home。旧端口分配为动态空闲回环端口。）
- 诊断运行耗时：523.3 s（约 8.7 分钟）；总计副本准备约 17.8 分钟。
- 输出记录：`.eval-rigs\s1b-596\out\2026-12-25T23-28-15Z-recall-coverage.json` / `.md`（临时目录产物，未随仓库提交；本文摘录聚合量与指纹）。
- 探针对齐：本次运行生成 60 条 source-backed 探针（30 paraphrase + 30 exact；seed `20261127`），与 `eval/2026-11-28T10-54-15Z-recall-coverage.json` 的 `probe_id`、`family`、`source_chunk_id`、`query` **集合与顺序完全一致**（60/60）；未修改探针。
- 测量健康检查：`windows`：`vector_top_k=20`、`graph_top_k=20`、`fused_pool_bound=40`、`max_wire_pool_size=20`、`max_vector_hits=20`、`wire_pool_within_bound=true`；`settle`：61 次 flush、0 次超时、最终 settle 成功；wire `served_entries` 0–8，`tokens_used` 中位数 744，`dropped_count` 0–17。

## 3. 逐家族与总体结果（fate v2）

`FATE_VALUES` 顺序：`SERVED, CONSOLIDATED_GATED, DECAY_GATED, POOL_MISS, FLOOR_KILLED, DEDUP_COLLAPSED, RANK_CAPPED, BUDGET_KILLED`。

| 家族 | 探针数 | SERVED | CONSOLIDATED_GATED | DECAY_GATED | POOL_MISS | FLOOR_KILLED | DEDUP_COLLAPSED | RANK_CAPPED | BUDGET_KILLED | hit-rate@8 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| paraphrase | 30 | 0 (0.00%) | 1 (3.33%) | 29 (96.67%) | 0 (0.00%) | 0 (0.00%) | 0 (0.00%) | 0 (0.00%) | 0 (0.00%) | 0.00% |
| exact | 30 | 0 (0.00%) | 1 (3.33%) | 29 (96.67%) | 0 (0.00%) | 0 (0.00%) | 0 (0.00%) | 0 (0.00%) | 0 (0.00%) | 0.00% |
| **总体** | **60** | **0 (0.00%)** | **2 (3.33%)** | **58 (96.67%)** | **0 (0.00%)** | **0 (0.00%)** | **0 (0.00%)** | **0 (0.00%)** | **0 (0.00%)** | **0.00%** |

- 主导损失：`paraphrase = DECAY_GATED`，`exact = DECAY_GATED`，总体 `dominant_loss = DECAY_GATED`。按 PRD-593 D4 的 `stop_rule` 规则，主导损失为 `DECAY_GATED` 时应返回 `reopen_admission`。
- 门细分（`gate_detail`）：`decay_below_floor` 58 条，`consolidated+decay_below_floor` 2 条；`rescue_cue_below_min` 0 条；`target_explicit_pin` 命中 0 条；`target_consolidated` 命中 2 条。
- 目标事实（ScoreReader overlay，召回前读取）：`target_decay_weight` 最小 0.00607、中位 0.12708、最大 0.39417（全部 < 0.4）；`target_tokens` 最小 17、中位 173.5、最大 5,054（总体；paraphrase 中位 125，exact 中位 217）。
- 产品窗口成员：三个深度（k=20、2k=40、4k=80）产品过滤下目标命中均为 0/60；因此全部门控/预算/排序类后续桶均为 0（fate 阶梯先判门控，再判窗口）。

## 4. 放宽窗口（gate-relaxed）诊断

放宽窗口仅按 `profile_id` 过滤（不加衰减/合并/其他门），深度与产品窗口一致（1k/2k/4k × `vector_top_k=20`）。

| 家族 | 放宽窗口 k 命中 | 放宽窗口 2k 命中 | 放宽窗口 4k 命中 | 放宽首次命中 k / 2k / 4k / 无 | 放宽深度恢复（2k / 4k） |
|---|---:|---:|---:|---|---|
| paraphrase | 13/30 (43.33%) | 17/30 (56.67%) | 18/30 (60.00%) | 13 / 4 / 1 / 12 | +4 / +1 |
| exact | 24/30 (80.00%) | 25/30 (83.33%) | 28/30 (93.33%) | 24 / 1 / 3 / 2 | +1 / +3 |
| **总体** | **37/60 (61.67%)** | **42/60 (70.00%)** | **46/60 (76.67%)** | **37 / 5 / 4 / 14** | **+5 / +4** |

- 门控目标在放宽 k 窗口恢复：`gated_in_relaxed_k = 37/60`（61.67%）；其中 `relaxed_k_by_fate`：`DECAY_GATED` 36、`CONSOLIDATED_GATED` 1（paraphrase：`DECAY_GATED` 13；exact：`DECAY_GATED` 23、`CONSOLIDATED_GATED` 1）。
- 含义（仅诊断）：37 条被门拦截的目标在去掉衰减/合并门后实际位于候选窗口 k=20 内；另有 14/60 即使在放宽窗口 4k=80 内也未出现（其中 paraphrase 12、exact 2），这部分才属于放宽口径下的窗口/候选生成外目标。由于本次所有目标都已被门挡在候选池之前，无法从本次结果观察 `FLOOR_KILLED`/`DEDUP_COLLAPSED`/`RANK_CAPPED`/`BUDGET_KILLED` 的残余分布。

## 5. 与 2026-11-28 记录的比较注意事项

- 旧记录 `eval/2026-11-28T10-54-15Z-recall-coverage.json` 使用旧口径（4 个 fate：`SERVED 7/60 (11.7%)`、`POOL_MISS 39/60 (65.0%)`、`FLOOR_KILLED 0`、`BUDGET_KILLED 14/60 (23.3%)`，hit-rate@8 11.7%），没有门类 fate、没有目标事实、没有放宽窗口，也不是 score-store 拆分后的测量路径。
- 探针输入相同（同一 seed 的 60 条探针、同序同 ID/查询），但**不可直接相减或当作同条件对比**：
  - 口径不同：旧 `POOL_MISS` 中的很大一部分在本口径下会先落入 `DECAY_GATED`/`CONSOLIDATED_GATED`（PRD-593 证据复核也指出这一点）；
  - 代码版本不同：旧记录早于 S1/D4，也早于当前基线的 score-store 拆分与读取路径；
  - 时间/衰减状态不同：冻结副本的 score 列快照本身已按时间固定（迁移前快照中 60 个目标里 31 条 `<0.4`、29 条 `>=0.4`、最高 1.0；仅作漂移说明，不作分类依据），而本次真实启动时 daemon 的 decay sweep 按当前时钟把全部 60 个目标压到 `<0.4`（最大 0.39417）。因此旧记录的 `SERVED`/`BUDGET_KILLED` 桶在本次均不再出现，且旧 `BUDGET_KILLED=14` 不能与本次 `0` 直接比较。
- 本次结论只回答“当前 revision + 当前时钟 + 旧 60 条探针下，门控感知漏斗如何分桶与放宽窗口能恢复多少”；不构成质量提升/回归结论，也不代表 S2–S6 的收益。
- **停止条件判读（PRD-593）**：本次运行门控损失占主导（58/60 落入 `DECAY_GATED`、2/60 落入 `CONSOLIDATED_GATED`，60/60 均被门排除；放宽窗口中 37/60 位于 k=20 内，14/60 即使放宽到 4k=80 也未进入），因此本次不触发“真实窗口 miss 仍是主导且与门/预算/重复无关”的分支；但墙钟 decay sweep（#618）把快照衰减压到门下的效应，使本次无法判断 S2 之后的窗口 miss 主导性。处置：按 S2/S5 继续候选生成/词法并集方向，但不把 S2–S6 的收益当作已证明；S7 必须在固定时钟（pinned clock）下重新评估。
- **版本与复核说明**：本次测量运行在 `6744c1c`（早于 S3 `558bac3` 合入）；由于全部 60 个目标都在 assemble 之前被门控排除，S3 的预算截断不会改变本次 fate 桶（`BUDGET_KILLED=0` 也因门先判），S2/S3 合入后的分布按 #618 re-run note 重测。

## 6. 限制（限制条件与不可外推项）

1. **旧机械探针、未签署集**：探针来自冻结语料基线的旧机械构造（paraphrase 仅做机械剥词/模板，exact 为逐字片段；非模型改写，非 PRD-549 的 tune/judge 签署探针集）。探针集本身未签署，本记录不用于签署或声明。
2. **快照衰减与时钟漂移**：冻结副本是 2026-11-27/28 的快照；本次测量在 2026-12-26 进行，daemon 启动即运行 decay sweep 并以当前时钟重算全部 chunk 的当前衰减权重（ScoreReader overlay 读取的是当前 score store 状态，而非行内冻结列）。因此本次几乎全部目标衰减到门以下；衰减速率、重要性/学习机制及真实时间流逝均会影响结果，不能把本次桶分布当作快照原初状态或未来状态。
3. **时间与时钟**：报告时间戳为 UTC（2026-12-25T23:28:15Z），记录日期按本地日期（2026-12-26）；decay sweep 与时钟相关；运行期间 `/memory/recall` 会对被服务 chunk 做既有强化写入副本，因此每份副本只测一次（本次未重跑同一副本）。
4. **旧布局迁移与清理**：临时副本在冻结副本基础上删除了 SQLite 临时边车，并执行了 `migrate`（从旧 score 列播种 `scores.db` 21,894 行、重建去列数据集）。迁移本身验证逐位保留源 score 列，但随后 daemon 启动的 decay sweep 会按当前时钟推进衰减；这两步都是运行前提，记录在案以便复核。
5. **测量路径**：本次使用遗留 `recall_coverage` 路径的 `_funnel`（已接入 S1 共享的 `_classify_fate`、`_target_gate` 目标事实语义、实时 retriever/assembler 配置与放宽窗口），而非 `realcorpus_recall` 的 ProbeSet/neutral surface 驱动；两者共享同一 fate 阶梯与门控语义，但 legacy 报告字段与 wire 采集路径与 shared funnel v2 字段不同（legacy 记录 `relaxed_depths`/`relaxed_first_depth`，shared 报告为 `relaxed_windows`/`relaxed_first_window`）。
6. **不可复核的随机/漂移项**：本次只测 60 条 source-backed 探针（`disjoint` 族按既有计划未运行）；embedder 缓存为本地 bge-m3 量化 ONNX；`/memory/recall` 的强化队列已逐探针排空（61 次 flush、0 超时）以保证候选成员测量稳定，但不消除 decay sweep 的时钟效应。
7. **文档保管**：本记录只包含聚合结果与指纹/ID，不含探针原文或 haystack 文本；原始逐条诊断 JSON 仅存在于临时副本工作区 `.eval-rigs/`（不随仓库提交）。
8. **逐条明细（可选未附）**：本文不附逐条探针表（紧凑性考虑）；逐条记录仅保存在上述临时 JSON，文档保留聚合与指纹。
