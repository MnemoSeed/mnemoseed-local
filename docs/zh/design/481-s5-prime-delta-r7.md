# S5′ 设计 delta r7：S5h 的触发输入重测与发布

> 基线：`481-s5-prime-v1.md` §2 与 §5、delta r1–r6。本片是**测量片**：不实现 ANN 判定/滞回、不新增配置键。初稿（r7a）被独立设计 QA 判 **NOT CLOSABLE（7 B / 9 I，全部编辑级，代码现实一节为真）**；本版按 16 条更正重写。

## 代码现实（逐条核实）

- **仓库无任何 ANN 触发/滞回代码**：全树没有 `hyster`/`ann_trigger`/`nprobes`/`ivf` 的实现；`RECALL_PATHS = {legacy, split}`；`index_state`（`factory.py:172-194`）只发布 `path`/`identity`/`band_rows`/`band_bytes`/`band_build_us_per_row`/`band_built_at`/`band_commit_mib`/`change_seq_lag`。
- v1 §2 的 `band_us_per_row` 是**读成本**（`store p50 × 1000 / rows`，继承 38.738）；S5f 按 owner 追认把**发布字段**改名为 `band_build_us_per_row`（`elapsed×1e6/rows`，**构建成本**）。仪器里读成本叫 `us_per_row_store_search`。**两者不得并排。**
- **门槛**：`band_rows ≥ 1,000,000`、`band_us_per_row ≥ 1.0`（µs/row）、`store p50 ≥ 250 ms`；`band_commit ≥ 3.0 GiB` 是**观察**——v1 §2:21 已裁定「RSS 单独越线不切 ANN，只打开收窄准入带」。
- **语料在主 checkout**：本 worktree 没有 `eval/`（gitignore），守卫靠 linked-worktree 解析；记录必须写**绝对路径**。
- **v1 U4 的 `OFFSET` 已是历史**：第 1 步与 face 走查改游标分页（`84ebe63`），1M 的强制扫是**单趟 O(rows)**。
- **迁移不 compact**：`migrate.py` 无 `optimize()`。baseline 是 **1,661 fragments / 129,194 tombstones**，迁移后仍如此。

## R27 — 发布什么（每个数字带形状与出处）

| 数字 | 定义 | 来源 |
|---|---|---|
| `band_rows` | `len(face)` | 同 run 实测 |
| `band_us_per_row` | **读成本** `store_search.p50_ms × 1000 / rows`，单位 **µs/row** | 同 run |
| `band_commit_mib` | 带构建**后**立即读的私有提交 | 同 run |
| `commit_before_mib` | 同一次构建**前**的私有提交 | 同 run（已在日志里，未发布） |
| band 的**边际**提交 | `after − before` | 派生 |
| `band_bytes` | 带数组**容量**口径 | 同 run |
| `table_rows` | `_table.count_rows()` | 同 run |
| `admitted / band_rows` | **准入占比**（取代恒为 1.0 的 `band/table`） | 同 run |
| store p50 / e2e p50 / 逐段 p50 | 现有仪器 | 同 run |
| shape | `rows / dim / fragments / tombstones / compacted? / 仪器常量 / 测量 commit` | 同 run |

**有效性条件（缺一该记录作废）**：
1. 分子分母**同一 run**：`rows == face_rows`；禁止拿 `/healthz` 的 `band_rows`（另一个进程）当分母，禁止跨 run/跨进程拼。
2. **指纹 = 仪器常量** `min_decay=0.4`、`pin_min_decay=0.15` + 模板配置 + 测量 commit 的代码常量。**home 自配的 `[recall] rescue_floor` 不进这个数**（仪器会覆写 `config.toml`，模板里没有 `[recall]` floor/cue）。

## R28 — 形状与合成替身的等价条件

**1. 真实语料（21,894 行，**必须 compacted**）**：副本 → 单向迁移（S5g 四项前置）→ **compaction**（`optimize()`）→ 测量。报 compact 前后 `live fragments / tombstones / live bytes`。
**理由**：baseline 是 1,661 fragments / 129,194 tombstones，迁移不 compact；不 compact 就测会得到 **948.5 ms 级** seam 却贴「compacted」标签（3.7× 错标）。

