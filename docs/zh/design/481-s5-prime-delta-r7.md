# S5′ 设计 delta r7：S5h 的触发输入重测与发布

> 基线：`481-s5-prime-v1.md` §2（触发规则）与 §5 切片表（「S5h：重测并发布触发输入」）、delta r1–r6。本片是 S5 主线的最后一段，且**是测量片**：不实现 ANN 判定、不实现滞回、不新增配置键。本文件定义发布什么、在什么形状上、继承值如何标注。

## 代码现实（逐条核实）

- 仓库**没有任何 ANN 触发/滞回代码**：`index_state`（`factory.py:172-194`）只发布 `path`/`identity`/`band_rows`/`band_bytes`/`band_build_us_per_row`/`band_built_at`/`band_commit_mib`/`change_seq_lag`。v1 §2 的「启动时决定 / INFO 一次 / 滞回」**没有对应实现**。
- v1 §2 的 `band_us_per_row` 定义是**读成本**（`store p50 × 1000 / band_rows`，继承值 38.738），而 S5f 已按 owner 追认把**发布字段**改名为 `band_build_us_per_row`（**构建成本**）。两者不是同一个量，**读成本没有产品字段，只能活在工件里**。
- 触发判据（v1 §2）：`band_rows ≥ 1,000,000`、`band_us_per_row ≥ 1.0`、store p50 `≥ 250 ms`，外加 `band_commit ≥ 3.0 GiB` 的单列观察。
- 真实语料只有一份：`eval/corpus-baseline-home`（legacy 形状，21,894 行），S5g 已验证「副本迁移后可用」，且 baseline 只读。

## R27 — 发布什么（每个数字必须带形状与出处）

| 数字 | 定义 | 来源 |
|---|---|---|
| `band_rows` | live 行数 | 实测 |
| `band_us_per_row` | **读成本**：`store p50(ms) × 1000 / band_rows` | 实测 |
| `band_commit_mib` | 带构建后立即读的进程私有提交 | 实测 |
| `band_bytes` | 带数组容量口径 | 实测 |
| `table_rows` | 向量表行数 | 实测 |
| `band/table` | 行数比 | 实测 |
| store p50 / e2e p50 | 现有 `read_path_parity` 的 `store_search` / `end_to_end` | 实测 |
| live fragments / tombstones / dim / 形状 | 形状指纹 | 实测 |

**每个数字必须并排给出形状**：`rows / dim / fragments / tombstones / compacted? / 配置指纹（[recall] rescue_floor、rescue_cue_min、代码常量 retrieval.min_decay、profile 集合）`。**跨形状或跨指纹的数字不得并排比较**（r6 R19 已定，本片沿用）。

## R28 — 在哪些形状上测

1. **真实语料（21,894 行，compacted）**——唯一可用真实文本形状。副本 + 单向迁移（同 S5g 的流程与四项前置：baseline 只读实证、迁移报告字段、post 形状、覆盖率缺 0）。
2. **170,000 行合成投影**——成本随规模的外推锚点，与 S5d 报告的 733.5 MiB / `select` 37.2 ms / `rank` 401 ms 对齐或替换。
3. **≥1,000,000 行合成投影**——v1 §2 的触发点本身。**内存受限时如实报告不可达**（1M × 1024 f32 ≈ 4.3 GB 矩阵），不得用外推值冒充实测值；外推必须标 `PROJECTED-from-<shape>`。

## R29 — 继承值如何标注（本片的核心交付之一）

v1/r1 里的 850 ms / 250 ms / 38.738 µs/row / 3.0 GiB / 141.7 ms 等全部是**继承值**（`INHERITED`），其中若干取自**已删除的路径或未 compact 的形状**。S5h 必须逐个给出三态之一：

- `MEASURED`：本片在具名形状上实测，附命令与路径；
- `RECOMPUTED`：由本片实测的组成量按定义算出（如读成本 = store p50 × 1000 / band_rows）；
- `INHERITED-NOT-COMPARABLE`：无法在本片重测，写明为什么（路径已删、形状不可复现、内存不可达）。

**禁止**把 `INHERITED` 数字当作实测引用，也禁止为了凑齐条件而替换形状。

## R30 — 触发判定与结论

按 v1 §2 的三条 + 一条观察，逐条件给出「实测值 vs 门槛 vs 满足否」，最后给一个**明确结论**：ANN 是否被触发。若未触发，写出**距离最近的一条**还差多少（这决定未来是否需要重测）。

**本片不实现**：ANN 判定代码、滞回状态机、每日重采样、「启动时 INFO 一次」的日志。它们目前都不存在；若 owner 之后要它们，另开一片并带自己的设计门。本片只发布**它们将会读到的输入**。

## R31 — 纪律

- baseline 只读：跑前跑后文件集合 + 摘要（**含新增文件**）一致；`--home` 落在仓库 `eval/` 下由 S5g 的守卫直接拒绝。
- 副本、快照、合成形状跑完删除；峰值磁盘与耗时如实记录。
- 复用 S5g 的 parity/成本仪器，**不新开第二套测量代码**；共享逻辑走现有 `read_path_parity`/`read_path_stages`。若必须新增，先报告理由。
- 产物进 `docs/zh/design/` 的实测记录（`/eval/` 被 gitignore，工件不会进仓），并附聚合摘要与首个分歧。

## R32 — oracle

1. **形状自证**：每个数字的 payload 必须能独立回答「这是哪个形状」；缺字段即视为无效记录。
2. **规模律**：170k 与 21.9k 的读成本差不得超出仪器噪声解释范围；若超出，报告而不是取平均。
3. **Baseline 只读**：摘要前后一致（S5g 已有该 oracle，本片复用）。
4. **不可达即声明**：1M 若跑不动，必须留下失败原因与已有外推的标注，不得静默省略。
