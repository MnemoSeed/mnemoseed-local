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
2. **准入占比 96.9%**（把真实 21,894 条的 `decay_weight` 有放回重采样到 1M）——准入率是 store p50 的近似线性因子；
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

**硬规则**：**凡本片能重测的具名形状，不得标 `INHERITED`**——只允许 `MEASURED` 或 `SUPERSEDED`。本片能重测的清单（逐项点名）：21,894 **compacted**、21,894 **uncompacted**、170k 合成、1M 合成。禁止把可重测项标成「形状不可复现」。

## R30 — 结论行与范围栅栏

结论行**必须带 `shape-scope`**：

- 真实语料（21,894）：条件 1 差 46×（算术，不受测量影响）；**条件 3 与条件 2 是跑前预测，实测后覆盖**（`5 µs/row` 出自 r3 的 108.82，属 R29 禁止混用的继承值；compacted 重测后条件 3 可能翻成满足——r1 的 255.5–278.4 就在 250 附近）⇒ 预期**不触发**，`shape-scope=product-shape`。
- 1M 合成：三条在**构造上**必真 ⇒ `shape-scope=synthetic-only`，**不是产品结论**。
- **`3.0 GiB` 支在 1M 由条件 1 蕴含**（1M×4.3 KiB/行 ≈ 4.3 GiB），零独立证据；有效区间只在 ~730k–1M。真正的绑定条件是 store p50。
- **`RECOMPUTED` 的穿线行数必须按段合成**：常量段（hydrate/gate/fuse，取本片实测值原样保留）+ 行线性段（`stages.admit` / `stages.score_join` / `stages.face_rank` 的 µs/row）解 `常量 + µs/row × N = 250 ms`；**禁止**用总 p50 / rows 直除（那会把常量摊掉，本机实测约 1.9× 偏小）。该数字标 `PROJECTED-from-<shape>:row-linear-stages-only`（形状附录用 R28 的六条等价条件），**只能出现在输入表、不得出现在结论行**；1M 判 `UNREACHABLE-DECLARED` 时这是唯一允许的 1M 侧数字，不得另有裸外推值。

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