**2. 170,000 行合成**：中锚（与 v1 的 100 ms 穿线点、r2/r4 的 170k 实测同一锚）。**S5d 的 733.5 MiB 可作 `band_bytes` 同形复核**（=1.1×170k×4096+列），但 **`select` 37.2 ms / `rank` 401 ms 是带级微基准，不得与 store p50 并排**。

**3. ≥1,000,000 行合成**：v1 的触发点。
- **内存底账**：`_build_face` 把每页 Arrow 缓冲以零拷贝视图留在 `entries`，最后才分配容量矩阵 ⇒ 峰值 ≈ 页缓冲 3.81 GiB + 容量矩阵 4.20 GiB + 1M 行 Python 对象 0.4–0.6 GiB ≈ **8.5–9 GiB 空闲物理内存**（不是 4.3 GB）+ 4.3 GiB 磁盘。
- **构造前**记录 `free_physical`/`free_commit`（不达标即**不构造**，不是跑完再记）；低于 12 GiB 直接 `UNREACHABLE-DECLARED` 并写实测读数；不得缩小形状代替（300k 不能顶 1M）。

**合成替身的等价条件（缺一条，替身不成立）**：
1. `rows == count_rows == len(face)` = 1,000,000（无 tombstone）；
2. **准入占比 96.9%**：**口径更正（2026-12-12 实测）**——96.9% 是**静态准入**（consolidated 旗标），不是 decay floor；decay floor 是 `gate` 段，真实语料上为 **49.31%**（10,459/21,209）。执行时同时满足两者：静态准入 96.87%（5,319 consolidated 行）、gate 47.87% vs 真实 49.31%、重采样的 `decay_weight` 在 0.4 门槛下 47.88% vs 真实 47.79%。**原句把份额归给了错误机制**，若按字面对无 consolidated 行的 store 施加会得到 100%。
3. **fragment 布局与对照臂一致**（compacted = 1 fragment）；拿 1 fragment 对 1,661 fragments 是 3.7× 的错标；
4. **score coverage 缺 0 + `score_meta.dataset_id` 配对**（否则 `_require_complete_scores` 拒绝启动）；
5. dim 1024 + `models/bge-m3` 在合成 home 里（模板硬钉）；
6. **探针集不共享**：`select_probes` 按 stride 从各自语料取 ⇒ 两形状的 p50 不是同一批查询。

**规模律只在同一个生成器造出的合成族内比**（21.9k-synth → 170k-synth → 1M-synth）；真实 21.9k 只作独立参照，否则「规模」与「语料/碎片布局」同时动。

## R29 — 继承值的五态标注

| 标签 | 用于 | 例子 |
|---|---|---|
| `MEASURED` | 本片具名形状实测（附命令/路径） | 本次 store p50、band_rows |
| `RECOMPUTED` | 由本片实测组成量按定义算出 | 读成本；「store p50 触到 250 ms 需多少行」 |
| `SUPERSEDED-BY-<记录>` | 被后来同形测量顶替 | r1 的 864.1/483.9/201.8/82.3；r3 的 166.01 |
| `EXTERNAL-INSTRUMENT` | 换机器/换后端所得 | v1 的 141.7/95.1/98.8/143.3/306.3/27.9/82.1 ms |
| `FROZEN-THRESHOLD` / `FROZEN-ANCHOR` | **仍在效的判据**，不重测 | 1,000,000 / 1.0 / 250 ms / 3.0 GiB；AC-5b 的 850 ms/1,850 ms |
| `NOT-RUN-IN-S5H` | 本片名下列为可重测、但**本片未跑**（须写明为什么，且不得改标成 INHERITED） | 21,894 uncompacted（#527） |

**硬规则**：**凡本片能重测的具名形状，不得标 `INHERITED`**——只允许 `MEASURED`、`SUPERSEDED` 或 `NOT-RUN-IN-S5H`（后者须写明为什么）。本片能重测的清单（逐项点名）：21,894 **compacted**、21,894 **uncompacted**、170k 合成、1M 合成。禁止把可重测项标成「形状不可复现」。

## R30 — 结论行与范围栅栏

结论行**必须带 `shape-scope`**：

