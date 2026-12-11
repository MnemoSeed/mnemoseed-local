# S5′ 设计 delta r5：S5f 的身份破平与 `index` 观测面

> 基线：`481-s5-prime-v1.md` §4.1/§4.2、delta r1–r4。v1 只给了两条结论（「用 `dataset_id` 破平、不用行数启发式」「`/healthz` 新增 `index` 块」）。初稿（本文 r5a）被独立设计 QA 判 **NOT CLOSABLE**；本版按它的每一条更正重写，并把对 §4.2 字段表的改动**明写为本行的改判**（需 owner 追认，见 R17）。

## 代码现实（逐条核实，不是转述）

- 向量侧身份存在：`dataset.storage.json` 的 `dataset_id`，由 `write_marker`（`version_gate.py:105-129`）写，创建时 `_reconcile_vector_schema` 调 `stamp_dataset`（`lancedb_embedded.py:358-360`），迁移时 `migrate.py:604` 再写一次。**无 marker 的 legacy 数据集 `read_marker` 返回 `None`**（`version_gate.py:77-86`）。
- 评分侧**无身份**：`score_meta` 持 `schema_version`、`change_seq` 与播种进度键（`score_store.py:728-745`），写入走既有 `_write_meta`（`:721-726`）。
- 现行替换信号是**计数**：`row_count()` vs `scores.count()`，缺失行 = ERROR + `/healthz score_coverage`，且**不拒绝服务**（R38 的显式改判）。它**单侧**：`missing = max(0, rows - score_rows)`，**孤儿评分行永远不报**。
- `_build_face` 的走查**没有任何 where 条件**，读整张表（`lancedb_embedded.py:1450-1509`）；准入发生在**读**时。故 `len(face)` 只随**行数**变化，不随配置变化。
- `[decay]` 只有 `enabled`/`sweep_interval_s`/`min_apply_delta`/`lambda_per_type`（`config.py:319-322`）——**没有 floor**。`min_decay` **不是配置键**，是代码常量（`retrieve/hybrid.py:100`）。真正移动准入集的是 `[recall] rescue_floor`/`rescue_cue_min`（只读、需改文件 + 重启）。
- 构建耗时只在 `_rebuild_face` 的日志行里（`lancedb_embedded.py:1294-1310`），**没有留存**给读取面。
- 全仓**无 RSS 读数**：只有 `private_commit_bytes()`（`util/process_memory.py:17-29`），非 win32/linux 平台返回 `None`；`/healthz` 顶层已有 `process_commit_mb`。
- `/healthz` 已有 `recall`（含 `path`/`face`）、`score_coverage`、`maintenance`（`daemon/app.py:1427-1431`），且**在免鉴权开放集**里（`daemon/auth.py:51,98`）。
- **迁移期句柄已关**：`scores.close()` 在 `migrate.py:595`，早于 `:604` 的 `stamp_dataset()`。

## R16 — 身份三态；缺失按**可测条件** adopt，mismatch **永不自愈**

新增 `score_meta.dataset_id` 与 `dataset_id_paired_at`。三态：

| 状态 | 判据 | 行为 |
|---|---|---|
| `match` | 两侧都存在且相等 | 正常 |
| `replaced` | 两侧都存在且**不等** | ERROR **每进程一次** + `/healthz index.identity="replaced"`；服务继续；**永不写**（见 I1） |
| `unknown` | 任一侧缺失 | `/healthz index.identity="unknown"`；不报 ERROR |

**adopt 规则**（这是初稿最错的地方：初稿「永不 adopt」把信号关在它唯一的服务对象之外——升级前已装的 home，连同创建/迁移两种必然分裂态）：

