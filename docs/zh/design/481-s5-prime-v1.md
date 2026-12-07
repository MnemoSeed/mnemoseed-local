# 存储内核 S5′：物化排序带（ANN 延后）— 设计 v1

> 状态：设计门 **REDESIGN**（2026-12-07，solution-architect 席，基线 `e709e5e`）。owner 同日裁定：**接受 REDESIGN、先做 S5b、追认 R39 例外与触发/AC/`[recall] path` 方向**。
> 理论锚：**不借用（工程控制面 / 实测性能）**。本设计不改变任何行为语义，只改变同一条精确排序的成本结构；不引任何神经科学/心理学规律。

## 1. 为什么原 S5 不是下一步

- **B1 交叉点数字不描述已发货路径。** #477 的纯 numpy 精确扫描是 0.26–0.31 µs/行（50/100 ms 对应 170k/356k 行）；而当前 store seam 是 **848.1 ms / 21,894 = 38.738 µs/行**，其中 matmul 仅 4.56 ms（0.21 µs/行）——约 180× 是装配而非扫描。按实测 µs/行，100 ms 预算在 **≈2,581 行**就穿线，今天已超 8.5×。ANN 要赢必须消掉同样的装配步骤，而 #477 的过滤 ANN 在 1M 是 95.1–141.7 ms，在完整带宽下仍不达 100 ms。
- **B2 ANN 无法保留 §3.3 第 4 步。** 冻结 v2 §3.3 要求在**截断前**对完整准入集判 floor；有限 `nprobes` 门控的是被截断的集合（即 #477 的「post-filter 静默截断 5/20」），#477 的 recall 0.97–0.98 **只在 nprobes=all** 成立。ANN 要么退化为等价的精确扫描，要么降低召回保证——这是产品决定，不是存储层的。
- **B3 没有可预过滤的东西。** 召回过滤是 `profile_id + min_decay + pin_min_decay + consolidated=False`（`retrieve/hybrid.py:282-295`）；静态半只有 `profile_id`/`consolidated`，`_admitted_ids` 近似返回整表。#477 实测：物化精确带在 8/24/48% 带宽都赢过滤 ANN（23.4/62.4/124.2 vs 69.5/98.8/143.3 ms）。

## 2. 触发规则（产品实际比较的数字）

启动时测量、每日一次重采样（绝不每召回）：`band_rows`、`band_us_per_row`（store p50×1000/band_rows，今天 38.738）、`band_rss`（face 构建后进程 commit，今天 94.1 MiB ≈ 4.3 KiB/行）、`table_rows`、`band/table`。

**ANN 评估只在三条件同时成立时打开**：
1. `band_rows ≥ 1,000,000`（ANN 唯一实测胜点；低于它没有实测能赢精确）；
2. `band_us_per_row ≥ 1.0`（**成本在别处的守卫**：若每行成本仍是 ≤0.31，索引帮不上，应先修 seam）；
3. store p50 **≥ 250 ms**（对 1M 全带 306 ms 的 ≥2× 胜幅，留 join 余量）**或** `band_rss ≥ 3.0 GiB`（≈8 GB 安装的 0.4；按今天 4.3 KiB/行 ≈730k 行）。

**RSS 单独越线不切 ANN**，只打开「收窄准入带」（按时间窗）的工作；ANN 自己也要常驻向量+图（#477 建 IVF_SQ 峰值 5,754 MiB）。**滞回**：连续 3 个日样本 ≥1.25× 门槛才进入，驻留 ≥7 天，≤0.8× 才退出；**只在启动时决定**，INFO 一次并上 `/healthz`。**配置变更**：profile 集合、`[decay]` floor、`min_decay` 任一变化都使 `band_rows` 失效并**重启 3 样本计数**；不新增配置键。`[recall] path` **永不**获得 `"ann"` 值，ANN 由测量推导并上报，不可配置、无 bench env 覆盖。

## 3. S5′ 契约（物化排序带）