- 真实语料（21,894）：条件 1 差 46×（算术，不受测量影响）；**条件 3 与条件 2 是跑前预测，实测后覆盖**（`5 µs/row` 出自 r3 的 108.82，属 R29 禁止混用的继承值；compacted 重测后条件 3 可能翻成满足——r1 的 255.5–278.4 就在 250 附近）⇒ 预期**不触发**，`shape-scope=product-shape`。
- 1M 合成：三条在**构造上**必真 ⇒ `shape-scope=synthetic-only`，**不是产品结论**。
- **`3.0 GiB` 支在 1M 由条件 1 蕴含**（1M×4.3 KiB/行 ≈ 4.3 GiB），零独立证据；有效区间只在 ~730k–1M。真正的绑定条件是 store p50。
- **`RECOMPUTED` 的穿线行数必须按段合成**：常量段（hydrate/fuse）+ 行线性段（`stages.admit` / `stages.score_join` / `stages.face_rank`；带内 matvec 计时是 `matmul_p50_ms`）解 `常量 + µs/row × N = 250 ms`；**禁止**用总 p50 / rows 直除（那会把常量摊掉，本机实测约 1.9× 偏小）。该数字标 `PROJECTED-from-<shape>:row-linear-stages-only`（形状附录用 R28 的六条等价条件），**只能出现在输入表、不得出现在结论行**；1M 判 `UNREACHABLE-DECLARED` 时这是唯一允许的 1M 侧数字，不得另有裸外推值。

  **口径更正（2026-12-12 实测）**：上面的「常量段 / 行线性段」二分**在 170k 上不成立**——`gate` 实测随行数增长（0.79 → 1.22 µs/admitted row，7.8× 行数），把它算作常量会让 250 ms 的穿线解退化成 1,648 行，并让 1M 投影在 3,418.7 ms 与 4,402.5 ms 之间摆动。**投影必须同时报两种分档并标明哪一段是假设**，不得只发一个数。

**v1 §2:21 的运行期条款**（启动时决定、滞回 3 样本×1.25 / 驻留 7 天 / 0.8× 退出、每日重采样、INFO 一次 + 上 `/healthz`、配置变更重启 3 样本）**在本片不实现、在 v1 §5 无归属切片、在仓库无实现**；本片**不宣称**其满足。若 owner 需要，另开切片并带设计门（含滞回样本持久化面与 3 样本重置）。

## R31 — 仪器与纪律

- **不新开第二套测量代码**；预先授权两件**纯增**动作（不改 `run()` 签名与 10 个导入名）：① 报告加 `shape{...}` 与 `index{...}` 键（从 `stores.index_state` 读，不新增计时）；② 逐段归因走既有 `read_path_stages`。
- **形状稳定栅栏**：**不启动 daemon** 读 `/healthz`（会起 `MaintenanceLoop` 并 `optimize`，`decay.enabled=True` 会移权重）。只在 eval 进程内读 `stores.index_state`；跑前跑后 fragments/tombstones/live 行/`change_seq` 必须一致，否则记录作废。
- **逐形状模式**：真实 21.9k = cost（+ 可选 parity）；170k = cost + stages；**1M = cost + stages，不跑 parity**（分支等价已在 S5g 真实规模上结清）。默认 `--queries 24 --repeats 5`。
- baseline 只读（含新增文件摘要）；**`--home` 落在仓库 `eval/` 树（含 linked worktree 解析到的主 checkout）即由既有守卫直接拒绝**。副本、快照、合成形状跑完删除，峰值磁盘与耗时如实记录。
- **证据耐久**：每个形状的 cost/stages JSON 必须把聚合值（store p50 / e2e p50 / 逐段 p50 / `us_per_row` / band 各量 / `shape{}`）与 **run 间 spread 转写进本文件**；`/eval/` 被 gitignore，工件不进仓，**不得让 CLOSABLE 依赖仓库外的临时文件**。

## R32 — oracle（可判红）