- **adopt 当且仅当**：`score_meta.dataset_id` 缺失、marker 存在、且 `score_coverage.missing == 0`。
- adopt 同时写 `dataset_id` 与 `dataset_id_paired_at`（一次 INFO，不报 ERROR）。
- 写入面因此有三处：**① 创建**（`attach_scores` 后首启补写）；**② 迁移的 `stamp` 阶段**——**本片包含一处顺序改动**：评分侧身份必须在 `scores.close()` 之前写，或 stamp 后重开一次 store；**③ 启动 adopt**。
- **不变量**：评分侧 id 只在这三处之一被写入；**mismatch 永不写入**；写入**不 bump `change_seq`**；**不得放进 `_ensure_schema`**（它在每次 `ScoreStore` 打开时都跑：eval、`doctor`、测试会变成无门槛 adopt）。
- **`match` 的断言边界**：`match` 说的是「自 `dataset_id_paired_at` 起两侧配对」，**不是**「更早的历史也是同一份数据」——升级前等规模的掉换本来就不可知（计数信号在 `missing == 0` 时恒哑），不 adopt 并不能让它可见，只会让此后**全部**不可见。
- **legacy（无 marker）**：`unknown`，不 adopt；迁移后由 ② 两侧同写，故收敛。

## R17 — `/healthz` 的 `index` 块（含对 v1 §4.2 的两处改判，**需 owner 追认**）

| 字段 | 来源 | 缺失时 |
|---|---|---|
| `path` | 与 `recall.path` **同一次计算**得到的同一个值（加测试断言同一 payload 内相等） | 不可能缺失 |
| `identity` | R16 三态 | 见 R16 |
| `band_rows` | `len(face)`（缓存访问器） | face 未建 → `null` |
| `band_bytes` | `face.band_bytes`——**容量口径**（含 matrix 预留），除以 `band_rows` 只是上界，不是每行稳态占用 | 同上 |
| `band_build_us_per_row` | **上一次全量构建**的一次性成本 + `band_built_at` | 从未构建 → `null` |
| `band_commit_mib` | 上一次构建完成后**立即**读的进程私有提交（`_rebuild_face` 的 `after_mb`） | 平台不支持 → `null` |
| `change_seq_lag` | 见 R18 | 副本不存在/读失败 → `null` |

**两处改判（对 v1 §4.2 冻结字段表）**：

1. `band_us_per_row` → **`band_build_us_per_row`**。v1 §2 的 `band_us_per_row` 定义是**读成本**（`store p50×1000 / band_rows`，38.738）与触发判据；初稿偷换成**构建耗时/行**并沿用同名，两者会落在同一量级（读成本 11.67–12.72 vs 构建 15–20），后来者会把 38.7 与 15 并排读成「store 快了 2.5×」。**改名**是唯一诚实做法；**读成本**仍属 S5h 工件，不进 payload。
2. `band_rss_mib` → **`band_commit_mib`**。全仓无 RSS 探针，而唯一的内存读数是**私有提交**；初稿「平台不提供就 `null`」等于让它**恒为 `null`**，而顶层 `process_commit_mb` 已经发布了同一个量。改名并写明「名字继承自 v1，读数是私有提交不是工作集；macOS 报 `null`」。

**判据（写成本文件规则）**：**常态为 `null` 的字段不进 `/healthz`**——`null` 只表示「这份 payload 此刻算不出来」，不表示「这个平台永远算不出来」；后者是文档事实。

**`/healthz` 不建任何东西**：`index` 只读 `driver.face` 这个**缓存访问器**，**绝不**读 `_current_face()`——后者在 `(version, count)` 不一致时会触发一次全量重建（29 ms–0.43 s + 全表走查）并在失败时抛错，恰好把观测面变成负载源、并让 `/healthz` 可能非 200。判据：连续 N 次 `/healthz` 后 `face_rebuilds` 不变。

**不发布身份值、不发布数据 URI**：`/healthz` 在免鉴权开放集里，只发布三态，不发布 `dataset_id` 本身，也不把 `path` 读成磁盘路径（文档明写「是读路径标识，恒为 `split`」）。

## R18 — `change_seq_lag` 的口径（可证伪）