- **物化列**（声明式常量 `BAND_COLUMNS`，带版本）：`chunk_id, vector, explicit_pin, source, confidence, ingested_at, consolidated, profile_id（interned）, decay_weight, last_reinforced`。不物化完整静态面（session/turn/entities/rules_json）——召回形状不用（KISS）。
- **构建/刷新**：启动全量构建 + `(version, count)` 绊线（`lancedb_embedded.py:1086-1136`）；本进程自己的写增量维护；权重每 `rebuild_interval_s()`（1.0 s）在 `score_meta.change_seq` 变动时**整表一条语句**重读（不用 21,894 个绑定参数的 `IN` 列表）。
- **准入/排序共享**：§3.3 六步不变。第 1 步在 `BAND_COLUMNS` 覆盖准入时用 `band.filter(admission)`，否则回退投影扫描——**同算法、更慢、绝不同答案**。第 3 步从权重数组解析（缺失走 `default_score`，规则与 `score_store.py:254-341` 一致）。第 4 步仍在**完整带**上判。两条分支 top-20 必须逐字节一致。
- **质量 bar**：golden set 用 `eval/read_path_parity` 现有的 **120 条真实语料查询**；bar = 带分支与强制扫描分支的 top-20 **集合与顺序逐字节一致**（120/120）＋ store 级 24/24。必须变红的变异：跳过 `change_seq` 检查（陈旧权重）→ 贴 floor 的行翻转准入。
- **降级/拒绝**：band 构建失败 → **回退投影扫描**（同一排序的慢路径）。这是对 R39「启动即终止拒绝」的**一处例外，owner 已追认**；理由：不是第二套排序实现，不会静默换语义，fail-open 是本仓不变量。ANN 索引若将来启用，其构建**继承 R39 原判**（启动终端拒绝 + 读路径退避重试），不得在读路径懒建。

## 4. S4 交接裁定

1. **身份**：比对 `dataset.storage.json.dataset_id` 与新写的 `score_meta.dataset_id`；不一致 = 被替换（ERROR + `/healthz`），**不再用行数启发式**（R38），也不拒绝服务。
2. **覆盖率观测面**：保留 `/healthz` 的 `score_coverage`，新增 `index` 块 `{path, band_rows, band_bytes, band_us_per_row, band_rss_mib, change_seq_lag}`；只报告，不拒绝。
3. **AC-5b**：退役比值（legacy 已删除，1,693.55 是 INHERITED 且不可重跑）；改用**绝对锚**：21,894 行时 e2e p50 ≤1,850 ms、store p50 ≤850 ms；S5′ 落地后 ≤10 ms；禁止对已删除路径的比值。
4. **启动 fail-closed**：R39 已答——band 构建终端拒绝 + 读退避重试；ANN 索引继承（见 §3）。
5. **`[recall] path`**：保留键与唯一取值（R40），**永不** `"ann"`。
6. **`mnemoseed-track-*`**：设计前提**被证伪**——它是 `HybridRetriever` 的产品执行器（`retrieve/hybrid.py:177`，`scope=stores.claim_private`），不是测试专用；#495 已关闭（`87b61ab`）。**不要删**，只剩 fixture 顺序。

## 5. 切片

- **S5a（设计，本文件）**：冻结触发、带契约、falsifier。
- **S5b（工程，本批）**：`eval/read_path_parity` 的五段成本分解（准入扫描 / face 取向量 / `get_many` 取权重 / `_rows_by_ids` 水合 / 融合截断）＋ `_admitted_ids` 在 170k+ 的 OFFSET 分页行为（U4）。
- **S5c（工程）**：`score_meta.change_seq` 在每个写事务内自增 + 读取口；纯增量 KV，无迁移。
- **S5d（工程）**：band 缓存（`profile_id` + 声明列）与 `_split_search` 的回退分支。
- **S5e（工程）**：权重数组 + `change_seq` 刷新（≤1 s 陈旧，写明）。
- **S5f（工程）**：`dataset_id` 破平 + `/healthz` `index` 块。
- **S5g（工程）**：parity + 陈旧权重变异 oracle。
- **S5h（工程）**：重测并发布触发输入。
- **另立 issue**：ANN（nprobes/recall 契约、量化、后端）——只在触发证据成立后开。

## 6. 被否方案

LanceDB IVF_SQ 现在（95.1–141.7 ms@1M、静默截断、recall 只在 nprobes=all）；Qdrant/pgvector 现在（59-backend-selection 保留 server 且 #477 证明过滤顺序先于索引选择）；int8 现在（ANN 仅在满带赢，2.2% 触发语料，换召回）；完整静态带物化（1M 约 770 MB，召回形状不用）；删除 `[recall] path`（违反 R40）。

## 7. UNKNOWN 与最小证据

- **U1（决定 S5b）**：848 ms 的五段分解。若 `get_many` 主导，单 S5e 就回收大部分，S5d 变小；若 face 装配主导，S5d 是主菜。**S5b 必须先测。**
- **U2**：300k 行时 band 构建成本/RSS（按 4.3 KiB/行外推）。
- **U3**：1M 以下 ANN 成本——触发断言不覆盖。
- **U4**：`_admitted_ids` 用 `ORDER BY chunk_id LIMIT 50,000 OFFSET n`（`lancedb_embedded.py:117,989-1011`），170k+ 可能 O(n²)——**任何 ≥170k 主张前必须测**。