1. **形状自证**：每份 payload 必须独立回答「这是哪个形状」；缺 `shape{}` 即无效。
2. **噪声与规模律**：每形状报 **≥5 个独立进程**的 run 间 p50 spread（max−min），这就是「仪器噪声」的定义。规模律**只**在同一生成器的合成族内、**逐段**判：行线性段（`stages.admit` / `stages.score_join` / `stages.face_rank`；带内 matvec 计时是 `matmul_p50_ms`）的 µs/row 差 ≤ `max(spread, 5%)`；超出即**报告并归因**（碎片数 / 准入占比 / 段占比），**禁止取平均、禁止只发总 p50 的「定律」**。
3. **Baseline 只读**：前后摘要一致（S5g 已有该 oracle，本片复用）。
4. **不可达即声明**：1M 跑不动必须留失败原因与前置读数，禁止静默省略、禁止缩小形状代替。

## S5h 实测记录（2026-12-12，写入冻结文档以满足 R31 证据耐久）

**环境**：真实语料从主 checkout `eval/corpus-baseline-home` 复制到 `G:\tmp\s5h-481\home`（54,620 文件 / 5.263 GiB），迁移 77.8 s，**随后 compaction 42.8 s**；170k 合成在 `G:\tmp\s5h-481\synth-170k`；跑完整体删除，峰值磁盘 **9.83 GiB**。每个形状 **5 个 cost 进程 + 5 个 stages 进程**（10 个独立进程）。

### 真实语料 21,894 行，compacted（`shape-scope=product-shape`）

- **baseline 只读**：`BEFORE == AFTER`；**54,620 文件、11 目录、5,651,825,724 B**；**`tree_sha256=3aaaa7b1c4f613d523d30d5f3f3099cfc3876229e33a6d7d843ec0a7fd719ad3`**，公式 `sha256("\n".join(sorted("<relpath>\t<sha256>")))`（正斜杠相对路径、逐文件字节哈希、无 mtime/mode）。内含无 `scores.db`/`-wal`/`-shm`、无 `migration-snapshot/`、无 `dataset.storage.json`。
  **旧值作废**：S5g 的 `83e2af37…` 与 S5h 初稿的 `a5968727…` 是**未留存公式的临时聚合**，复现不出，均由上式取代；两片的「组成」断言（文件数、三个禁止物不存在）各自独立成立。