- **计数器**：`ScoreStore.change_seq()`——「已使 `chunk_score` 变更的**事务数**」，无记录为 0。
- **副本**：`ScoreStore._snapshot.seq`，即**评分权重副本**的序号。**不是** band 的陈旧度（band 用 `(version, count)` 绊线）。
- **取值**：`change_seq() - snapshot.seq`，**带符号、不 clamp**。`>0` 副本落后；`0` 当前；`<0` 计数器落后于副本——这是「`scores.db` 被换成同一 home 的旧副本」（身份仍是 `match`）的**唯一**信号。
- **无副本**：`null`。
- **不是 SLO**：副本在**读**推进，**同时**折入本进程自己的写（`_absorb`），所以进程内一次 `apply` 之后 lag 就是 0；非零 lag 指的是**另一个进程**的事务。空闲守护进程上残留的非零 lag 是预期状态，本字段是「下一次 join 要追多少事务」的快照，**不得据此生成 ERROR 或非 200**。
- **实现缝**：新增 `ScoreStore.snapshot_seq() -> int | None`；**不改 `ChunkScores` 协议**（驱动不需要知道滞后）。

## R19 — 失效口径（初稿前提是错的，按实测重写）

1. **`band_rows` 不随配置失效**：构建走查无 where、准入在读时发生，故它只随**行数**变化。初稿「配置变更使 `band_rows` 失效」是假的。
2. **失效的是成本类数字**，且指纹的真实来源是：`[recall] rescue_floor`、`[recall] rescue_cue_min`、**代码常量** `retrieval.min_decay`、profile 集合。`[decay] floor`/`min_decay` 不是配置键，**不得**作为指纹项。
3. **载体**：成本数字（含 v1 的读成本与 `band_build_us_per_row`）按「形状 + 指纹 + 构建时间点」三件套发布，只出现在 **S5h 工件**，不进 `/healthz`。跨指纹的数字**不得并排**。
4. **「3 样本」必须可判红**：S5h 定义统计量、容差与形状；本文件只声明它是**测量纪律**，不是产品行为。唯一属于产品行为的是 `index` 块多不多一个指纹字段——裁定：**不加**。

## R20 — 范围（初稿漏报，补齐）

读路径（`select`/`rank`/`_admit_ids`/`band_covers`/覆盖率判定）**一行不动**。本片**必须**触碰的非读路径面：

| 改动 | 原因 |
|---|---|
| `storage/migrate.py` 阶段顺序 | `scores.close()` 早于 `stamp_dataset()`（`:595` vs `:604`），否则迁移过的 home 永久 `unknown` |
| `ScoreStore.snapshot_seq()` + `Stores.index_state` | `_snapshot` 私有，`ChunkScores` 无此成员 |
| `status` / `doctor` 一行 | R38 的补偿控制是三面可达；`replaced` 只到 `/healthz` 等于半个信号 |
| `docs/guide.md` 小节 | ERROR 句子的末尾必须指向存在的恢复面 |

## R21 — oracle 与变异（本片必须自带，否则不算设计）

1. 同一 home 两次启动，把 `score_meta.dataset_id` 改成异值 → `identity=replaced`、ERROR **恰好一次**、`/healthz` 仍 200。**变异**：在 mismatch 分支写入 marker id → 第二次启动变 `match`，oracle 必须变红。
2. 缺 id + `missing==0` → adopt（`unknown`→`match`，`dataset_id_paired_at` 落库）；缺 id + `missing>0` → 保持 `unknown` 且不写。
3. 连续 N 次 `/healthz` 后 `face_rebuilds` **不变**；**变异**：把 `face` 换成 `_current_face()` → 变红。另造一个 face 建不起来的状态，断言 `/healthz` 仍 200 且 `band_rows: null`。
4. `change_seq_lag` 三态：外部写一事务 → `≥1`（过 `REBUILD_INTERVAL_S`）；一次 join 重建 → `0`；换更旧的 `scores.db` → `<0`。
5. **不变量反证**：身份写入后 `change_seq` 不变；`_ensure_schema` 不写身份（每次打开都跑）。

## owner 追认（2026-12-11）

1. `band_us_per_row`（读成本口径）**改名** `band_build_us_per_row`（构建成本口径），读成本移出 payload 归 S5h —— **已追认**。
2. `band_rss_mib`（无 RSS 源，恒 `null`）**改名** `band_commit_mib`（私有提交，macOS 为 `null`）—— **已追认**。
3. 身份 adopt：缺失且 `score_coverage.missing == 0` 时 adopt，mismatch 永不自动修复 —— **已追认**。

**本版即冻结版**：R16–R21 与此处三行裁定共同构成 S5f 的契约；实现与 oracle 必须逐条对应，任何偏离先回到设计。
