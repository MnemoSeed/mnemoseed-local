# S5′ 设计 delta r1：S5b 实测与顺序改判

> 基线：`481-s5-prime-v1.md`（`d153423`）。本文件只追加：S5b 的实测、对 v1 触发/AC 数字的更正、以及 owner 2026-12-07 裁定的顺序（**compaction 先行 → S5e → S5d**）。
> 理论锚：**不借用（工程控制面 / 实测性能）**。

## R1 — S5b 实测：主导段是 hydrate，不是扫描也不是评分 join

21,894 行、120 查询 ×3（**旧**仪器只对照 id 与相似度：该口径 360/360 一致、p50 残差 0.34 ms；**现**仪器对照完整 stamp、融合分数与顺序：每次 60 样本 60/60 一致，残差 p50 随样本数与热态在 **0.3–12 ms** 之间；artifact 见下）：

| 阶段 | p50 ms | 占比 |
|---|---|---|
| **hydrate（`_rows_by_ids`，80 行窗）** | **483.9** | **56.0%** |
| admit（`_admitted_ids`） | 201.8 | 23.4% |
| score_join（`get_many`） | 82.3 | 9.5% |
| face_rank | 49.7 | 5.8% |
| gate | 15.5 | 1.8% |
| fuse | 7.3 | 0.8% |
| **总（search）** | **864.1** | 100% |

复跑范围（同一只读副本，见 artifact）：60 样本（30×2）为 hydrate **56.0% mean** / score_join 9.9%、残差 p50 5.6 ms；360 样本（120×3）为 hydrate 55.7% / score_join 10.2%、残差 p50 0.34 ms；compacted 副本 60 样本残差 p50 8.6 ms。残差 p50 随样本数与热态在 **0.3–12 ms** 之间浮动（`eval/2026-12-07T12-27-01Z-read-path-stages.json`、`eval/2026-12-07T06-39-05Z-read-path-stages.json`、`eval/2026-12-07T12-27-51Z-read-path-stages.json`）。对照的是**完整 stamp + 融合分数 + 顺序**（当前仪器口径），不是只比 id。

## R2 — 形状更正：live fragments 1,661，不是 16,746

S5b 首版把「保留版本的数据文件数」（16,746）当成 live 形状；真实 live 形状是 **1,661 fragments / 1,040.0 MiB（`stats().total_bytes`）/ 129,194 tombstone 行**（与 #476 的 1,661 一致）。指标已在 `44755c7` 修正（`admission_walk` 同时报 live fragments/live deleted/live bytes 与磁盘历史计数），S5b 的「fragment-bound」结论不变。**取数口径**：任何「多少文件/碎片」的主张必须写 live，不写保留版本。

## R3 — compaction 有界实验：一次 `optimize()` 去掉 73% 的 seam

同一副本、非破坏性 `optimize()`（52.4 s，无 prune，ids sha256 与样本文本前后一致）：

| 指标 | 前 | 后 |
|---|---|---|
| live fragments | 1,661 | **1** |
| tombstone 行 | 129,194 | **0** |
| live bytes（`stats().total_bytes`） | 1,040.0 MiB（1.016 GiB） | **152.9 MiB** |
| **seam p50** | **948.5 ms** | **255.5 ms（−73.1%）** |
| hydrate | 533.1 ms | **51.2 ms（−90.4%）** |
| admit | 217.8 ms | **31.0 ms（−85.8%）** |
| score_join | 87.9 ms | **84.4 ms（33.0%，最大段）** |
| face_rank | 56.7 ms | 51.6 ms（20.2%） |

磁盘历史未回收（**4,684.8 → 4,838.6 MiB**，即 4.58 → 4.73 GiB；口径为全树文件大小，含保留版本的 data files 与 manifests）。版本元数据的 `total_files_size` 是另一个口径：1,113,281,761 B = 1,061.66 MiB = 1.037 GiB（live 数据文件含文件级开销）。回收需要破坏性的 `cleanup_old_versions`，**未做**。

可复跑工件：`python -m mnemoseed_local.eval.compaction_probe --home <copy> --out eval`，唯一调用为 `optimize(cleanup_older_than=timedelta(days=3650))`（不复旧版本）；新建未 compact 副本复跑 46.3 s、1,661 → 1 fragments、129,194 → 0 tombstones、ids sha256 前后一致 `577ecc80…`（`eval/2026-12-07T15-08-34Z-compaction-probe.json`，记录不含 prune 计数）。墙钟区间 44–52 s（三次同参数运行）。

## R4 — 顺序改判（owner 核定）

compaction 是**前置维护动作**，不是 S5 的竞争者。顺序：**compaction 维护设计/实现 → S5e（现在 33% 的 score_join）→ S5d（已缩到 31 ms / 12%）**。hydrate 与 face_rank 两者都不动；要让带买下 hydrate，带必须携带召回形状（v1 §3 明确不物化），本 delta 不改变该决定。

## R5 — AC-5b 与触发值必须重测

v1 §4 的 store p50 ≤850 ms 与触发输入 `band_us_per_row = 38.7` 都取自**未 compact** 的形状；compacted 后同一 seam 是 **255.5–278.4 ms / 11.67–12.72 µs/row**（两次复跑，3.7×）（`eval/2026-12-07T07-37-14Z-read-path-stages.json`、`eval/2026-12-07T12-27-51Z-read-path-stages.json`）。在 compaction 维护未定义前，**不得发布任何触发值或 ANN 评估**；S5h 改为在「重建 + compacted」形状上重测，并同时报告 live fragments/tombstones。

## R6 — 新切片与未决

- **S5p（新，设计门）**：compaction 维护动作——何时/频率/在 boot 还是 idle、非破坏 `optimize` 与破坏性 `cleanup_old_versions` 分开裁定、成本（21.9k 实测 52 s；300k/1M 未测）、失败/中断/并发写者（#495 claim）、Windows 文件锁、可观测面与 CLI/doctor 暴露、回滚。
- **S5e/S5d 重排**：S5e 为主，S5d 为小片；原先「S5d 是主菜」的判断作废。
- **U4 页长**：`_admitted_ids` 的 `LIMIT 50,000 OFFSET n` 在 170k 已二次倾向（300k 1,014 ms、末页 0 行仍 167 ms）；它与 compaction 同属「形状/读路径」问题，归 S5p 或独立切片裁定，**不在本 delta 直接改**。
- **prune**：破坏性、需单独 owner 裁定；本实验只证明非破坏 `optimize` 的收益。