- **迁移**（MEASURED）：`rows 21,894`、`seeded now 21,894`、`score_rows 21,894 / seed_state complete`、`carried_forward 0`、`orphan_scores 0`、`already_migrated False→True`、`restored False`、`dataset_id ba9629452a4448c0884e6bd8b774baf9`、`reclaimed 788,184 B`、post `score_columns_present=[]`、`vector_schema_version=2`。
- **compaction**（MEASURED）：fragments **1,661 → 1**、tombstones **129,194 → 0**、live **1,090,539,089 → 160,337,448 B**（1,040.0 → 152.9 MiB）；rows 与 `ids_sha256 577ecc80…03b4` 内容不变。
- **成本**（MEASURED，5 进程 p50 / spread）：store p50 **123.71 ms / 4.70（3.8%）**、e2e p50 **508.15 ms / 12.06（2.4%）**、`us_per_row_store_search` **5.650 / 0.214（3.8%）**、matmul 5.18 ms、face build 0.388 s / 94.1 MiB。 2026-12-15 同会话复测 **106.85 ms / 4.880（−13.63%）**：同形状、更低绝对值，成因未分离，不得并排当同一读数。
- **逐段**（MEASURED，5 进程 p50 / **run 间 spread**）：face_check 0.00/0.00 · admit 4.11/**0.25** · face_rank 23.52/**1.67** · score_join 5.82/**0.29** · gate 16.85/**1.86** · hydrate 55.41/**2.17** · fuse 6.42/**0.54** · **total 122.56 / 6.94（5.7%）**；admitted 21,209、gated 10,459（49.31%）、hits 20、fidelity 120/0 mismatch。
- **band**（MEASURED）：`band_rows 21,894`、`band_bytes 94.46 MiB`、`band_build_us_per_row 17.167`、`band_commit_mib 908.6`、`commit_before_mib 806`、**marginal 102.6 MiB**（= after − before；stages 臂 896.5 − 793.0 = **103.5**）、lag 0、identity match、path split。
- **`admitted / band_rows = 96.87%`**（MEASURED）。
- **结论**：C1 21,894 vs 1,000,000 **不满足（45.7×）**；C2 5.65 µs/row vs ≥1.0 **满足**；C3 123.71 ms vs ≥250 **不满足（2.02×）**；C4 0.887 GiB vs ≥3.0 **不满足** ⇒ **ANN 未触发**。

### 170k 合成（`shape-scope=synthetic-only`）

- **六条等价条件**：rows 170,000；静态准入 **96.87%**（**由构造施加**：685/21,894×170,000 = 5,318.81 → 5,319 ⇒ 96.8712%，与真实的 96.8713% 是同一比值，不是两次测量相符）（gate 78,833/164,681 = 47.87% vs 真实 49.31%）；**1 fragment / 0 tombstone**；score_rows 170,000 + `dataset_id 210d3d87…` 与 marker 一致；dim 1024 + `models/bge-m3`；探针与真实语料**不共享**。
- **成本**（MEASURED，5 进程 p50 / spread）：store p50 **897.94 ms / 161.05（18.0%）**、e2e **1109.94 ms**、`us_per_row_store_search` **5.282 / 0.947（17.9%）**、matmul 35.97 ms（7.8× 行数 → 6.9× 成本）、face build 3.851 s / 730.5 MiB。
- **逐段**（MEASURED，p50 / **spread**）：admit 52.97/**1.28** · face_rank 382.84/**8.92** · score_join 103.75/**4.31** · gate 201.51/**4.23** · hydrate 42.00/**0.34** · fuse 1.26/**0.04** · **total 848.91 / 12.03（1.4%）**；admitted 164,681、gated 78,833、hits 20。
- **band**（MEASURED）：`band_rows 170,000`、`band_bytes 733.5 MiB`（按分配律 `capacity=rows+int(rows×0.1)` 复算 = 187,000×4096 + 列数组 = 733.5 MiB；S5d 的 733.5 MiB 是**投影值**，本片复算的是同一条分配律，不是独立观测——S5d 该值仍标 `SUPERSEDED-BY-481-s5h:synth-170k`，但不得写成「独立复现」）、`band_build_us_per_row 22.239`、`band_commit_mib 2,904.9`、`commit_before_mib 2,114`、**marginal 790.9 MiB**（stages 臂 2891.0 − 2099 = **792.0**）、lag 0、identity match。
- **结论**：C1 170,000 **不满足**；C2 5.282 **满足**；C3 897.94 ms **满足（3.6×）**；C4 2.837 GiB vs 3.0 **差 5.4%** ⇒ **ANN 未触发**——**绑定条件是行数，不是 p50 门槛**。
- S5d 的 `select` 37.2 ms / `rank` 401 ms **不引用**（R28 禁止与 store p50 并排）。

### 1M 合成（`shape-scope=synthetic-only`）

- **`UNREACHABLE-DECLARED`**：构造前三次读数 free_physical **8.310 / 6.324 / 6.707 GiB**（门槛 12 GiB，记录自身下限 8.5–9 GiB），均不达标 ⇒ **未构造、未用 300k 顶替、未部分构造**。
- **唯一允许的 1M 侧数字**（输入表）：`PROJECTED-from-synth170k:row-linear-stages-only` = 常量段 244.77 ms（gate+hydrate+fuse）+ 3.1739 µs/row × 1e6 ⇒ **store p50 ≈ 3,418.7 ms**；若 gate 按可测的行线性处理则为 **4,402.5 ms**。**两个分档都必须给出**（见 R30 口径更正），且 250 ms 的穿线解在此二分下退化（1,648 行 / 47,426 行），不作为结论。


**边际提交的舍入口径（2026-12-12 QA 复核）**：`commit_before_mib` 来自驱动的 `%.0f` 日志行（**整数**），而 `band_commit_mib` 是 1 位小数，因此 `marginal = after − before` 必然带 **±0.5 MiB** 的舍入，且**每对必须用同一 arm 的两个数**（cost 对 cost、stages 对 stages）。先前记录把 stages 臂的 103.5 写进了 cost 行；170k 的 cost 行则带着一个**任何一对都推不出**的 792.2（在两臂上 `before ∈ ℤ` 时不可达）——两处均已按上式改为 102.6 / 103.5 与 790.9 / 792.0。
### 本片未覆盖（如实）

- **21,894 uncompacted —— 2026-12-15 已补测（#527），同一副本、同一会话的两臂**：未压缩 **535.83 ms** store p50 / 24.474 µs·row / e2e 1,437.69 ms（1,661 fragments、**76,119** tombstones、1,040.0 MiB live）；压缩后 **106.85 ms** / 4.880 µs·row / e2e 485.17 ms（1 fragment、0 tombstones、152.9 MiB）。**比值 5.01× store / 2.96× e2e / 9.33× hydrate**；`face_rank`/`score_join`/`gate`/`fuse` 两臂持平（1.00×/0.99×/1.00×/——），`band_bytes` 两臂**逐字节相同**（94.46 MiB）⇒ **compaction 只买回 fragment 绑定段，别的一概不受布局影响**。10 个独立进程/臂，`changed_during_run: []` 全程，`code_rev 22bffe2a3513`、`instrument_sha256 9ae378aca0c2524b`（这两项补上了本节 I-1 的空缺）。
  - **值不可逐字复现**：compacted 的 123.71 ms 在本次会话读到 **106.85 ms（−13.63%）**，七个段全部同向低 1.6–18.5%，且差距 16.9 ms 是本次自身 spread（4.66 ms）的 3.6×。**同形状、更低绝对值，成因未分离**——不得把两组数字并排当作同一读数。
  - **tombstone 计数口径更正**：记录里的 129,194 **不可复现**。今天的 baseline 自身（只读探测）读作 **76,119**，`_live_deleted_rows` 只数**被服务分片**的删除文件（914/4,248）；全部删除文件求和是 **445,008**。任何 tombstone 数字必须带这个口径，否则无法解释。
  - 未压缩臂与 S5p 的 948.5 ms **也不可比**（本次 535.83）：不同代码版本/机器状态，并排引用正是本节反复禁止的错误。

- **合成族规模律不可判**：本片只有一个合成点（170k），R32.2 要求「同一生成器合成族内逐段比较」无法成立；且合成每行成本约为真实的 **2.1×**（face_rank 2.32 vs 1.11 µs/admitted row），**不得**由此读出跨形状定律。
- **`read_path_stages` 的 `sum_check` 余量偏薄**：真实语料 2/5 进程、170k 1/5 进程落在 `max(1 ms, 5%)` 容差外（载荷本身完整且互洽）。不当作有效性闸。
  - **历史观察为诊断记录**，压缩后载荷残差约 **6 ms**，压缩后总量在 **110–123 ms** 之间，绑定容差的是 **5% 份额项（5.5–6.15 ms）**，**1 ms** 绝对下限固定不变，`sum_check` 仅发布该比较，不据此判失败。

### QA 复核后的标签更正（2026-12-12）


- `948.5 ms`（S5p，21,894 **uncompacted**）标 **`SUPERSEDED-BY-481-s5h:real-21994-uncompacted`**：#527 于同一副本同一会话实测 **535.83 ms**（1,661 fragments / 76,119 tombstones）；两者差 **1.77×**，来自不同代码版本与机器状态，**不得并排**。
- `255.5–278.4 ms`（r1，compacted 同形状）标 `SUPERSEDED-BY-481-s5h:real-21994-compacted`——本片同形状实测 **106.85 ms（2026-12-15）**，差 **2.39–2.61×**；记录里旧的 123.71 ms 亦按 −13.6% 标注。
- `NOT-RUN-IN-S5H` 已补进 R29 的五态表（第六态），不再是无出处的私设标签。

### 本片两臂缺哪几个溯源字段（QA I-1，如实交代）

两条成本臂的测量代码是 **`04f6e01`/`d7f97af`**，早于 `pre` / `changed_during_run` / `code_rev` / `instrument_sha256` 这四项加入（`a772d99`）。因此对这两条臂：这四项标 **`NOT-RUN-IN-S5H`**，**不得**读成缺省的 `None` 或空白。

但**构建窗口在结构上只有一个构建**：`select_recall_path` 之后只有 `self._face = self._rebuild_face("startup")` 一处建带，`face_build_commit` 的窗口内不会出现第二次；QA 已用两次构建的探针验证过新代码的配对逻辑。所以两臂发布的每一对**本来就是同一次构建**的前后值，缺的只是那四个**记载字段**，不是配对本身。

**下一次成本臂运行必须发布** `code_rev` + `instrument_sha256`，以及 `changed_during_run` 的空判（以证明形状在跑中没有变）。
