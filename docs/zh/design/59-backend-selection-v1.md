# 设计 59-backend-selection v2 — 安装期存储后端选择（一个安装一个后端）

> 版本：**v3（2026-12-02，第二轮 QA 折叠轮；v2 = 同日修复轮 + OD-7 裁决）**。v1/v2 为同目录同名文件的旧内容，已被本轮字节覆盖；文件名保持 `-v1`（不新建文件），**正文版本号以本行为准**。本轮**只折 QA 第二轮的 blocker/important（B-1 与 I-1..I-6，共 7 条）+ 7 条 NIT**：不重开方向、不新增机制、不改 OD-2/OD-7/OD-7a 的裁决（逐条见 §0.5）。**v4（同日第三轮折叠）**：只折 1 条 BLOCKER（storage 动词的位置判定只认 `path`，而向量层的位置键是 `uri`）+ 2 条 NIT，逐条见 §0.6；同样不重开方向、不动片边界、不改 OD-2/OD-7/OD-7a。
> 状态：**PROPOSAL / DESIGN ONLY / 无门权**。本文件是设计门的输入，**不授权工程**；工程由 owner 另行 start 授权。本轮只写本文与配套 slices 文档（两文件、原地）：不改产品源码/测试/配置、不改既有与冻结的 450/451/452/460/470/471/472、不写 `~/.mnemoseed-local`、不绑 7788/4096、不起 daemon、不建临时库、不写 `eval/corpus-baseline-home`、不 commit/push。
> 声明：本席 solution-architect（只读席位）；源码、既有设计、`pgvector` 官方 README（**访问日期 2026-12-02**）均于本轮逐点重读。
> 标记纪律：**MEASURED** = 本机当日只读实测或源码逐行可复核的事实（一律给 `file:line`）；**INFERRED** = 由文档配方/上界算术推断，不当实测；其余一律 `[未验证]` 并写明**修复它的那一次测量**（§13）。
> 不做的事（重要）：**本稿不选默认后端**（§12 OD-1）。

## 0. 本轮（v2）做了什么

v1 被独立 QA 判 **5 BLOCKER / 10 IMPORTANT / 7 NIT**。本轮不是叠加补丁，而是把 v1 中**三处结构性错误**改正：

| QA | v1 的错误（一句话） | v2 的更正 |
|---|---|---|
| **B-1** | 纯度谓词写成「任何显式 `driver`/`instances` 覆盖即非法」，于是**出厂模板自己非法**，且约 78 个测试文件（MEASURED，§4.1.3）在默认 preset 下带显式 driver | 谓词改成**按后端族的归属判定**（§4.1）：只有当某层解析出的 driver **族**与 preset 为该层规定的族**不同**时才非法；`embed` 层不参与（它不是后端）；并给出**正向规则**（isolated 实例必须与其层的解析 driver 同族） |
| **B-2** | `storage export|import|digest --home <other>` 会**静默作用于 live home**（写错库 = 数据落地到用户没指定的地方） | 每个 storage 动词在**子进程里以 `MNEMOSEED_LOCAL_HOME=<--home>` 运行**，并在进程内断言 `CONFIG_DIR == --home`，不等即硬失败（§8.2） |
| **B-3** | P2 可被三种方式**空转满足**（向量族 join 不完整、只追加族不可扰动、排除集混口径） | 新增**每族 join 完整性**独立 bar（含「`get_dense` 返回 `{}` 必须 RED」的变异）、拆分 `EXCLUDED_FIELDS[family]` 与 `EXCLUDED_FAMILIES`、把 D-2 的追加半边换成**一条黄金行逐字节相等** bar（§6.7） |
| **B-4** | 导出族集**不完整且部分不可实现**（`tokens` 无枚举读者、`config` 无键枚举、`reconciliation_receipts`/`ingest_applied` 缺席、一个 pool 族盖两张表） | 族表**由 `_migrations.py` 反推**并逐表给出「表 × 读者 × 模型 × 排除字段 × 状态」；无枚举读者者**显式排除**并写理由；新增**覆盖率 vs schema** bar（§6.4、§6.4.1）；OD-7 已裁：`config` 由**一次具名**端口扩张转正（§0.4），`tokens` 仍排除 |
| **B-5** | 比较器契约自相矛盾，混合栈能被报成「可比」 | 头部新增强制字段 `comparability: pure|mixed`，规则**只写一次**（§6.5） |

> v1 的骨架（一个后端 = `preset` 的一个取值；pin 从字节改成逻辑流；服务端是同一产品的另一块底盘）**保留**——QA 否掉的是它们的**机械执行**，不是方向。

### 0.1 本轮折入的 owner 决定：OD-2 = 契约预留（不发布 pg 驱动）

**owner 2026-12-02 裁决 OD-2 = 选项③**：服务器后端在**首发中以「契约预留」形态交付**。逐条落地为：

| 交付物 | 首发是否交付 | 判据 |
|---|---|---|
| `preset` 的 `server` 取值与三层 `pg_*` 驱动**名** | **交付**（配置面与名字是契约，不是实现） | `VALID_PRESETS` 含 `server`（§4.1） |
| 可用性探针（`dsn_env` → 值 → 有界连通/扩展/版本探测）的**接口与类型**，以及 `BackendUnavailable` 的 typed 失败路径 | **交付并测试**（用替身模块驱动，不需要真 Postgres） | §4.6、§7.2 |
| `render_postgres` 的**方言规格**（7 项差异逐条写死）与 `pg_action` 拼接规则 | **交付为规格文本**（不是可执行渲染器） | §7.4 |
| 导出/导入契约中的 `backend="server"`、`corpus_identity.kind="database"`、`engine_versions` 的 server 形态 | **交付并测试**（纯字符串/结构，不连库） | §6.5 |
| **`pg_*` 驱动实现（`pg_pgvector`/`pg_graph`/`pg_meta`）、`render_postgres` 函数体、`[server]` extra 的实际可用性** | **不发布**。规格+测试就位，实现等「在真 Postgres 上被测过」 | §7.1、§7.8 |
| 因此：**server 后端不满足 M1..M10**，`init --backend server` 在首发中**不可用**（明确报「reserved, not published」），它**不关闭本批** | — | §7.8 |

**这一条必须写进三处文档**（用户文档、`doctor` 输出、as-is 边界）：**「首发里 `server` 是预留契约，不是可用后端」**。任何把 §7 读成「首发即可用 Postgres」的解读都是错的。

### 0.2 本设计必须闭合的现状缺陷（每条 file:line 逐点复核）

| # | 严重度 | 现状缺陷 | 证据（file:line，2026-12-02 复核） | 闭合点 |
|---|---|---|---|---|
| **F-1** | BLOCKER | 回归 pin 是**后端文件布局**：`corpus_digest` 对 home 内**每一个文件**按「相对路径 + 大小 + 逐文件 sha256」串联。同一份逻辑数据在 lancedb 与 postgres 上没有可比性；server 后端的 home 只剩 `config.toml`/`models/`/`daemon.log`，pin 退化为**记账哈希**（vacuous） | `eval/realcorpus_recall/manifest.py:51-63`；`:121-123`（`verify_manifest`）；`eval/realcorpus_recall/cli.py:92`（`_verify_home`） | §6 的 **P2 `logical_export_digest_v1`** |
| **F-2** | BLOCKER | 470 的 `semantic_digest_v1` 把**后端文件名写成语义面**：它要求「对 `meta.db`、`chunks.lance/data/*.lance` 写入一次 ⇒ digest 必变」。这不是后端无关定义，只是把排除集调窄 | `.mnemoseeding/works/design-addenda-20261202/470-golden-corpus-oracle-addendum-v1.md:432`；同文件 `:530` | §6.3 语义面从「文件」改为「端口记录」 |
| **F-3** | IMPORTANT | `STORAGE_MODE` 环境变量**静默覆盖** `config.toml` 的 `preset`，与本模块自己的「config.toml 是唯一真相」声明直接矛盾。一个遗留 env 会让用户以为装在 server 后端、实际跑 embedded——**这就是静默回退** | `config.py:1`（模块 docstring）vs `config.py:604-608`（`env_preset` 优先） | §4.4 |
| **F-4** | IMPORTANT | `default_config_toml()` 把 isolated graph 实例的 driver/path **写死**为 `sqlite_graph` / `isolated.db`；而 named-instance 覆盖的优先级**高于** preset（`config.py:526-527`）。于是任何非 embedded 后端的新安装都会**静默带一个本地 sqlite 的 `graph.isolated`** | `config.py:1009-1011`（模板）、`:526-527`、`:735-748`（floor>0 时强制 isolated 存在） | §4.1 正向规则 + §4.3 模板按后端生成 |
| **F-5** | IMPORTANT | CLI 与安装脚本**没有后端概念**：`init` 只有 `--mode`/`--force`，安装器调 `init --mode <mode>` | `cli.py:135-158`（`cmd_init`）、`:2551-2559`（parser）、`install.ps1:75,392,541-543` | §4.2 `init --backend`（含 I-1 守卫） |
| **F-6** | IMPORTANT | 契约套件名义上 driver-agnostic，实际有 4 处后端私有接缝 | `tests/contract/_support.py:166-207`（`:168-171` 自述）、`:19-23`（直接 import 三个具体 driver 类） | §5.6 + §10 B-7 |
| **F-7** | IMPORTANT | `hit_count` / `last_hit_at` **没有绝对写入接缝**：`update_chunk_state` 只能 `+=`；`_to_row` 把两列写死 `0`/`None`。⇒ 通过端口的导出/导入**不可能复原这两列** | `ports.py:1193-1214`、`drivers/lancedb_embedded.py:685-688` | §5.2「不可迁移字段」 |
| **F-8** | IMPORTANT | `invalidate()` 把 `updated_at` 写成**「现在」**而非历史时刻 ⇒ 重放式导入无法复现源库的 `updated_at` | `drivers/sqlite_graph.py:1198-1201` | §6.6 排除 `updated_at` 并声明它是「触碰时刻」 |
| **F-9** | IMPORTANT | **没有 typed「后端不可用」**：驱动构造期任何异常都被压成 `StorageError("<layer> driver '<name>' failed to construct: {exc}")` | `ports.py:930-940,1090-1098,1101-1110`；`storage/registry.py:55-58` | §4.6 `BackendUnavailable` |
| **F-10** | IMPORTANT | 迁移机制**已为第二方言预留** `AddTrigger.pg_action`，但渲染器只有 `render_sqlite`；全仓无 `render_postgres`、无 `psycopg` | `drivers/_migrations.py:1-10`、`:74-84`（`pg_action`）、`:126`（唯一渲染器） | §7.4（规格） |
| **F-11** | BLOCKER（v2 更正） | v1 把 pgvector 的稀疏上限**说错了两处**：`sparsevec` 的上限是 **16,000 个非零元**（不是 16,000 维），HNSW 对 `sparsevec` 只支持 **1,000 个非零元**；本仓稀疏向量是 ~250k **维**、非零元数量未知。⇒ 「稀疏腿无法落地」是**未经测量**的断言，正确说法是「**可以存，可能建不了 HNSW 索引**」 | `README.md`「Sparsevec Type」：*"Sparse vectors can have up to 16,000 non-zero elements"*；「HNSW / supported types」：`sparsevec` — up to 1,000 non-zero elements；`ports.py:66-71`（~250k 维） | §7.5 更正措辞 + §13 U-3b 的**那一次测量** |
| **F-12** | IMPORTANT | 本仓**每次**向量检索都带 `profile_id` 过滤（`ChunkFilter.profile_id` 必填），而 pgvector 的近似索引**在扫描之后**才应用过滤，默认 `hnsw.ef_search = 40` | `ports.py:110-140`；README「Filtering」「Multitenancy」 | §7.6 |
| **F-13** | NIT | schema-freeze 只钉了 lance 的 23 列形态，且**只跑 lance** | `tests/contract/test_schema_freeze.py:33-57,60` | §10 B-8（已废止，见 N-7） |
| **F-14** | IMPORTANT（v2 新增） | **`config.py:747` 的修复提示把 `sqlite_graph` 写死**：任何后端的新安装若被这条校验拦下，提示会让用户把它写成 sqlite（与 F-4 同源）。`cli.py:702` 的 doctor 提示同样写死 | `config.py:743-748`、`cli.py:698-703` | §4.1.4（提示由该层的解析族生成，不写字面量） |
| **F-15** | BLOCKER（v2 新增） | `get_dense` **静默丢弃缺失 id**（端口文档明写），因此「用 `list_chunks` 的 id 去 join 向量」得到的族可以**空着过所有 bar** | `ports.py:1219-1226`（*"missing ids are omitted silently"*） | §6.7 D-9 |
| **F-16** | IMPORTANT（v2 新增） | `embedder_model_version` 的唯一来源是 `manifest.py` 里**按 preset 键的映射表**，且该文件在本批 denylist 里；`server` preset 下它返回 `unknown` | `eval/realcorpus_recall/manifest.py:66-82` | §6.5.1 |
| **F-17** | BLOCKER（v2 新增） | **`CONFIG_DIR` 是 import 期常量，而 `live_home_dir()` 是调用期函数**：同一进程里两者可以指向不同 home。任何「用 `--home` 参数去打开另一个 home」的实现都会把相对 `path` 重绑到 live home（`config.py:615`），而 `CONFIG_DIR` 派生的产物仍落 live home | `config.py:26-35`（import 期）、`:615`（调用期）、`cli.py:30`（模块 import 期取 `CONFIG_DIR`）、`credential.py:106-109`（仓内已为此写成调用期 import 的既有先例） | §8.2 |
| **F-18** | IMPORTANT（v2 新增） | `doctor` 在 storage 失败时**提前 return**，其余检查不会「照跑」 | `cli.py:716-722`（`except StorageError: …; return _doctor_report(checks)`）、`:686-688` | §4.6 收集后统一报告 |
| **F-19** | IMPORTANT（v2 新增） | 冬天遗留：`score_pool` 单例表自 v3 起被 `profile_score_pool` 取代，**端口没有任何读写它**，但表仍在 schema 里 | `_migrations.py:313-324`、`:396-399`（注释：「superseded rather than dropped … untouched」）、全仓 grep 仅迁移与注释命中 | §6.4 排除表 |
| **F-20** | BLOCKER（v4 新增） | **位置键的判定对象写错**：向量驱动的位置参数是 `uri`（不是 `path`），而加载期重绑只认 `path`。于是「副本 home + 相对 `uri`」的 `storage digest/export` 按**进程 CWD** 解析——在仓库根跑就打开**仓库自己的** store 并写 `_versions/latest_version_hint.json`，在别处跑就静默建空 store；两种情况下 B-6 都绿，因为 `corpus_identity.path` 仍是副本路径 | `drivers/lancedb_embedded.py:122`（`uri`）、`:67`（默认 `CONFIG_DIR/chunks.lance`）、`config.py:589-594`（只重绑 `path`）、`eval/corpus-baseline-home/config.toml:3-4`；MEASURED：该 home 的 `chunks.lance/chunks.lance/_versions/latest_version_hint.json` = `{"version":16754}`（store 真被打开过），而 `eval/corpus-baseline-home/eval/corpus-baseline-home/` 下只有三张**空**的 `*.db` | §8.2.1 规则 2b（v4）+ 规则 2d |
| **F-21** | IMPORTANT（v4 新增） | 同一机制的第二、第三个面：① 给向量层写 `path` 会被 `**kwargs` **吞掉并忽略**（sqlite 驱动会读 `kwargs["path"]`，lance 不读）⇒ 位置模型**另一个方向**也错；② `embed` 层的 `model_dir` 既不重绑也不在任何断言里，且构造期就 `mkdir` ⇒ 副本 home 会在 home 之外造目录 | `lancedb_embedded.py:125,129`（`**kwargs` → `self.params`，只用 `uri`）vs `sqlite_meta.py:106-108`、`sqlite_graph.py:294-297`（读 `kwargs["path"]`）；`bge_m3_onnx.py:114,128-130`；`eval/corpus-baseline-home/config.toml:15` | §8.2.1 规则 2b（声明键 + 别名拒绝） |

> 说明：F-1/F-2 是本稿的全部动因；F-11/F-15/F-17 是 v2 的更正与新发现（v1 说错了或没看见）；**F-20 是 v4 的 BLOCKER（v3 的规则 2b 只认 `path`）**。其余每条都在本稿有落点，不许留成「实现时再说」。

### 0.3 与既有设计的关系（边界声明）

- **不改** 470/471/472 的任何字节；本稿的 P2 若被接受，470 的 identity 制品（`digests_algorithm`）与 S1a 的 oracle 需要**另行 re-freeze**（§6.8）。
- **不接管** 472 的维护面：472 已裁定 `fragments()`/`maintain()` **不进 `VectorStore` Protocol**（`472-fragment-compaction-v1.md:627,841`）。本稿沿用，只把维护面**提升为「每个后端都要能诚实回答的一个能力」**（§5.4）。
- **不接管** #476 的下沉决定：若 #476 判定「可变评分态下沉 SQLite」，本稿 §5.2 的「不可迁移字段」正好是它的出口，不冲突。

### 0.4 本轮折入的 owner 决定：OD-7 = 只加一个读方法，`config` 转正、`tokens` 仍不导出

**owner 2026-12-02 裁决 OD-7 = 选项③**（v2 只摊开过 ①/②；owner 补了第三条并裁决。本节按裁决改，**不再重开**）。

| 裁决项 | 落地形态（可机械核对） |
|---|---|
| 端口只加**一个**读方法：`MetaStore.list_config_keys() -> tuple[str, ...]`（**去重**的键集合，**顺序不承诺**；今天的 `get_config(key)` 只接受一个 key，`ports.py:1544`） | `EXPECTED_METHOD_COUNTS["MetaStore"]` **51 → 52**（`method_mapping.py:171-176`）。一条新契约测试住在 `tests/contract/test_contract_meta.py` 并在 `COVERAGE["MetaStore"]` 登记（`method_mapping.py:74-147`）；`tests/contract/test_contract_coverage.py:62-71` 同时钉「协议方法数 == 映射条目数 == 52」 |
| `config` 从 `EXCLUDED_TABLES` **转正为第 15 个族**（§6.4） | 读者 = `list_config_keys()` + `get_config(key)`（取最新版本号 N）+ `get_config(key, version)` 逐版本；模型 `ConfigEntry`（`ports.py:733-740`）；排序键 `(key, version)`；排除字段 `updated_at`、`scope`。`configwrite/service.py:101-107` 的窄 Protocol `ConfigWriteMeta` **不受影响**（结构子类型只增不减，实现方不要顺手改它） |
| `tokens` **仍不导出**（§6.4 X-1） | 三条理由：① 模型 `Token` **没有** `token_hash`（`ports.py:313-327`）；② 导出**凭据**与「secret 不出 home」矛盾——`config` 能导出恰恰因为它只存**引用/名字**（`configwrite/service.py:28`、`secrets/refs.py:3-10`）；③ 诚实的迁移是**重新签发**，不是搬半张凭据表 |
| **没有任何 bar 断言凭据往返** | D-7（无损往返）只对**15 个导出族**成立；唯一涉及 `tokens` 的机械断言是 B-9b 要求那一行含 `re-issue`（§8.5、§10.1） |

**用户看到什么**（`storage import` 收尾，§8.5 逐字）：先 `import complete: 15 families, … records`，再 6 行 `not carried`——`tokens`（**重新签发**）、`dream_token_ledger`（月度计数从 0 起）、ingest 三项（搬家前队列已空）、`reconciliation_receipts`（只剩计数）、`reconciliation_audit_outbox`（待投递尾部已空）、`score_pool`（v3 起的遗留单例）。**「设置」不再出现在这张清单上**：它是导出族了。

### 0.5 本轮（v3）折叠的 QA 第二轮条目（B-1 + I-1..I-6，共 7 条）

> 纪律：本轮**只改这 7 条的机械错误 + 7 条 NIT**；方向、OD 裁决、片的边界一字不动。每行给「QA 的判决 → 锚点 → 折叠后的形态 → 证据」。简报写「六条」，逐条列出为 **B-1 与 I-1..I-6 共 7 条**——本文按列出的 7 条全部折叠。

| QA | 判决（一句话） | 锚点 | 折叠后的形态 | 证据（2026-12-02 对 HEAD `2758e41` 复核） |
|---|---|---|---|---|
| **B-1** | 纯度谓词写在 `factory.build_stores` 会把 `tests/test_registry.py` 判红，且 `reference_*` 驱动在具名 preset 下也非法 | §4.1.2、§4.1.5、§10.1 B-1b | **谓词只做安装期判定**：只在 `load_config`（抛）与 `doctor`（显示，不抛）调用，**`factory.build_stores` 里没有这个调用**；进程内测试栈一律 `preset="custom"`。`tests/test_registry.py` **不进 allowlist、不改一行** | `tests/test_registry.py:98-107`（`_full_config()` = `preset="embedded"` + `fake_vector/fake_graph/fake_meta`）与 `:151,168,187,203,228`（五次直调建栈）⇒ 3 条违规；`src/` 里唯一构造 `Config(...)` 的地方是 `load_config`（`config.py:927`）⇒ 安装期是**完整**的判定点 |
| **I-1** | `CONFIG_DIR == home` 不是绑定的证明：绝对路径与 `~` 原样返回 | §8.2.1 规则 2/2b/2c | 加**逐实例逐位置键**断言：每个解析出的 `path`（**v4 更正**：每个解析出的**声明位置键** `uri`/`path`/`model_dir`）必须 `resolve()` 到 `home` 之下，否则 `StorageHomeMismatch`；`server` preset 的绑定对象是 **DSN 值**，不是 home。**该断言只住 storage 子进程入口，绝不搬进 `load_config`** | `config.py:582-594`（判定在 `:592-593`）、`:615`；反例：`tests/test_daemon_reinforce_async.py:88-95`（tmp_path 绝对路径 + `load_config`）——搬进 load 会把这一族夹具全判红，与本轮 B-1 同类 |
| **I-2** | `MNEMOSEED_LOCAL_PROTECTED_HOMES` 全仓无读者无写者 ⇒ B-17 的第三条前置永假、不可测 | §8.1、B-17 | **从 B-17 删除 precondition 3**，立 **U-13（UNKNOWN-on-472）**：472 落地 R2 后，`storage export` 经**同一个 `connect()`** 自然继承该拒绝，不新增第二个读者；在那之前 `§8.3` 的残留写进 as-is 边界 | 全仓 grep：`src/`/`tests/`/`eval/` **零命中**；只有 `docs/zh/design/472-fragment-compaction-v1.md:589,599,603,609,699,888` 与本文；472 把生产者排为未来 work（`472-…-slices-v1.md:61,132,220`） |
| **I-3** | B-12 写死了未裁的 W0.3 变体 ⇒ owner 若选 (b) 该 bar 不可满足 | §4.4、§10.1、片 W0.3 | 拆 **B-12a（文件优先）** / **B-12b（WARN 恰好一条且 `preset` 跟 env）**；「owner 在 start 时点名变体」写成**开工前置 SG-1**（片文档 §0 第 12 条） | `config.py:604-608`（今天是 env 优先）；`tests/test_config.py:41-47` 是它的行为证人（只在 12a 下才改） |
| **I-4** | `STORAGE_MODE` 被继承进 storage 子进程，`config.py:604-608` 是 live 代码，绑定当场被击穿 | §8.2.1 规则 5 | 子进程 env **删除** `STORAGE_MODE`（不是设空串），并断言「解析出的 preset == 目标 home 的 config.toml 里写的 preset」；**B1 自带这条清理，不依赖 B0 的 W0.3 取值** | `config.py:604-608`；仓内先例：`tests/test_daemon_reinforce_async.py:94` 自己 `delenv("STORAGE_MODE")` |
| **I-5** | 没有一条规则拒绝「没有版本化读」的后端当 golden baseline | §6.1 | 加**基线资格**一句：被用作 golden baseline 的后端**必须**声明 `VECTOR_SNAPSHOT`；未声明 ⇒ **拒绝当基线**（O3 是召回面的宽容，不是 pin 的许可） | `backend-compare-20261202/D/report.md:211-224`（`collection.version` 不存在；`fork` 抛 `NotImplementedError: … not implemented for Local Chroma`；docstring「This only works for Hosted Chroma for now.」）、`:306,318` |
| **I-6** | `sqlite_vec_exact` 没有绑定语义；读成 `vec0` 就在本仓真实 OR 过滤下静默截断 | §4.1.1 注、§12 OD-1、§13 U-2 | 名字**绑定为「SQLite 内存储的 float32 矩阵上的精确扫描（并座选项 B）」**，**不是** `vec0`；`vec0` 不得以任何别名出现在本批；OR 截断进 **OD-1 的否决输入**；U-2 用**已落地的 B/C/D 数字**关账 | `backend-compare-20261202/C/report.md:148`（`median 7, min 0, 51/60 probes short`，无报错）、`:23`；`B/report.md:22-27`（5.09 ms p50 / composed 6.37 ms / 204.2 MiB） |

**三条由这轮直接产生的行为约束（只改机械形态，不改方向）**：

1. **纯度是安装期谓词**（`load_config` 抛 / `doctor` 显示），**不是**建栈期保险丝。进程内用 `Config(...)` 直接拼出来的栈不受它约束——这是**刻意的不对称**：安装面 fail-closed，进程内组装面必须显式 `preset="custom"`。
2. **home 绑定由三条断言合成**：「`CONFIG_DIR == home`」（进程绑定）+「每个实例的**声明位置键**（`uri`/`path`/`model_dir`）都在 `home` 之下且为绝对路径」（数据绑定；**v4 更正**：键名按驱动声明，不是硬编码 `path`，见 §0.6 与 §8.2.1 2b/2d）+「`server` preset 以 DSN 值为绑定对象」（第三种绑定）。少任何一条都能构造出「读 A 却写 B」。
3. **`STORAGE_MODE` 在 storage 动词里不存在**（子进程删除），因此动词行为与调用者的 shell 环境无关。

### 0.6 本轮（v4）折叠的 QA 第三轮条目（1 BLOCKER + 2 NIT）

> 纪律：本轮**只**改位置键的判定机制，以及两处文档自相矛盾。方向、OD 裁决、片边界与 allowlist 一字不动。

| QA | 判决（一句话） | 锚点 | 折叠后的形态 | 证据（2026-12-02 复核） |
|---|---|---|---|---|
| **B-1（v4）** | 规则 2b 只探 `path`，而向量驱动的位置键是 `uri`；`_resolve_storage_paths` 也只重绑 `path` ⇒ 一份**副本** home 里的 `uri` 走**进程 CWD**，`storage digest/export` 会打开**仓库自己的 store**（并在那里写 `_versions/latest_version_hint.json`），换个 CWD 就在别处静默建空 store；两种都让 B-6/§10.2 绿着，因为 `corpus_identity.path` 仍然等于副本 | §8.2.1 规则 2b、§10.1 B-6 | 2b 从「硬编码 `path`」改成**每驱动声明位置键**（`LOCATION_KEY`）+ 未声明即**拒绝**（fail-closed）+ **相对值即拒绝**（CWD 不由动词控制）+ **声明键之外的位置参数名即拒绝**（F-21）；并新增规则 **2d**：副本的 config 由**调用方**自锚，动词**永不改写 config** | `lancedb_embedded.py:122`（位置参数是 `uri`）、`:67`（默认 `CONFIG_DIR/chunks.lance`）、`config.py:589-594`（重绑只认 `path`）、`eval/corpus-baseline-home/config.toml:3-4`（`uri` 是**仓库相对**路径） |
| **NIT-1（v4）** | 反向守门用例 `monkeypatch` 的是 `config.check_backend_purity`，但 `factory.py:16` 是**具名直接 import** ⇒ 桩永远不会被查问，用例在「调用被搬进 `build_stores`」时照样绿 | §4.1.5、片 W0.11 | 用例除桩之外**再加一行结构断言** `assert "check_backend_purity" not in vars(factory_module)`；两条都过才算过 | `storage/factory.py:16`（`from mnemoseed_local.config import LAYER_TYPES, Config`） |
| **NIT-2（v4）** | §4.1.2 的代码块用 `PRESET_FAMILY[config.preset]`，同一节的散文却要求 `.get(...)`（未知 preset 不得 `KeyError`）⇒ 实现者会照代码块写出会 `KeyError` 的版本 | §4.1.2 | 代码块改成 `.get(...)` + `None` 即返回 `[]`；并在 §4.1.4 写清「已知字面量键可以索引、**全域纯函数必须 `.get`**」 | §4.1.2 代码块 vs 该节末段 |

## 1. Steelman（目标与核心决策，用我自己的话）

**目标（owner 2026-12-02 意图，本席复述）**：一次安装只选一个存储后端，选择发生在**安装期**；存在一个默认，使绝大多数用户**从不被问**；MIT 的本地构建是 local-first（一条命令、本机运行、零外部服务）；需要时用一个最小 CLI 向导引导；**服务器后端（Postgres + pgvector）必须被严肃对待**，因为它是未来托管/SaaS 模式的底座——尽管它不会是默认，也尽管**首发只交付它的契约**（OD-2）。

**这个目标真正要解决的东西**不是「支持第二种数据库」，而是三件事：

1. **可变性**：今天「存储栈」事实上被硬编码在五处互不相识的位置——`PRESETS` 字典（`config.py:39-48`）、出厂模板里写死的 isolated 实例（`config.py:1009-1011`）、`up` 打印的一行硬编码文案（`cli.py:350-352`）、安装器的 `init --mode`（`install.ps1:541-543`）、以及**回归 pin 的逐文件哈希**（`manifest.py:51-63`）。前四处是配置问题，第五处是**契约问题**。
2. **诚实**：一个安装只有一个后端，因此**不存在**「这个小部分在 A、那个小部分在 B」的模糊态；后端不可用必须**当场失败并说人话**（F-3 就是现成的静默回退通道）。
3. **不被默认绑架**：默认必须便宜到可以永远不问用户；服务器后端必须**可选、显式、可退出**，且它的运维现实（vacuum / REINDEX / 服务宕机）必须写进产品承诺。

**四个核心决策（本稿，v2 后仍成立）**：

1. **后端 = `preset` 的一个取值**，不是新机制。`preset` 已经是「把四个层映射到四个默认 driver」的那张表（`config.py:39-48`）、已有 `ConfigError` 校验与错误文案（`config.py:604-608`）、且**不是** configwrite 的可写键（`configwrite/service.py:26,1485`）。把后端塞进 `preset` 是**零新概念**。
2. **回归 pin 从「文件字节」改成「逻辑导出流」**（§6）。一个序列化，三个用户：跨后端相等证明 / 导出导入验证 / 470 的重冻结。
3. **驱动契约 = 99 个端口方法的行为契约 + 3 条 HARD 能力 + 一份诚实的可选能力表**（§5）。相对 v2 之前只多**一个**读方法：`list_config_keys()`（OD-7 已裁，§0.4）；§5.5 的 `chunk_state` 仍是 OD-4，**不**加。
4. **服务器后端是「同一产品的另一块底盘」，不是另一个产品**：embedding 留在本机（BGE-m3 ONNX），只有**存储**外移。首发中它是**契约预留**（§0.1）。

一句话：**把一个安装的存储选择变成一个取值；把「同一份数据」从字节定义改成逻辑定义；把服务端的运维现实写进承诺，并在首发里只交付它的契约而不交付它的驱动。**

## 2. 现状实测与可复核事实（本设计的全部事实底座）

### 2.1 端口面（契约的形状）

| 事实 | 证据 |
|---|---|
| 四层端口、方法计数被测试硬钉：`VectorStore` 16 / `GraphStore` 28 / `MetaStore` 51 → **52** / `Embedder` 3 = **98 → 99** | `storage/ports.py:1121-1234`（VectorStore，**16 个方法**，本轮逐个点算）、`:1242-1379`（GraphStore）、`:1395-1689`（MetaStore）、`:1692-1705`；`tests/contract/method_mapping.py:171-176` |
| 每个方法与契约测试**一对一映射**，缺项硬失败 | `tests/contract/method_mapping.py:14-147`；`tests/contract/test_contract_coverage.py` |
| `Capability` 是 frozen exact list（12 个值，4 层） | `ports.py:789-806` |
| 启动闸只对**表里有的**能力生效：HARD 三条、DEGRADE 七条 | `ports.py:858-924` |
| HARD = `META_TRANSACTION` / `GRAPH_VERSION_CHAIN` / `VECTOR_METADATA_FILTER` | `ports.py:858-877` |
| 错误族：`StorageError` + 5 个具名子类；**无「后端不可用」** | `ports.py:930-940,1090-1098,1101-1110` |
| 驱动构造失败被压成一句通用消息 | `storage/registry.py:55-58` |
| 驱动注册是**包 import 副作用**：`drivers/__init__.py` 逐个 import 五个驱动模块 | `storage/drivers/__init__.py:4-10` |

### 2.2 配置面（选择的形状）

| 事实 | 证据 |
|---|---|
| `LAYER_TYPES = ("vector","graph","meta","embed")`；`PRESETS = {"embedded": {…}, "custom": {}}`；`DEFAULT_PRESET = "embedded"`；`DEFAULT_INSTANCE = "main"` | `config.py:37-52` |
| 解析优先级（弱→强）：preset 默认 < 显式 layer driver < named instance driver | `config.py:494-532`（docstring `:497-500`） |
| `STORAGE_MODE` 环境变量覆盖文件里的 `preset` | `config.py:604-608`（见 F-3） |
| 出厂模板**写死** `preset = "embedded"` 与 `[storage.graph.instances.isolated] driver="sqlite_graph" path="isolated.db"` | `config.py:944-949`、`config.py:1009-1011` |
| `path` 参数会被重绑到 **`live_home_dir()` 的调用期返回值**（相对路径 → `home / value`） | `config.py:582-594`、`:615` |
| **`CONFIG_DIR`/`CONFIG_PATH` 是 import 期常量**，与上一条不是同一个求值时刻 | `config.py:26-35`（见 F-17） |
| `preset`/`storage`/`baseurl`/`auth` 是 **boot-scope** 键，**不在**配置写注册表里 | `configwrite/service.py:26`、`:1485` |
| 出厂 daemon 在 boot 期**一次性**构建存储栈 | `daemon/app.py:1130`；`cli.py:355`；`cli.py:717` |

### 2.3 内嵌后端现状

| 事实 | 证据 |
|---|---|
| lance 驱动：位置键是 **`uri`**（**不是** `path`），默认 `CONFIG_DIR/chunks.lance`，`**kwargs` 吞掉一切未知键，**进程内一把写锁** | `drivers/lancedb_embedded.py:67,122,125,129,110-140` |
| `_to_row` 写 29 列，其中 `needs_reconcile=False`、`hit_count=0`、`last_hit_at=None`、`reinforce_count=0` **写死**；`last_reinforced` **不是 NULL 就是 `ingested_at`**；`score` 的三个分量**写死 0.0** | `drivers/lancedb_embedded.py:626-696`（`:672-681`、`:685-688`） |
| `_to_stamp` 能读回 `turn_start/turn_end`/`session_id`/`rules`/`needs_reconcile`，**读不回**计数 | `drivers/lancedb_embedded.py:698-747` |
| sqlite 驱动把 `apply_migrations` 放在构造函数里（**构造即连库**，天然 fail-closed） | `drivers/sqlite_meta.py:103-114`；`drivers/sqlite_graph.py:290-297` |
| 迁移是「结构化 DDL 操作 + 一个渲染器」；`AddTrigger` 已带 `pg_action`，**没有**第二渲染器 | `drivers/_migrations.py:1-10,31-95,126-130,74-84` |
| **schema 里的物理表共 21 张**（`CreateTable` 出现次数，本轮逐条点算），另有机制自有表 `schema_version` | `drivers/_migrations.py:223,255,273,288,298,313,326,337,349,400,417,444,519,569,651,720,749,819,840,866,879`；`:162-167`（`schema_version`） |
| `score_pool` 单例表自 v3 起**无端口读写** | `_migrations.py:313-324`、`:396-399`（见 F-19） |

### 2.4 评测面（pin 的形状——本稿要改的东西）

| 事实 | 证据 |
|---|---|
| `CorpusManifest` 四要素含 `embedder_model_version` | `eval/realcorpus_recall/manifest.py:19-32` |
| `corpus_digest(root)` = 逐文件（相对路径 + 大小 + sha256）串联 | `manifest.py:51-63` |
| `embedder_model_version` 由**按 preset 键的映射表**派生，只认得 `embedded` | `manifest.py:66-82`（见 F-16） |
| 漂移检测：`verify_manifest` 不等即 `InvalidRun` | `manifest.py:121-123`；`cli.py:92` |
| S0 序列：`_verify_home` → `snapshot_pristine` → `baseline = directory_digest(pristine)` → 每 run 断言 `directory_digest(work) == baseline` → `pin_home_in_config(work)` → `daemon_context(work)` | `eval/realcorpus_recall/cli.py:157-188`；`corpus.py:69-87`；`isolation.py:109-122` |
| 该 pin 对**任何留下旁挂文件的只读打开**都敏感（`-shm`/`-wal`） | `.mnemoseeding/works/design-addenda-20261202/471-execution-state-recall-mechanism-v2.md:38,271` |
| 18 列冻结清单（A.1）只跑 lance；五个评分列已迁出（`scores.db`），否定断言防「忘了删」 | `tests/contract/test_schema_freeze.py:33-53,67-85,87-97` |

### 2.5 契约套件与 doctor 的现状（v2 新增两行）

| 事实 | 证据 |
|---|---|
| 契约套件有 3 处**无法用端口表达**的裸行断言：`token_hash` 落地、`revoked` 列、FK cascade 后行消失 | `tests/contract/_support.py:203-206`；`test_contract_meta.py:144`（cascade）、`:190`（revoked）、`:263-266`（token_hash） |
| `doctor` 在 storage 失败时**提前 return** | `cli.py:716-722`（见 F-18） |
| 首次 `up` 会**取回** ONNX 制品（不是零 egress） | `cli.py:285-326`，逐字：`the first \`mnemoseed-local up\` fetches {missing} into {target}`（`:321-322`） |

### 2.6 已在对座稿里确立、本稿继承的约束

- 472：维护面是**驱动能力**、不是端口方法（`472:627,841`）；读者契约允许「一次读可能跨一个维护周期」（`472:13`）；召回面失败必须 typed + 503（`472:694`）。
- 470 增补：identity 制品是 owner 白名单内的数据文件（`470-addendum:247,279,432`）。
- 471：扫描面**只能是临时副本**（`471-v2:271`）。

## 3. 理论锚（本设计**不借**任何行为理论）

**声明：本设计不引用 `docs/zh/design/REFERENCES.md` 的任何 `R#` 条目，不新增条目，不改变任何已注册条目的适用面。v2 不改变这个结论。**

**为什么可以不借**：本设计**不改变任何行为语义**——不改打分公式、不改衰减 λ、不改检索排序、不改 dream 管线、不改 verbatim/gist 分割、不改 provenance 不可变性。它只回答「字节落在哪个引擎里」，以及「怎么证明换了引擎之后数据还是同一份」。正确性判据是**机械的**（摘要相等 / 契约测试全绿 / 故障类型正确），不是心理学的。强行给基础设施找一个神经科学类比，正是 472 已经明文拒绝过的那种做法（`472:109`：把压实类比成 consolidation 是「错的且有害的」，因为它会诱导「顺手修数据」）。

**「不借」清单（会被诱惑但明确拒绝）**：

| 被拒绝的类比 | 为什么拒绝 |
|---|---|
| 「换后端 = 换脑区」/ CLS 双系统（R1） | R1 说的是两套**表征**的分工，本仓已由 verbatim/gist 双层实现（`stamp.py` chunk 通道 + `graph.py` cortical node）。再借给「引擎选择」会暗示「两个后端各存一部分更符合记忆」——恰好违反「一个安装一个后端」。 |
| 「维护 = consolidation / sleep」 | R2/R14 的机制面已由 dream 拥有；472 已拒绝同一类比（`472:109`）。 |
| 「迁移 = reconsolidation」（R5） | R5 讲**读取后**记忆更易改写；本稿的迁移是**复制**，源库保持不可变（§8.3）。借 R5 会诱导「迁移时可以顺手修正」。 |
| 任何「存储位置影响记忆强度」的说法 | 无。若要证明「换后端不改变行为」，判据是 §10 的机械 bar。 |

**结论**：本设计的理论锚是**空集**，这是它的正确形态；一个非空的理论锚会说明设计与行为语义耦合了，那是错的。

**v2 追加一条「不借」**：**导出/导入不是「睡眠中重播」或「记忆再巩固」的工程版本**。它是**停机搬移**（§8.1），判据是逐字节相等（§6.7 G-1）；任何把它叙事成「离线巩固」的说法都会为「顺便修数据」开后门，直接违反 provenance 不可变的红线。

## 4. 选择面（第 1 问：选择住在哪里、默认是什么、不选的人为什么永远不会被问）

### 4.1 配置键与**后端族纯度**（B-1 的落点，本节是本稿最重要的机械定义）

#### 4.1.1 唯一的键

```
# ~/.mnemoseed-local/config.toml
preset = "embedded"        # 取值：embedded | embedded_sqlite | server | custom
```

- **键名 = `preset`**（顶层，已存在）。**不是**新键（§1 决策 1）。
- **取值集**（`PRESETS` 增加两项，`VALID_PRESETS` 自动跟随 `config.py:50`）：

| `preset` | vector | graph | meta | embed | 首发可用？ |
|---|---|---|---|---|---|
| `embedded` | `lancedb_embedded` | `sqlite_graph` | `sqlite_meta` | `bge_m3_onnx` | **是**（今天的出厂栈，`config.py:41-46`） |
| `embedded_sqlite` | `sqlite_vec_exact`（新；**语义已绑定**，见下方注；名待 OD-1） | `sqlite_graph` | `sqlite_meta` | `bge_m3_onnx` | 待 OD-1（片 B3） |
| `server` | `pg_pgvector`（新） | `pg_graph`（新） | `pg_meta`（新） | `bge_m3_onnx` | **否——契约预留**（§0.1、§7.8） |
| `custom` | — | — | — | — | 是（每层显式；**唯一允许混合**） |

**`sqlite_vec_exact` 的语义绑定（v3，I-6）**：它是「把稠密矩阵**存进 SQLite**（BLOB/行式），检索时读出并做**精确**扫描」——即并座的**选项 B**。它**不是** `sqlite-vec` 的 `vec0` 虚拟表。理由不是口味，是**测量**：`vec0` 在本仓**自己生成的 OR 形态**过滤下**静默截断**——`backend-compare-20261202/C/report.md:148` 逐字 `10,463 ✓ | 9 / 60 | median 7, min 0, 51/60 probes short`（**无异常、无 WARN**）；精确扫描是 `exact`（`B/report.md:22-27`：5.09 ms p50 / 5.81 p95、composed 6.37 ms、204.2 MiB 单文件）。⇒ 任何把 `vec0` 挂在 `sqlite_vec_exact` 名下的实现，都会让**默认后端**在 M4（`VECTOR_METADATA_FILTER`）下静默丢行；**`vec0` 不得以任何别名出现在本批**。将来若要做它，它是**另一个驱动名** + 一条能抓住 OR 截断的契约测试（§5.2 M4），不是改名。

#### 4.1.2 纯度谓词：按**后端族**判定，不是按「有没有显式覆盖」

v1 的谓词错误在于它把 **「显式」** 当成了 **「跨后端」**。出厂模板本身就显式写了 isolated 实例（`config.py:1009-1011`），而 server 安装**必须**改那一行（F-4）；把「显式即非法」写进 load 期等于让模板和合法安装都进不去。

**v2 的定义（逐字可执行）**：

```python
# config.py，一个模块常量 + 一个纯函数；两处调用点同源（load_config / doctor，见下方调用点表）
BACKEND_LAYERS: tuple[str, ...] = ("vector", "graph", "meta")  # "embed" is not a backend

#: driver name -> backend family, per layer. A driver not listed here is its own family
#: ("<layer>:<driver>"): an unregistered/foreign driver can never be silently "same family".
DRIVER_FAMILY: dict[str, dict[str, str]] = {
    "vector": {"lancedb_embedded": "lance", "sqlite_vec_exact": "sqlitevec", "pg_pgvector": "pg"},
    "graph": {"sqlite_graph": "sqlite", "pg_graph": "pg"},
    "meta": {"sqlite_meta": "sqlite", "pg_meta": "pg"},
}

#: preset -> the family it prescribes for each backend layer. None = no prescription ("custom").
PRESET_FAMILY: dict[str, dict[str, str | None]] = {
    "embedded": {"vector": "lance", "graph": "sqlite", "meta": "sqlite"},
    "embedded_sqlite": {"vector": "sqlitevec", "graph": "sqlite", "meta": "sqlite"},
    "server": {"vector": "pg", "graph": "pg", "meta": "pg"},
    "custom": {"vector": None, "graph": None, "meta": None},
}


def driver_family(layer: str, driver: str) -> str:
    """The backend family a driver belongs to; an unknown driver forms its own family."""
    return DRIVER_FAMILY.get(layer, {}).get(driver, f"{layer}:{driver}")


def check_backend_purity(config: Config) -> list[tuple[str, str, str, str]]:
    """Pure: (key, driver, family, prescribed_family) for every cross-family resolution.

    Legal iff, for every backend layer and every resolved instance (named instances
    included), the instance's family equals the family the preset prescribes for
    that layer. The embed layer is exempt: an embedder is inference, not a backend.
    An unknown preset prescribes nothing: ``.get``, never an index -- preset
    legality is ``layer_instances``' job, so the error type stays ConfigError.
    """
    prescribed = PRESET_FAMILY.get(config.preset)
    if prescribed is None:
        return []
    issues: list[tuple[str, str, str, str]] = []
    for layer in BACKEND_LAYERS:
        want = prescribed[layer]
        if want is None:  # custom: no prescription, nothing to violate
            continue
        for name, inst in config.layer_instances(layer).items():
            fam = driver_family(layer, inst.driver)
            if fam != want:
                key = (
                    f"storage.{layer}.driver"
                    if name == DEFAULT_INSTANCE
                    else f"storage.{layer}.instances.{name}.driver"
                )
                issues.append((key, inst.driver, fam, want))
    return issues
```

**由此直接得到三条规则，每条都有具名用例（§4.1.5）**：

1. **同族 = 合法**：显式写出 preset 已经规定的那个 driver（`embedded` + `[storage.graph] driver="sqlite_graph"`），或写下同族的另一个 driver（`server` + `driver="pg_pgvector"`），**一律合法**。这条是 v1 缺的正向半边——没有它，出厂模板与 78 个测试夹具都进不去。
2. **跨族 = 非法**（只对具名 preset）：任何层的任何实例（含 `main` 与所有命名实例）解析出的族必须等于该 preset 为该层规定的族；不等即 `ConfigError`，**键名精确指到那个覆盖**（`storage.graph.instances.isolated.driver`），错误里同时给出「实际族 / 规定族 / 该族的合法 driver 列表」。
3. **`embed` 豁免**：`bge_m3_onnx` / `synthetic` / 未来的本地模型**不是后端**（§1 决策 4：embedding 始终在本机）。把 embed 纳入纯度会禁止「换本地 embedder」这件与后端无关的事，也会让 `synthetic` 测试栈在 `server` preset 下非法。

**「isolated 实例必须与其层的解析 driver 同族」是上面的推论，不是第四条规则**：`graph.isolated` 是该层的一个实例，规则的 (2) 已逐实例覆盖它。本稿把它单独写出来，只因为它是最容易被忘了的那一个（F-4 的现场）：**一个安装的 `graph.main` 与 `graph.isolated` 可以是同一后端的两个库（D6），但绝不可是两个后端。**

**调用点（v3 定稿，取代 v2 的「三处同源」）**：

| 调用点 | 形态 | 为什么在这一层 |
|---|---|---|
| `load_config`（**文件来源**，返回前） | **抛** `ConfigError`（fail-closed） | 安装期是唯一该判它的时刻：「一个安装一个后端」是**安装**的性质，不是**建栈**的性质。`src/` 里唯一构造 `Config(...)` 的地方就是 `load_config`（`config.py:927`），因此它覆盖**全部产品路径** |
| `doctor` 的 storage 段 | **显示**，不抛：每层一行「规定族 / 解析族」；`custom` 另打 mixed WARN（§4.5） | 让用户看见自己装的是什么；F-18 要求 doctor 收集后统一报告，绝不因为一项失败就不报其他项 |
| ~~`factory.build_stores`~~ | **删除**（v2 写的「build_stores 之前，`factory.py:85`」就是本轮 BLOCKER） | 建栈被**大量进程内夹具**直调（`tests/test_registry.py:151,168,187,203,228`），且 `_full_config()` 是 `preset="embedded"` + `fake_vector/fake_graph/fake_meta`（`:98-107`）⇒ 3 条违规；`reference_*` 驱动同理。**建栈不是安装**：把判定放在这里，等于要求每个测试夹具先声明后端，与「一个安装一个后端」无关 |

`check_backend_purity` 对未知 preset **不得** `KeyError`：取 `PRESET_FAMILY.get(config.preset)`，查不到即返回 `[]`；preset 的合法性仍由 `layer_instances` 的既有校验负责（`config.py:505-506`），错误类型因此始终是 `ConfigError`。

#### 4.1.3 v1 谓词的实际杀伤面（MEASURED，本轮实测）

| 测量 | 数字 | 命令 |
|---|---|---|
| `tests/` 下的 Python 文件 | **285** | `pathlib.Path("tests").rglob("*.py")` |
| 含 `driver="…"` 字面量的测试文件 | **81** | 同上 + 正则 `driver\s*=\s*["']` |
| 其中**没有任何** `preset = "custom"` 的文件 | **78** | 同上 + 正则 `preset\s*=\s*["']custom["']` |
| 提到 `instances.isolated` 的测试文件 | **54** | 同上 + 子串 |

⇒ v1 的谓词（「`preset != custom` 且有显式 driver/instances 覆盖 ⇒ ConfigError」）会让**至少 78 个测试文件**在 `load_config` 处直接红，并让**出厂模板自己**非法（`config.py:948` + `:1009-1011`）。这不是「测试要改」，这是**谓词写错了**。

#### 4.1.4 提示文案里的写死必须消失（F-14）

`config.py:743-748` 与 `cli.py:698-703` 在给「补一张 isolated 表」的修复提示时把 `sqlite_graph` 写进字符串。修法**不是**改字面量，而是：提示由 `PRESET_FAMILY[config.preset]["graph"]` 反查该族的合法 driver（`graph` 族在 `server` preset 下给出 `pg_graph`）。**这里的 `[...]` 是合法的**：该提示只在 `preset` 已由 `load_config` 校验为合法取值后生成（**已知键**）；而 §4.1.2 的 `check_backend_purity` 是**全域**函数，必须 `.get`（**未知键**）——两处是同一条规则的两侧，不是两套规则。**规则：仓内任何用户可见的 driver 名提示不得是字面量，必须由族表派生**；bar B-11 的变异就抓它。

#### 4.1.5 具名用例（纯函数，`tests/test_config.py`，**allowlist 已加**）

| # | 用例 | 输入 | 期望 |
|---|---|---|---|
| **P-1** | `template_default_is_pure` | 对**每个** `init` 可达的 backend，把 `_backend_config_toml(b)` 解析成 `Config` | `check_backend_purity == []`（模板永不非法） |
| **P-2** | `same_family_isolated_is_legal` | `preset="embedded"` + 出厂模板 | `[]`（就是今天出厂的样子） |
| **P-3** | `same_family_explicit_layer_is_legal` | `preset="embedded"` + `[storage.graph] driver="sqlite_graph"` | `[]` |
| **P-4** | `cross_family_layer_is_illegal` | `preset="server"` + `[storage.meta] driver="sqlite_meta"` | 1 条，key=`storage.meta.driver`，`("sqlite","pg")` |
| **P-5** | `cross_family_instance_is_illegal` | `preset="server"` + `[storage.graph.instances.isolated] driver="sqlite_graph"` | 1 条，key=`storage.graph.instances.isolated.driver` |
| **P-6** | `embed_override_is_exempt` | `preset="server"` + `[storage.embed] driver="synthetic"` | `[]` |
| **P-7** | `unknown_driver_is_its_own_family` | `preset="embedded"` + `[storage.vector] driver="mystery"`；同形再加 `preset="custom"` | 前者 1 条（family=`vector:mystery`）；后者 `[]` |
| **P-8** | `hint_names_the_prescribed_family` | `preset="server"` 缺 isolated 表 | 错误文案含 `pg_graph`，**不含** `sqlite_graph` |

- **调用点两处（v3）**：`load_config` 返回前（抛）+ `doctor` 的 storage 段（显示）。**`factory.build_stores` 里没有这个调用**（§4.1.2 的调用点表）。**禁止**两处各写一份判断：两处都调同一个 `check_backend_purity`。
- **进程内测试栈一律 `preset="custom"`**：谓词只对**文件来源**的 `Config` 是门；进程内拼出来的 `Config(preset="embedded")` 不是安装，也就不受门约束。
- **`tests/test_registry.py` 不进 allowlist、不改一行**（B-1 的裁决）：它那 3 条违规是「谓词越界」的**证据**，不是「夹具要改」的证据。改它等于把证据删掉，并让 S-7 永远无法再对真实套件开火。
- **反向守门用例不能只有 `monkeypatch`（v4，NIT-1）**：`storage/factory.py:16` 是**具名直接 import**（`from mnemoseed_local.config import LAYER_TYPES, Config`），所以 `monkeypatch.setattr(config, "check_backend_purity", boom)` 只改 `config` 模块的绑定；`factory` 一旦（在将来）具名 import 它来调用，桩**永远不会被查问**。用例必须**同时**断言 `assert "check_backend_purity" not in vars(storage.factory)`——结构断言才是「调用不在建栈里」的那条机械证据。
- **load 期开火的预期半径 = 0（本轮 grep 实测）**：跨族存储驱动名（`fake_vector`/`fake_graph`/`fake_meta`/`fake_embed*`/`no_snapshot_vector`/`no_edge_list_graph`/`no_transaction_meta`/`no_such_driver`）在 `tests/` 中**只**出现在直拼 `Config(...)`/`LayerSpec(...)`（`tests/test_registry.py:102-105,165-166,181,201,225`；`tests/contract/test_degradation.py:76,139,199`），**没有一处**写进 TOML 字符串；`tests/` 里 `preset="custom"` 的三处 TOML（`tests/test_config.py:43,118`、`tests/test_capture_recall_setup.py:36`）都是合法形态。**真正的测量仍是片 B0 的 golden corpus（U-12）**；若它翻红，S-7 开火，而不是「顺手改夹具」。
- **golden corpus（片 B0 的验收）**：全套 `uv run pytest -q` 必须零夹具改动地全绿。**若发现除 `tests/test_config.py` 之外的任何文件需要改夹具**，那是谓词过严的信号 ⇒ 触发 stop 规则 S-7（§4.1.6），**不许**顺手改夹具。
- **`tests/test_config.py` 为什么进 allowlist**：P-1..P-8 住在这里，且这里已有 6 个「显式 driver 在默认 preset 下生效」的既有断言（`:52,71,87,98-112,118`），它们**必须保持绿**——它们是「同族合法」这一正向半边的既有证人。把它们改成别的形态就等于把谓词的证据删掉。

#### 4.1.6 v2 新增 stop 规则

**S-7（谓词过严）**：实现纯度谓词时，若**除** `config.py`/`cli.py`/`tests/test_config.py`/新增测试 之外的任何文件必须改动才能让套件转绿 ⇒ **停**，回本文件复核 `DRIVER_FAMILY`/`PRESET_FAMILY`（极可能是把某个合法驱动漏登记成自己的族）。禁止以「这批顺手改夹具」收口。

### 4.2 安装期的入口（F-5）与**已填充 home 的守卫（I-1）**

```
mnemoseed-local init --backend <embedded|embedded_sqlite|server>
```

#### 4.2.1 无参数 = 逐字节不变（N-1 的实现）

缺省不写 `--backend`：行为与今天**逐字节相同**（`default_config_toml()`，`cli.py:152-157`）——模板里的 `preset = "embedded"` 就是默认后端。**默认不是「问出来的」**，是模板里的一个字面量。

#### 4.2.2 已存在配置时的守卫（I-1：v1 的未守卫切换必须堵死）

今天的现实：`cmd_init` 在 `CONFIG_PATH` 已存在且给了 `--force` 时**用出厂模板覆盖**（`cli.py:136-144`），`--mode` 路径则从不重写（`cli.py:145-151`）。一条 `--backend X` 若沿 `--force` 走，就会在**数据仍在旧后端**的 home 上把配置指到**空的新后端**——从用户视角看是「记忆一夜蒸发」（数据还在旧库里，但产品再也看不到它）。这是**静默数据消失**，与 §7.3 的「绝不静默回退」同一族红线。

**规则（fail-closed）**：

| 情形 | 行为 |
|---|---|
| `CONFIG_PATH` 不存在 | 直接写 `_backend_config_toml(backend)`（无守卫必要） |
| 存在，且 `load_config()` 解析出的后端 == `--backend` | 打印 `backend unchanged: <name>`，不写文件，退出 0（重跑幂等） |
| 存在，后端不同，且**当前栈可构建**：逐族计数全 0 | 允许切换，打印一行 `old backend empty; switching` |
| 存在，后端不同，且**当前栈可构建**：任一族计数 > 0 | **拒绝**，退出 1，打印下面的四步序列 |
| 存在，后端不同，且**当前栈构建失败**（服务不在 / 依赖缺失） | **拒绝**（无法证明为空 ⇒ 视为有数据），退出 1，打印序列 + 失败原因 |
| 存在，后端不同，且显式带 `--i-have-exported` | 允许切换，打印 `proceeding on the operator's explicit assertion` |

- **`--i-have-exported` 是唯一绕过口**（名字刻意难看）：它是一条**操作员断言**，不是探测。日志里记一行 `audit: backend switch asserted by operator`。
- **拒绝时必须打印的四步序列（逐字进错误消息）**：

```
refusing to change the storage backend: preset=embedded -> server with data present
  1) mnemoseed-local storage export --home <home> --out <file.jsonl>
  2) mnemoseed-local init --backend server            (writes the new config)
  3) mnemoseed-local storage import --home <home> --from <file.jsonl>
  4) mnemoseed-local storage verify --home <home> --from <file.jsonl>
then re-run with --i-have-exported only if you exported everything you need
```

- **计数从哪来**：`_backend_counts(config)` —— 对**新的** `load_config()` 结果调 `build_stores`，再逐族取 `Page(0,1).total`（`PageResult.total` 是每个族现成的廉价计数，`ports.py:89-96`）。**不新增端口方法**。`chunks` 按 profile 累加（`list_chunks(ChunkFilter(profile_id), Page(0,1)).total`）。
  **覆盖 = §6.4 的 15 个导出族，不含 8 张排除表**：一个只有 `tokens` 的 home 会被算成「空」（这是**声明过的**结局：`tokens` 永不迁移、迁移后重新签发，§0.4），但**不许静默**——允许切换时先打印一行 `counted: 15 families (tokens and 7 other tables are never carried; see §6.4)`，让别人看得见「空」的边界在哪。
- **顺序**：守卫必须在**写文件之前**跑（读旧配置 → 建旧栈 → 计数 → 再写）。写配置是这条命令唯一一次写，写在最后。
- **bar**：B-14（§10.1）。

#### 4.2.3 `--backend server` 在首发中的行为（OD-2）

`init --backend server` **可用**于写出配置与跑探针（§7.2），但随后 `up` 会因驱动未发布而 typed 失败（`BackendUnavailable(reason="driver module not published: pg_pgvector")`）。为了不让用户掉进坑里，`init --backend server` 在**首发**中额外打印一行并**退出码 2**（「已写入配置，但该后端在首发中不可用」），且**不**删除已写文件（删除会让用户失去他刚提供的信息）。**首发之外**（OD-2 翻转）该行为取消。

- **`--backend custom` 永不接受**（`choices=BACKENDS`，`BACKENDS = tuple(PRESETS) - {"custom"}`）：混合栈**永远不是安装期产物**（§4.5）。
- **向导**（§9.4）：仅当 `--backend` 无值 **且** `stdin.isatty()`；非 TTY 视为「未传」，因此**安装器、CI、管道永不提问**。

### 4.3 每个后端在配置里必须显式给出的东西

| 后端 | 必填参数 | 落点 | 缺省时 |
|---|---|---|---|
| `embedded` | 无（可省；**位置键名随驱动不同**：vector 是 `uri`、graph/meta 是 `path`、embed 是 `model_dir`，省略即落到 `CONFIG_DIR/*`） | `lancedb_embedded.py:120-132`、`sqlite_meta.py:103-109`、`sqlite_graph.py:290-297` | 用 home 内默认路径 |
| `embedded_sqlite` | 无 | 同上（vector 改为 sqlite 文件） | 同上 |
| `server` | `dsn_env`（**环境变量名**，不是 DSN 本体）；可选 `schema`、`connect_timeout_s`、`statement_timeout_s`、`pool_max` | `[storage.vector]`/`[storage.graph]`/`[storage.meta]`/`[storage.graph.instances.isolated]` | **load 期 `ConfigError`**，绝不猜 |

- **DSN 绝不出现在配置文件里**（仓规「never commit secrets」+ `secrets/refs.py:1-15`）。`dsn_env = "MNEMOSEED_PG_DSN"` 只装**变量名**；现有 `ENV_NAME_RE`（`secrets/refs.py:43,63-66`）形态正好覆盖。**不扩展** `secrets:` 文法。
- 值缺失或为空 → `BackendUnavailable("MNEMOSEED_PG_DSN is unset; the server backend needs it")`。
- `_resolve_storage_paths`（`config.py:582-594`）只重写 `path`，`dsn_env` 原样透传——**必须有一个测试钉住**（否则将来有人顺手把 `dsn_env` 当路径重绑，就会把一个 env **名字**写成路径）。
- **模板按后端生成**：`_backend_config_toml(backend)` 以 `default_config_toml()` 为基，**只改** `preset` 行、`[storage.graph.instances.isolated].driver`（改成该族的合法 driver）、server 的三层 `dsn_env`。**禁止**追加 `_SETUP_MODE_BLOCK` 那种「追加块」形态（F-4 的现场）。写后立刻 `load_config()` 回读 + `check_backend_purity()` 复验（不信任自己刚写的东西）。

### 4.4 静默回退的两条通道必须被堵死

1. **F-3 的 `STORAGE_MODE`**：**两个变体，owner 在 start 时点名**（片的 SG-1）。v2 把 (a) 写成既成事实，于是 owner 若选 (b)，B-12 就**不可满足**——这是 I-3 的判决，本轮改为先裁后做。
   - **(a) 文件优先 + WARN**（本席推荐）：`STORAGE_MODE` 只在**配置文件不存在时**生效（「还没有 config.toml 的一次性引导」）；存在且不同 → 一行
     `STORAGE_MODE=<v> ignored: config.toml is the single source of truth (preset=<file value>)`。**这是唯一真正堵死 F-3 的变体**。
   - **(b) env 生效但 WARN**（保守，零行为变更）：优先级原样（`config.py:604-608`），只加一行 WARN + `doctor` 打 `backend from STORAGE_MODE (file says X)`。**「静默」被消除，「回退」没有**——本稿对 F-3 的 claim 措辞必须随之降级（只改措辞，不改片能否收口）。
   - **两条 bar 各自可翻红，同一时刻只跑选中的那一条**：**B-12a** = (a) 那一支（文件优先 + WARN 恰好一条；文件不存在时 env 生效）；**B-12b** = (b) 那一支（`preset` 跟 env + WARN 恰好一条 + doctor 那行）。另一条记为「未实现，不是 bar」，**不得**在报告里写成通过。
   - **`tests/test_config.py:41-47` 的命运跟着变体走**：它今天钉的是「env 覆盖文件」。选 (a) ⇒ 该用例改为「无配置文件时才生效」（本批**唯一**允许被改语义的既有配置用例）；选 (b) ⇒ **原样不动**。
   - **与变体无关的那一半必须照做**：storage 动词的子进程**删除** `STORAGE_MODE`（§8.2.1 规则 5）——「调用者的 shell 影响搬家结果」这条通道在 (a)/(b) 下**都被堵死**，因此 B1 不依赖 SG-1。
   - **一条只在 (b) 下出现的副作用（写下来，免得被当成 bug）**：纯度按**解析后**的 preset 判（§4.1.2）。若 env 覆盖文件、文件是 `preset="custom"` 且带跨族 driver、env 说 `server`，则 `load_config` 会在**安装之外**因一条遗留 env 而 fail-closed ⇒ (b) 把一个「WARN」升级成「配置不可加载」的新失败面。这是 (a) 更优的机械理由，也是 SG-1 必须由 owner 点名的原因。
2. **F-4 的混合栈**：见 §4.1.2 + `doctor` 里同一个纯函数（**两处**同源；`factory.build_stores` 不是调用点）。

### 4.5 「一个安装一个后端」到底约束什么（v2 的机械定义）

- 约束的是 **`preset` 的取值语义**：一个**具名**后端必须给出三个后端层的**同族**驱动（`embed` 不是后端，§4.1.2 规则 3）。
- **不**约束进程内命名实例的数量：`graph.main` / `graph.isolated` 是**同一后端的两份数据**（D6），不是两个后端（§4.1.2 推论）。
- `custom` **允许**混合，但：
  - 它**永远不是**安装期产物（`init --backend` 不接受 `custom`）；
  - `doctor` 对它打一条恒定 WARN：`storage backend: mixed (preset=custom)`；
  - 混合栈**不参与** §10 的「两后端全量套件」与 pin 比对：头部 `comparability="mixed"`，比较器**只允许 mixed 与 mixed 且四层 driver 完全相同**的两个摘要相比（§6.5）。
  - 结论：混合栈**不被禁止**，但**不被支持**（不支持 = 不进任何 bar、不承诺、不修）。

### 4.6 选择的驱动不可用时：fail-closed 与可执行的消息（F-9 的闭合）

**原则：一条命令说清「你装的是什么、缺什么、下一步做什么」，退出码非零，绝不落回另一个后端。**

新增一个 typed 错误（`storage/ports.py`，与现有 6 个并列）：

```python
class BackendUnavailable(StorageError):
    """The selected backend cannot be reached, cannot be built, or is not published."""

    def __init__(self, backend: str, layer: str, driver: str, reason: str, hint: str) -> None: ...
```

- 是 `StorageError` 的子类（`cli.py:356-358`、`cli.py:720-722` 的既有捕获不必改写），但**携带结构化字段**，供 `doctor`、`/healthz`、日志打一行机器可读。

| 场景 | 产生点 | `reason` / `hint`（逐字，便于断言） |
|---|---|---|
| 驱动名未注册 | `registry.build` → `UnknownDriverError`（`registry.py:52-54`） | `reason="unknown driver '<name>'"` / `hint="available: …; check preset="` |
| **可选依赖未安装 / 驱动模块未发布**（I-6） | **懒加载点**（§5.7），不是 `registry.build` 的 `except` | `reason="driver module not importable: <mod>"` / `hint="pip install 'mnemoseed-local[server]'"`；**未发布**时为 `reason="driver module not published: <mod> (reserved contract; not in this release)"` / `hint="the server backend is a reserved contract in this release"` |
| 服务不可达 / 探测失败 | 驱动 `__init__` 里一次有界探测（`connect_timeout=5`） | `reason="cannot reach <host>:<port> (timeout 5s)"` / `hint="start Postgres and re-run 'mnemoseed-local doctor'"` |

- **`doctor` 必须收集后统一报告（I-5 / F-18）**：今天的 `except StorageError … return`（`cli.py:720-722`）会**丢掉后面的全部检查**，v1 却写成「其余检查照跑」。改为：
  1. 把 storage 检查放进一个 `try/except`，**记录**而不返回：`checks.append(("storage", False, str(exc)))`，并把 `stores` 置 `None`；
  2. 后续检查若**依赖** `stores`（unregistered profile ids、capability 报告、维护面）→ 各自 `if stores is None: checks.append((name, None, "skipped: storage unavailable"))`（**三态**：`None` 表示未跑，与 `False` 的「跑过且失败」严格区分，报告里两者不同渲染）；
  3. 末尾 `return _doctor_report(checks)` 一处。
- **`up`**：`cli.py:354-358` 的 `except StorageError` 分支打印 `error: storage backend unavailable: <reason>\n  <hint>` 并返回 1（**不启动**）。
- **绝不静默回退的机械证据**（§10 B-5）：把 `MNEMOSEED_PG_DSN` 指向一个关闭的端口 → 断言（a）退出码非零，（b）stderr 含 `storage backend unavailable`，（c）home 下**没有**新建任何 `chunks.lance`/`meta.db`。

## 5. 驱动契约（第 2 问：每个后端必须提供什么，才能让系统其余部分与后端无关）

### 5.1 派生的方式（不是清单，是推导）

契约是**三个既有权威源的并集**，任何一条都不许新编：

1. **行为契约**：99 个端口方法 × `tests/contract/*` 的一对一映射（`method_mapping.py:14-147,171-176`）。其中 `list_config_keys` 是 OD-7 新增的那一个（§0.4），其余 98 个与 v2 之前逐字相同。
2. **启动闸**：`DEGRADATION_TABLE` 的 HARD 三条（`ports.py:858-877`）是**必须**；DEGRADE 七条各自带**已写好的行为文案**（`ports.py:879-923`），是**可选且已声明降级**。
3. **维护与评测的隐含需求**（472 / 470 / 471）：维护面是「驱动能力 + 鸭子探测」，不是端口方法；oracle 需要「同一份数据可证相等」+「读它不改变它」。

### 5.2 契约表（MUST / OPTIONAL）

**MUST（缺一条，该后端不得宣称受支持）**

| # | 必须项 | 判据（机械） | 证据来源 |
|---|---|---|---|
| M1 | 99 个端口方法的行为契约全绿 | `MNEMOSEED_TEST_BACKEND=<name> uv run pytest -q tests/contract` | `method_mapping.py:171-176` |
| M2 | `META_TRANSACTION` | `pool_add`/`advance_watermark`/`pool_drain`/`ingest_apply`/`create_owner` 的原子性 bar | `ports.py:860-865,1398-1462,1519-1530` |
| M3 | `GRAPH_VERSION_CHAIN` | `append_version`/`supersede_link`/`as_of`/`timeline`/`diff` bar | `ports.py:866-871,1331-1379` |
| M4 | `VECTOR_METADATA_FILTER` | `ChunkFilter` 全字段过滤 + profile 隔离 bar | `ports.py:872-877,110-140` |
| M5 | `profile_id` 强隔离（D5）**在存储层**生效 | 两个 profile 同名文本互不可见；`distinct_profile_ids` 只回已存 id | `ports.py:119-140,1228-1234` |
| M6 | 写入幂等 + 冲突携带 **+ 两条写入强制转换**（I-3，见 5.2.1） | 同一 `chunk_id` 重写不得清掉 `needs_reconcile`/计数/`rules`；`last_reinforced=None` 读回 `ingested_at` | `lancedb_embedded.py:169-179,672-681` |
| M7 | **条件项（N-1 更正）**：**若**声明 `VECTOR_SNAPSHOT`，则 `snapshot_read` 返回单一一致集；**未声明**时按 O3 降级，不构成 MUST | 声明了就跑一致性 bar；没声明则断言 WARN 文案逐字（§5.3 O3） | `ports.py:1181-1182,891-896` |
| M8 | 迁移是**前向且可重入**的 | `migrate` 幂等；版本号单调；未知高版本拒绝 | `ports.py:1685-1689` |
| M9 | 每条记录可被**枚举**到逻辑导出流（§6）里 | `storage export` 后摘要可复算；缺族即 `IncompleteCoverage` | §6.4 |
| M10 | 后端身份可报告（**机制见 5.2.2**） | `storage identity --json` 的 `backend`/`drivers`/`schema_version`/`engine_versions` 四字段非空 | §6.5.2 |

#### 5.2.1 M6 的两条写入强制转换（I-3：不写进来，忠实实现会在 D-5 上假红）

今天 lance 驱动的写路径有**两条不是 schema 显式声明的强制转换**，export 的模型派生会把它们暴露成「跨后端不等」：

| 转换 | 今天的行为 | 一个**忠实**的第二驱动会怎样 | v2 处置 |
|---|---|---|---|
| `last_reinforced`：`None` → `ingested_at` | `_to_row` 写 `chunk.last_reinforced if not None else chunk.ingested_at`（`lancedb_embedded.py:679-681`）；读回是 float（`:739`） | 存 NULL、读回 `None` ⇒ 摘要 `null` vs `1754...` ⇒ **D-5 假红** | **提升为端口要求**：`upsert_chunk`/`upsert_chunks` 必须把 `None` 物化为 `ingested_at`（同一时刻的同一个值），`get_chunk` 必须返回该 float。新契约测试 `test_write_path_normalizes_last_reinforced`，**两条驱动都要过** |
| `score`：三个分量 → `0.0` | `_to_row` 写 `{"emotion":0,"novelty":0,"causal":0,"total":chunk.score}`（`:672-677`），读回只取 `total`（`:740`） | 若第二驱动把三分量存成真值并**原样返回**…… | **不构成端口数据**：`ChunkStamp.score` 是标量（`stamp.py`），三分量是驱动的写期派生、**不在模型上**。规约：**导出只读模型**（§6.2 第 5 条 + D-1），因此三分量无论如何都进不了流；`score` 标量必须精确往返。**理由归属**：它不是「不可比的实现自由」，而是「模型之外的列」——与 F-19 同类，按 §6.6 的 `EXCLUDED_FIELDS` 之外条目处理：**不排除、不需要**，因为它不是模型字段 |

> 纪律：**两条都要么成为端口要求，要么有一个「它不在模型上」的归属理由**。v1 两条都没写，于是「忠实实现」与「今天的实现」在摘要上必然分叉——那是设计缺陷，不是驱动缺陷。

#### 5.2.2 M10 的机制（N-2：v1 只写了要求，没写机制）

`storage identity` **不新增端口方法**，它是**两层拼出来的纯函数**：

```python
@dataclass(frozen=True)
class BackendIdentity:
    preset: str  # config.preset  ("embedded" | "server" | "custom")
    comparability: str  # "pure" | "mixed"   (§6.5)
    drivers: dict[str, dict[str, str]]  # layer -> {instance -> driver}  (config.layer_instances)
    schema_version: int  # stores.meta.schema_version()  (端口已有)
    engine_versions: dict[str, str]  # per layer; "<unreported>" when the driver doesn't say
```

- `preset` / `drivers` 来自 **`Config`**（`layer_instances(kind)`，`config.py:494-532`）——纯数据，不需要连库，因此 `doctor` 能在 `build_stores` **之前**打印它。
- `schema_version` 来自**已构建的** `stores.meta.schema_version()`（`ports.py:1685-1686`）。
- `engine_versions` 来自**每个实例的一个可选鸭子方法** `engine_version() -> str | None`（**与 472 的维护面同一种形态**：不进 Protocol、不新增 `Capability`、缺了就报 `None`）。理由见 5.4 的同一纪律：**给驱动加静态字段会让 `DriverInfo`（`ports.py:775-782`，只有 name/capabilities/description）变成版本登记表**，而版本是**运行期**事实（`SELECT version()` / `sqlite3.sqlite_version`），静态字段必然过时。
- **bar（B-10b）**：`identity(built_stores, config) == identity_from_config_only(config)` 的 `preset`/`drivers`/`comparability` 三项必须相等（防止有人「顺手」从 `Stores.instances` 反推 driver 名，那会在 `custom` 下与文件不符）。

### 5.3 可选能力表（OPTIONAL）

| # | 可选能力 | 缺失时发生什么（一字不改地沿用既有文案） | 证据 |
|---|---|---|---|
| O1 | `VECTOR_HYBRID_SEARCH` | 「hybrid retrieval degrades to dense-only, retrieval quality warning」 | `ports.py:885-890` |
| O2 | `EMBED_SPARSE_OUTPUT` | 「no sparse vectors produced; retrieval degrades to dense-only with a quality warning」 | `ports.py:879-884` |
| O3 | `VECTOR_SNAPSHOT` | 「dream snapshot degrades to turn-range logical isolation, isolation strength warning」 | `ports.py:891-896` |
| O4 | `GRAPH_COOCCURRENCE_EDGES` | 「rerank drops the epsilon co-occurrence term」 | `ports.py:897-902` |
| O5 | `GRAPH_EDGE_LIST` | 「console graph degrades to per-node edge fetching via traverse()」**+（v2）`edges` 族无枚举读者 ⇒ 该后端不进 `edges` 族的覆盖率**（族名以 §6.4 为准，全文只有 `edges` 这一个名字） | `ports.py:903-911`；§6.4 |
| O6 | `META_CONCURRENT_READERS` | 「console reads serialize on a single reader」 | `ports.py:912-917` |
| O7 | `EMBED_BATCH` | 「embedding runs one text at a time」 | `ports.py:918-923` |
| O8 | **维护面**（§5.4） | `maintenance: unavailable`（**端点是 501**，状态面显式，绝不假装 done） | 472 的 `W3.5` |
| O9 | **稀疏向量可读**（`vector.sparse_read`） | 摘要头 `capabilities` 不含 `vector.sparse_read`（§6.5.3），**不接受**与含它的摘要比较 | 本稿新增；理由：`get_dense` 只投影 `vector_dense`（`ports.py:1219-1226`） |

**明确「不是可选」的三条**：

- **O8 不产生「没有维护就能一直跑」的假象**：`maintenance: unavailable` 时，`doctor` 的打分与 `/maintenance/status` 都必须说 `unavailable`，**不许**报 `already_compact`（后者是「有维护能力并已判定无需维护」的结论）。
- **O9 的存在是因为端口读不出稀疏向量**。
- **不可迁移字段表**（F-7/F-8 的落点，必须显式而不得沉默）：`hit_count`、`last_hit_at`、`updated_at`（graph）与 `config.updated_at` 共四项**没有绝对写入接缝**，因此 (a) 它们**不**进逻辑摘要（§6.6），(b) `storage import` 后它们的值**重新开始**，(c) `doctor` 与 `storage import` 的完成输出必须打印一行 `regenerated: hit_count, last_hit_at, updated_at, config.updated_at`。运营后果写进产品承诺（§9.3）：控制台 Detail 的「使用次数」在迁移后归零。

### 5.4 维护面作为「能力」而非方法（472 的裁定 + 后端的诚实回答）

每个后端必须提供**一个**只读描述（不是方法族）：

```python
@dataclass(frozen=True)
class MaintenanceProfile:
    supported: bool  # 有没有任何回收动作
    actions: tuple[str, ...]  # ("compact","reclaim") | ("vacuum","reindex")
    unit: str  # "fragments+versions" | "dead_tuples+index_bloat"
    state: dict[str, int | str | None]  # 现在能读到什么（可空）
    unavailable_reason: str | None  # supported=False 时必填
```

| 后端 | `supported`（首发） | `actions` | `state` 从哪来 |
|---|---|---|---|
| `embedded`（lance） | True | `compact`, `reclaim` | 472 的 `fragments()`/`version_files()` |
| `embedded_sqlite` | True | `vacuum`, `compact`（`VACUUM` 只回收不重写语义） | `page_count`/`freelist_count` |
| `server` | **规格已定，首发 `supported=False`**（驱动未发布） | `vacuum`, `reindex`, `analyze` | `pg_stat_user_tables`（`n_dead_tup`/`last_autovacuum`）+ 索引大小 |
| `reference`（测试驱动，I-7） | False | — | `unavailable_reason="reference driver has no maintenance"` |

- **`unit` 的意义**：lance 的「碎片」与 pgvector 的「死元组」**不是同一个量**，跨后端比较它们的行为都是错的。写成字符串，是为了让这类陈述永远带单位。
- **拒绝必须可见**（472 的 I-9 纪律）：不支持时 `supported=False` + `unavailable_reason`；支持但被拒绝时沿用 472 的既有词汇（`refused_lease`/`too_soon`/`busy`/`stopped`），不得新造第二套。

### 5.5 契约里唯一「可能要加读接缝」的地方

**F-6 的闭合**：契约套件今天有 4 处后端私有接缝，其中 2 处是**测试写法**问题，2 处是**端口缺口**：

| 私有接缝 | 性质 | 处理 |
|---|---|---|
| `stack.vector._to_row` + `_table.merge_insert` + `_lance_escape`（`_support.py:190-194,197-200`） | 测试写法 | 改为只走端口（`upsert_chunk` 已能携带 `turn_start/turn_end`，`lancedb_embedded.py:646-647`） |
| `stack.meta._conn` + `?` 占位符（`_support.py:203-206`） | 测试写法 **+ 3 条无端口等价的断言** | 见 §5.6（**不是简单删除**） |
| **`hit_count`/`last_hit_at` 读不出** | **端口缺口** | 见下（OD-4） |
| **稀疏向量读不出** | **端口缺口** | 记为可选能力 O9；**本稿不要求**新增端口方法 |

**唯一可能新增（可选能力，非 Protocol 方法）**：`chunk_state(chunk_ids) -> dict[str, dict[str, Any]]`，返回 `{hit_count, last_hit_at, reinforce_count, needs_reconcile}`。

- **为什么它不是 Protocol 方法**：`method_mapping.py` 的覆盖检查会在「端口方法没有契约测试」时硬失败，加一个 Protocol 方法 = 加一条必须写的契约测试 + 改 `EXPECTED_METHOD_COUNTS`（VectorStore 16 → 17）。**本稿不做**，列为 **OD-4**。**唯一例外是 OD-7 已裁的 `list_config_keys()`**——它把这套代价照价付清：`MetaStore` 51→52 + 1 条契约测试（§0.4）。
- **注意（v2 更正）**：`ChunkStamp` **没有** `hit_count`/`last_hit_at`/`reinforce_count` 三个字段（`stamp.py` 的 `ChunkStamp` 字段表本轮逐个点算），因此它们既不是模型字段、也不可能出现在导出流里。v1 把它们写成「`chunk_state` 族里的排除字段」是把**列**当成了**模型字段**——这正是 B-3 的第三项。

### 5.6 契约套件去接缝的三条断言去哪儿（I-2）

`raw_meta_row`（`_support.py:203-206`）支撑三条**端口无法表达**的断言：

| 断言 | 证据 | 端口有等价吗 |
|---|---|---|
| `token_hash` 落地且 != 明文 | `test_contract_meta.py:263-266` | **没有**：端口只能 `authenticate_token(secret)`，它同时被「正确实现」与「明文存储 + 明文比较」满足 |
| `tokens.revoked` 列被写 1 | `test_contract_meta.py:190` | **弱等价**：`authenticate_token` 返回 `None` 既可来自 revoke 也可来自删除/过期 |
| `delete_profile` 的 FK cascade 让 token 行消失 | `test_contract_meta.py:144` | **弱等价**：`authenticate_token` 返回 `None` 也可来自「只是 revoke 了」 |

**v2 的处置（必须写进片文档与本文件的 as-is 边界）**：

1. **端口套件故意丢掉这三条**：`tests/contract` 只保留弱等价版本（`delete_profile` 后 `authenticate_token` 为 `None`；`revoke_token` 后为 `None`），并在此处明写「**这是能力损失，不是等价替换**」。
2. **三条强断言搬到一个后端专属测试文件**：`tests/contract/test_sqlite_storage_invariants.py`（**新增 allowlist 条目**，只跑 `sqlite_meta`）。它仍是契约套件的一部分（同一目录、同一 fixture 名），但**不属于「换后端仍全绿」的集合**——因为「行消失」「列被写」是 **sqlite 实现的**性质。
3. **必须有一条 bar 防止它被顺手删**：B-7b 断言该文件的三个用例**存在且通过**（`pytest --collect-only` 计数 + 一条 `assert "test_token_hash_persisted_as_digest" in names`），并断言 `tests/contract` 里**不再**出现 `raw_meta_row`。

> 一句话：**「去掉私有接缝」不等于「删掉断言」。** 端口套件诚实地变小，专属文件诚实地接住，两边都留证据。

### 5.7 可选驱动的注册机制（I-6：`ImportError` 不在 `registry.build` 里）

今天的注册是**包 import 副作用**（`drivers/__init__.py:4-10` 逐个 import 五个模块）。若把 `pg_pgvector` 加进那一行，**缺 `psycopg` 时会在 `import mnemoseed_local.storage.drivers` 处抛 `ImportError`**——那是**包导入期**，早于 `registry.build`，因此 v1 设计的「构造期 `ImportError` → `BackendUnavailable`」分支**永远不会被执行**（`registry.py:55-58` 只能看到构造期的异常，看不到 import 期的崩溃）。

**v2 的机制（两选一，本稿推荐 A）**：

| 方案 | 做法 | 赢 | 成本 | 判定 |
|---|---|---|---|---|
| **A 懒加载表** | `drivers/__init__.py` **不** import `pg_*`；`registry.py` 增加一张 `_LAZY_MODULES: dict[str, str]`（driver 名 → 模块路径）与一个 `_load_lazy(name)`；`build()` 在 `self._drivers.get(name) is None` 时先 `_load_lazy`，`ImportError` → `BackendUnavailable(reason="driver module not importable: …")` | 缺依赖只在**用到时**失败；`import` 干净；`drivers/__init__.py` 不再是无条件 import 表 | `registry.py` 多 15 行；`registry.build` 多一次分支 | **推荐**（KISS：一张表 + 一个函数） |
| B 守卫 import + 桩 | `drivers/__init__.py` 里 `try: import pg_* except ImportError: 注册一个构造即抛的桩` | 注册表里总有名字（`names()` 好看） | **吞掉真实 ImportError**（例如 pgvector 内部缺符号），桩还会让 `doctor` 的「可用驱动」列表说谎 | 拒绝 |

- **首发（OD-2 = 契约预留）下 `_LAZY_MODULES` 是空的**：`pg_*` 三个名字**不在**表里，因此 `build("pg_pgvector")` → `UnknownDriverError`，而 §4.6 的「未发布」消息由 `preset=="server"` 的**预检**给出（`init`/`up` 在建栈前先判 `server` 且驱动未发布 → `BackendUnavailable(reason="driver module not published: …")`）。**两个名字都要有测试**：未发布（首发）与不可导入（OD-2 翻转后）。
- **bar 的变异必须真实（I-6）**：不是 `monkeypatch` 一个假的 `ImportError` 完事，而是**注册一个真实存在的测试模块**（`tests/support/fake_pg_driver.py`，模块顶部 `import a_module_that_does_not_exist`）进 `_LAZY_MODULES`，然后 `preset=server` → 断言 `BackendUnavailable` 且 `reason` 含 `not importable`、退出码 1、home 下无内嵌库文件。**RED 变异**：在 `_load_lazy` 里 `except ImportError: return None` 并落回 embedded → ③ 出现 `chunks.lance` → RED。

## 6. 回归契约（第 3 问：pin 不许是某一个后端的文件布局）

### 6.1 三个 pin，各管各的（先分类，再定义）

今天的混乱来自**一个函数同时干三件事**：`corpus_digest`（`manifest.py:51-63`）既是「副本还原是否逐字节一致」的证据，又被当成「数据是不是同一份」的证据，又被 470 当成「语义是否漂移」的证据。

| pin | 回答的问题 | 后端可换？ | 本稿处置 |
|---|---|---|---|
| **P1 `directory_digest`** | 「这份 work 副本是否**逐字节**还原成 pristine？」 | **不可换**（它就是字节） | **保留原义，缩小适用范围**：只允许在同一后端的 pristine↔work 之间用（`cli.py:169,173`）。**禁止**用它做跨后端或跨版本的数据同一性断言 |
| **P2 `logical_export_digest_v1`** | 「这两份库是不是**同一份逻辑数据**？」 | **可换**（这就是它的目的） | **新增，本稿的中心交付物**（§6.2-§6.4、§6.7） |
| **P3 `backend_identity`** | 「这份摘要是**在哪个后端上**算出来的？」 | — | **新增**，与 P2 一起写进同一个头（§6.5） |

> **P1 是「还原」的证据，P2 是「相同」的证据，P3 是「可比」的前提。** 混用三者是 F-1/F-2 的根因。

**基线资格（v3 新增，I-5）**：被用作 **golden baseline** 的后端**必须**声明 `VECTOR_SNAPSHOT`；**未声明 ⇒ 拒绝当基线**（不是「降级当基线」）。理由：O3 的降级文案（`ports.py:891-896`）是**召回面**的宽容（一个 dream 覆盖窗口内的一致性），基线要的是**可重放的时点读**——两件事。证据：`backend-compare-20261202/D/report.md:211-224`（Chroma 1.5.9 OSS：`collection.version` 不存在、`fork` 抛 `NotImplementedError: … not implemented for Local Chroma`、docstring 明写 *"This only works for Hosted Chroma for now."*）、`:306,318` 的对照表把 versioned read 列为 `none`。⇒ 一个「跑得比谁都快」的后端可以当**候选默认**，但**不得**当**基准**。

### 6.2 P2 的定义（**唯一**的定义，逐字可执行）

**定义**：`logical_export_digest_v1 = sha256( 头行 + 每个族的分块标记行 + 每个族的每一行规范序列化 )`，其中：

1. **流的形态**：JSONL（UTF-8，`\n` 结尾，每行一个 JSON 对象，**键按字典序**，`ensure_ascii=False`，`separators=(",",":")`，**`allow_nan=False`**（N-3 的落点：`NaN`/`Infinity` 会让行不是合法 JSON，也让两个后端的 `float4` 边界差异以「非可比」形态藏起来；非有限值 → `InvalidExport(family, record_key, field)`，typed，不是丢弃）——沿用仓内既有规范序列化口径（`ports.py:1042`、`lancedb_embedded.py:690-691`）并补上 `allow_nan=False`。
2. **第一行必须是头**（§6.5），字段名固定。
3. **其后按族分块**，块顺序**固定**（不是实现自由）：`FAMILIES` 的声明顺序（§6.4 表自上而下）。每块第一行是 `{"family": "<name>", "count": N}`；`count` 必须等于该块后续行数（**行内自校验**，读流的人不必先信头）。
4. **每族内部的排序键固定**（**插入序不参与**），见 §6.4 表的「排序键」列；求和比较时按 UTF-8 字节序。
5. **每个记录的字段集**：由**模型字段**派生，不由后端列派生。断言 `set(record) == set(model_fields) - EXCLUDED_FIELDS[family]`（§6.7 D-1）。**导出函数禁止手写字段名列表**：字段集由 `model_fields` 反射生成，`EXCLUDED_FIELDS` 只是减法。
6. **浮点数**：`repr(float)` 的最短往返形式（`json.dumps` 默认即此）。**禁止**截断小数位。但**必须**在头里记 `vector_precision`（`float32`/`float64`），并对**稠密向量**按该精度量化后再序列化（pgvector 与 lancedb 都是 float4；量化到 float32 是**唯一**能让两边真正可比的做法）。**这是本设计里唯一允许的「有损」，并写在头里。**
7. **文本字段**（`text`、`props`、`cues`、`provenance`）：**逐字节**。禁止 strip / 禁止上限 / 禁止规范化。
8. **嵌套列表的次序必须被钉住（N-7 的第三项）**：`provenance.history` 是 `list[ProvenanceEvent]`（`at/action/actor/detail`），**排序键 = `(at, action, actor, canonical_json(detail))`**——这是**内容全序**：任何两个键完全相等的元素逐字节相同，因此次序无意义；任何两个键不同的元素次序被唯一确定。**禁止**用「驱动返回的顺序」——那是后端自由，会让忠实实现在 D-5 上假红。
   `cues.entities` / `cues.tools_used` / `rules`（`list[dict]`）：**保持模型里的顺序**（它们是**写入时的**语义顺序，不是可排序集合），并在 D-5 的夹具里包含「同一集合两种写入顺序 ⇒ 各自往返相等、且**不**互相比较」的用例——**不许**用排序把它掩盖过去。

### 6.3 F-2 的闭合：语义面从「文件」改成「端口记录」

| 470 增补的说法 | 本稿的说法 |
|---|---|
| 「对 `meta.db`、`chunks.lance/data/*.lance` 写入一次 ⇒ digest 必变」（`470-addendum:432`） | 「对某个**族**的某个**字段**写入一次 ⇒ digest 必变」（§6.7 D-2，逐字段参数化） |
| `run_write_patterns` 冻结一等「daemon 会写的文件」（`470-addendum:530`） | 不再需要：daemon 写的是**记录**；文件级副作用（WAL/shm/log/`latest_version_hint.json`）**天然不进流** |
| 排除集 E1-E6 是「记账文件」 | 排除集是「**字段**」与「**族**」两张表（§6.6），且必须逐条给出理由 |

**净效果**：470 增补里最贵的那两件冻结物（`exclusion_set` 与 `run_write_patterns`，连带 S1c-2）在本稿下**消失**——不是被删掉，是被更简单的东西替换：文件不参与，就没有文件要排除；字段参与，就把字段逐个证明。

### 6.4 族表（B-4：由 `_migrations.py` 反推，不是凭印象列）

**推导方法（可复算）**：`tables = {op.name for m in MIGRATIONS for op in m.ops if isinstance(op, CreateTable)}` → **21 张**（`:223,255,273,288,298,313,326,337,349,400,417,444,519,569,651,720,749,819,840,866,879`），另有机制自有表 `schema_version`（`:162-167`，**不属于任何族**，见 §6.6）。每张表要么落进 `FAMILIES`，要么落进 `EXCLUDED_TABLES`，**没有第三种可能**（bar B-4a）。

**`FAMILIES`（15 个；13 个落 SQL 表 + 2 个落向量库）**

| # | 族 | 物理表 | 枚举读者（**只用端口**；`join` = 组合） | 模型 | `EXCLUDED_FIELDS` | 排序键 |
|---|---|---|---|---|---|---|
| 1 | `profiles` | `profiles` | `list_profiles()` | `StoredProfile` | — | `profile_id` |
| 2 | `users` | `users` | `list_users()` | `StoredUser` | `password_hash` | `user_id` |
| 3 | `profile_score_pool` | `profile_score_pool` | `pool_states()`（dict 的键回填 `profile_id`）；**join**：键集合必须等于 `list_profiles()` 的 id 集合 | `PoolState` | `last_event_start`, `last_event_end` | `profile_id` |
| 4 | `audit_log` | `audit_log` | `audit_query(AuditFilter(), Page)` 分页拉满 | `AuditEntry` | — | `id` ASC（append 序） |
| 5 | `dream_runs` | `dream_runs` | `list_dream_runs(DreamRunFilter(), Page)` | `DreamRun` | — | `run_id` |
| 6 | `error_events` | `error_events` | **join**：`list_profiles()` × `query_error_events(ErrorEventFilter(profile_id), Page)` | `ErrorEvent` | — | `id` ASC |
| 7 | `consumption_events` | `consumption_events` | **join**：`list_profiles()` × `query_consumption_events(…)` | `ConsumptionEvent` | — | `id` ASC |
| 8 | `reconcile_nominations` | `reconcile_nominations` | **join**：`list_profiles()` × `query_reconciliation_nominations(profile_id, limit, cursor)` 游标拉满 | `ReconciliationNominationCarrier` | — | `nomination_id` |
| 9 | `reconciliation_attempts` | `reconciliation_attempts` | **join**：族 8 的每个 `(profile_id, nomination_id)` × `list_reconciliation_attempts(...)` | `AttemptReservation` | — | `(nomination_id, attempt_ordinal)` |
| 10 | `nodes` | `nodes` | **join**：`list_profiles()` × `list_nodes(NodeFilter(profile_id), Page)` | `GraphNode` | `hit_count`, `last_hit_at`, `updated_at` | `(node_id, version)` |
| 11 | `node_versions` | `node_versions` | **join**：族 10 的每个 `node_id` × `versions(node_id)` | `GraphNode` | 同上 + `read_conflict_id`（**见下注**） | `(node_id, version)` |
| 12 | `edges` | `edges` | **join**：`list_profiles()` × `list_edges(EdgeFilter(profile_id))` | `Edge` | — | `(src, dst, rel, profile_id)` |
| 13 | `chunks` | （向量库） | **join**：`list_profiles()` × `list_chunks(ChunkFilter(profile_id), Page)` | `ChunkStamp` | — | `chunk_id` |
| 14 | `chunks_vector` | （向量库 `vector_dense`） | **join**：族 13 的 id 集合 × `get_dense(ids)` | `list[float]` → `{"chunk_id","dense"}` | —（稀疏腿在 `capabilities` 里表达，O9） | `chunk_id` |
| 15 | `config` | `config` | `list_config_keys()` → 每个 key 的 `get_config(key)` 给出最新版本号 N → `get_config(key, v)` 逐 `v ∈ 1..N`（**join**：对每个 key 发出的版本集 == `{1..N}`；缺一个即 `IncompleteCoverage`） | `ConfigEntry` | `updated_at`, `scope` | `(key, version)` |

> **注（`node_versions.read_conflict_id`）**：`read_conflict_id` 是**读侧注释**（`schema/graph.py` 的 GraphNode：「raised reversibly by readers, never by capture or vote」）。它是**当前节点**的字段，落在 `nodes` 表；`node_versions` 的历史 payload 里没有它。因此：族 10 **保留** `read_conflict_id`（`set_read_conflict` 可写，可扰动，符合 D-2），族 11 **排除**它。这是 §6.6 里唯一一处「同名字段在不同族里一侧进一侧出」的条目，必须显式写出来，否则实现者会二选一。

> **注（`config` 的版本轴、导入序与 payload 次序）**：`set_config` **只追加**一行 `version = max(version)+1`（`sqlite_meta.py:611-621`），`rollback_config` 同形（`:623-637`），**端口与驱动**都没有 `UPDATE config` / `DELETE FROM config`（`sqlite_meta.py` 只有两处 `INSERT INTO config`）；但版本连续性**不是** schema 不变量——有测试绕过端口直接删行（`tests/test_configwrite_service.py:701`），所以它必须由 D-9 机械断言，不能当假设。由此三条：① `config` 是**只追加族**，不进 D-2（逐字段原地修改），由 **D-2b**（黄金行逐字节）钉住；② 版本号 1..N **可复原**——`import` 对每个 key 按 `version` 升序重放 `set_config` 到**空**目标库，`max+1` 语义即复现同一序列（这是 D-7 在 `config` 上的前提，也是 D-9 的 join 断言）；③ `value` 是任意 JSON：**对象键**按字典序（§6.2 第 1 条）、**数组保持写入序**（§6.2 第 8 条），禁止排序或去重。
> **残留缺口（不许靠排除掩盖）**：`scope` 是 v8 的保留可空列、模型**没有**这个字段、今天每行都是 `NULL`（`_migrations.py:479-487`）。将来若落 per-scope 设置，本族必须重开。

**`EXCLUDED_TABLES`（8 张；每条给**本体性**理由 + 后果）**

| # | 表 | 为什么没有族（**读者缺失，不是难比**） | 迁移后果（必须打印） |
|---|---|---|---|
| X-1 | `tokens` | **无枚举读者**：`issue_token` 返回一次性 secret、`authenticate_token(secret)` 需要 secret、`revoke_token(id)` 需要 id。模型 `Token` 也**没有** `token_hash` 字段（`ports.py:313-327`）——v1 声称的「tokens 摘要行」在今天的端口上**不可能存在** | **token 不迁移**：迁移后必须**重新签发**（`import` 打印 `tokens -> re-issue tokens after migration`，§8.5）。三条理由（OD-7 裁决，§0.4）：① 模型 `Token` **没有** `token_hash`（`ports.py:313-327`）；② 导出**凭据**与「secret 不出 home」矛盾——`config` 能导出恰恰因为它只存**引用/名字**（`configwrite/service.py:28`、`secrets/refs.py:3-10`）；③ 诚实的迁移是**重新签发**，不是搬半张凭据表。**没有任何 bar 断言凭据往返。** |
| X-2 | `score_pool` | **死数据**：v3 起被 `profile_score_pool` 取代，端口**零读写**（`_migrations.py:396-399`；F-19） | 无（旧安装的单例行留在旧库里） |
| X-3 | `dream_token_ledger` | **无枚举读者**：`token_usage(profile_id, year_month)` 是点读，月份域无界（`ports.py:1681-1683`） | **月度计量归零**：迁移当月的 token 计数从 0 开始（`import` 打印 `not carried: dream_token_ledger`） |
| X-4 | `ingest_events` | **无全量枚举读者**：`ingest_pending()` 只回「已见未应用」，`ingest_seen()` 点读（`ports.py:1433-1447`）；表本身还会被 `ingest_prune` 裁剪 | **传输队列不迁移**：由 §8.1 的「静默前置」保证搬家时队列为空 |
| X-5 | `ingest_watermarks` | **无流枚举读者**：`ingest_watermarks(IngestStream)` 需要一个 `(profile, session, rollout)` 三元组，而**没有任何读者能列出全部流**（已 drain 的流没有任何行可发现） | **水位重置**：目标库从 `-1` 开始；由 §8.1 的静默前置 + `import` 打印 `not carried: ingest_watermarks` 兜底 |
| X-6 | `reconciliation_receipts` | **无枚举读者**：只有 `get_reconciliation_receipt(application_id)`（需要 id）与 `count_reconciliation_receipts()`（只有计数）（`ports.py:1310-1326`） | **回执不可复原**：只保留计数。`import` 打印 `not carried: reconciliation_receipts (count only)` |
| X-7 | `reconciliation_audit_outbox` | **只读得到「未投递」**：`pending_reconciliation_audits()` 回尾部，`mark_reconciliation_audit_delivered` 之后该行**再也读不到**（`ports.py:1316-1323`） | **已投递的 outbox 行不迁移**；由静默前置保证未投递为空 |
| X-8 | `ingest_applied` | **v1 完全遗漏的持久表**；与 X-4 同因：`ingest_seen()` 点读、`ingest_pending()` 只回未应用 | 同 X-4/X-5 |

- **`EXCLUDED_TABLES` 让导出诚实地变小**：v1 声称 21 个族，实际只能覆盖 19 张表（且其中 3 个族根本没有读者）。v2（折入 OD-7 后）的 15 个族覆盖 **13 张 SQL 表 + 两个向量面**，8 张表显式排除。这不是退步，是把「假装覆盖」换成「覆盖 + 排除清单」。
- **每一条排除都必须进 head 的 `excluded` 字段**，并且 `storage import` 结束时**逐条打印**（§8.5）。**不许**在摘要里静默地少一族。

#### 6.4.1 覆盖率 vs schema（B-4 的第二条 bar，机械推导）

```python
TABLES = {op.name for m in MIGRATIONS for op in m.ops if isinstance(op, CreateTable)}  # 21
assert {f.table for f in FAMILIES if f.table} | set(EXCLUDED_TABLES) == TABLES  # 全覆盖
assert {f.table for f in FAMILIES if f.table}.isdisjoint(EXCLUDED_TABLES)  # 不重叠
assert SCHEMA_VERSION_TABLE not in TABLES  # 机制表不在候选集
```

**族 13/14 的 `table` 必须是假值**（`""`，**不是** `vector_dense`）：它们落在向量库里，而 `TABLES` 只装 `CreateTable` 的 21 张 **SQL** 表。若把 `vector_dense` 写成族 14 的 `table`，`if f.table` 这个过滤就失效 ⇒ 第一个断言变成 22 vs 21 ⇒ B-16 假红。**规格**：`Family.table: str`，两个向量族填 `""`；物理列名另存 `Family.vector_column`（只有 `chunks_vector` 用 `"vector_dense"`）。

**RED 变异**：从 `EXCLUDED_TABLES` 删掉 `reconciliation_receipts` 而不加族 → 第一个断言 RED；把 `score_pool` 同时加进一个族和排除表 → 第二个断言 RED；**把 `config` 从 `FAMILIES` 删掉、又不把它写回 `EXCLUDED_TABLES` → 第一个断言 RED**（OD-7 转正后这条变异必须仍可执行：`config` 一旦被静默丢出导出，集合等式立刻破）。**这条 bar 不可能靠「看起来对」通过**，它是集合等式。

### 6.5 P3 头（每条摘要都必须能被解释）+ 比较器（B-5：规则只写一次）

#### 6.5.1 头行（固定字段，缺一即 `InvalidExport`）

```json
{"format":"mnemoseed-export","format_version":1,"digests_algorithm":"logical_export_digest_v1",
 "comparability":"pure",
 "backend":"server","preset":"server",
 "drivers":{"vector":{"main":"pg_pgvector"},"graph":{"main":"pg_graph","isolated":"pg_graph"},
            "meta":{"main":"pg_meta"},"embed":{"main":"bge_m3_onnx"}},
 "schema_version":15,
 "engine_versions":{"vector":"pgvector/0.8.7","graph":"postgres/17.2","meta":"postgres/17.2","embed":"bge_m3_onnx"},
 "vector_precision":"float32",
 "coverage":["profiles","users","profile_score_pool","audit_log","dream_runs","error_events",
             "consumption_events","reconcile_nominations","reconciliation_attempts",
             "nodes","node_versions","edges","chunks","chunks_vector","config"],
 "capabilities":["vector.metadata_filter","meta.transaction","graph.version_chain","graph.edge_list"],
 "corpus_identity":{"kind":"database","cluster":"h:5432","database":"mnemo","extversion":"0.8.7"},
 "embedder_model_version":"bge_m3_onnx@<16hex>","code_revision":"<sha or unknown>",
 "created_at_utc":"<iso8601>","counts":{"profiles":3,"chunks":21894,"...":0},
 "excluded_fields":{"users":["password_hash"],"config":["updated_at"],"nodes":["hit_count","last_hit_at","updated_at"],"...":[]},
 "excluded_tables":["tokens","score_pool","dream_token_ledger","ingest_events",
                    "ingest_watermarks","reconciliation_receipts","reconciliation_audit_outbox","ingest_applied"]}
```

- **`comparability`（B-5 的核心）**：`"pure"`（`preset != "custom"` 或虽 `custom` 但三后端层同族）或 `"mixed"`（`custom` 且跨族）。它由 §4.1.2 的**同一个**族函数算出（`PRESET_FAMILY`/`driver_family`），**不许**另写一个判断。
- **`excluded_fields` / `excluded_tables`**：由模块常量 `EXCLUDED_FIELDS`/`EXCLUDED_TABLES` 反射生成（**一个常量，两处引用**：导出器与 D-1 测试）。
- **`coverage` 与 `capabilities` 是两个词表（N-5 的更正）**：`coverage` **只**装族名（能否读取这一族），`capabilities` **只**装 `Capability` 的 `.value` 加上 O9 的 `vector.sparse_read` 这类**读能力**。v1 把 `sparse` 混进 `coverage`，导致「覆盖差异」与「能力差异」无法区分，也让 D-6 的 `IncomparableDigests` 触发得没有解释力。
- **`engine_versions` 是 per-layer（N-4 的更正）**：v1 写成 `{"app":…, "vector_engine":"<extversion>/<server_version>"}`——那是**只有 Postgres 才有**的形状，内嵌后端会被迫填 `n/a/n/a`。改为按层一个字符串，统一词表 `"<engine>/<version>"` 或 `"unreported"`，**且 `"unreported"` 不参与比较**（见 6.5.2）。
- **`corpus_identity` 有两种形态（后端决定）**：`{"kind":"home","path","config_sha256"}`（内嵌）或 `{"kind":"database","cluster","database","extversion"}`（server）。**它进头不进摘要体**——同一份数据换个库名不该让摘要变，但读者必须知道数据住在哪。
- **`embedder_model_version` 的来源必须说清（I-9 / F-16）**：**导出器问已构建的 embedder**，不查任何按 preset 键的表。机制：`stores.embed.info.name` + 一个**可选鸭子方法** `artifact_digest() -> str | None`（与 §5.4 的 `MaintenanceProfile`、§5.2.2 的 `engine_version()` 同一种形态：不进 Protocol、不新增 `Capability`）。`bge_m3_onnx` 实现它（对 `_model_file`/`_tokenizer_file`/`_sparse_file` 逐文件 sha256 串联，`cli.py:310` 已经点算了这三个路径），`synthetic_embedder` 返回一个常量。**返回 `None` ⇒ 头里写 `"<name>@unreported"`，且比较器对任何含 `unreported` 的字段一律 `IncomparableDigests`**（fail-closed）。
  **`manifest.py:66-82` 的 `_EMBED_BY_PRESET` 不参与本设计**：它在 denylist 里（不改），它只认得 `embedded`，且它的存在正是「按 preset 猜 embedder」的例子。两者**刻意分叉**，必须在 as-is 边界文档里写一行。

#### 6.5.2 比较器：规则**在这里写一次**，别处只引用

```python
PRECONDITIONS = (
    "format",
    "format_version",
    "digests_algorithm",
    "vector_precision",
    "coverage",
    "capabilities",
    "excluded_fields",
    "excluded_tables",
    "embedder_model_version",
    "schema_version",
)


def compare(a: Header, b: Header) -> str:  # -> "equal" | "different"；否则抛 IncomparableDigests
    for field in PRECONDITIONS:
        if a[field] != b[field]:
            raise IncomparableDigests(field, a[field], b[field])
    # comparability: pure-vs-pure comparable; mixed only against mixed with identical drivers
    if a.comparability != b.comparability:
        raise IncomparableDigests("comparability", a.comparability, b.comparability)
    if a.comparability == "mixed" and a.drivers != b.drivers:
        raise IncomparableDigests("drivers", a.drivers, b.drivers)
    return "equal" if a.digest == b.digest else "different"
```

**规则（只此一遍）**：

1. **pure 只能与 pure 比**；**mixed 只能与 mixed 比，且四层 drivers 映射必须逐项相同**。混比 → `IncomparableDigests`。**混合栈永远不被报成「可比」**——这是 B-5 的整条意义。
2. `backend`、`preset`、`corpus_identity`、`engine_versions`、`counts`、`created_at_utc`、`code_revision`、`digest` **可以不同**（`counts` 的差异必须与 `digest` 的差异一致，否则是导出的 bug，另有一条断言）。
3. 任一前置条件不等 → `IncomparableDigests`（typed，**不是** mismatch，**不是** PASS）。**「不可比」与「不相等」是两件事**，任何把它们合并的实现都会让覆盖率差异伪装成数据差异。
4. 含 `unreported` 的 `embedder_model_version`/`engine_versions` → `IncomparableDigests`（`unreported` 只用于**单份**摘要的可读性，不用于比较）。

### 6.6 排除集：**字段表**与**表表**分开（B-3 第三项的落点）

```python
#: family -> fields dropped from the model-derived record (each with a reason in this section)
EXCLUDED_FIELDS: dict[str, frozenset[str]] = {
    "users": {"password_hash"},
    "config": {"updated_at"},
    "profile_score_pool": {"last_event_start", "last_event_end"},
    "nodes": {"hit_count", "last_hit_at", "updated_at"},
    "node_versions": {"hit_count", "last_hit_at", "updated_at", "read_conflict_id"},
}

#: tables that carry no family at all (§6.4 X-1..X-8)
EXCLUDED_TABLES: tuple[str, ...] = (
    "tokens",
    "score_pool",
    "dream_token_ledger",
    "ingest_events",
    "ingest_watermarks",
    "reconciliation_receipts",
    "reconciliation_audit_outbox",
    "ingest_applied",
)
```

| 被排除的**字段** | 理由（必须是本体性理由） | 证据 |
|---|---|---|
| `hit_count`、`last_hit_at`（`nodes`/`node_versions`） | **没有绝对写入接缝**：`set_flags`/`batch_update_weights` 都不写这两列；它们只能由读取侧 `+=` | §5.2、`ports.py:1193-1214`；`schema/graph.py`（GraphNode 的「usage counters」段） |
| `updated_at`（`nodes`/`node_versions`） | 它是**触碰时刻**：`invalidate` 把它写成「现在」而非历史时刻（F-8） | `sqlite_graph.py:1198-1201` |
| `read_conflict_id`（仅 `node_versions`） | 读侧可逆注释，只存在于当前节点（见 §6.4 注） | `schema/graph.py` 的 GraphNode 段 |
| `password_hash`（`users`） | **凭据材料**：导出流是要落盘的制品，把口令摘要写进去等于**新造一份可离线爆破的副本**。仓规「never commit secrets」的同一条纪律 | `ports.py:306-310`；§14 |
| `last_event_start`/`last_event_end`（`profile_score_pool`） | **未被端口暴露的列**（`PoolState` 没有这两个字段），属于驱动的内部记账 | `_migrations.py:400-410` vs `ports.py:231-239` |
| `updated_at`（`config`） | **无绝对写入接缝**：`set_config`/`rollback_config` 只写 `iso8601_utc(time.time())`，端口没有「写入历史时刻」的入口 | `sqlite_meta.py:619,636` |
| ~~`scope`（`config`）~~ | **不进 `EXCLUDED_FIELDS`**：`ConfigEntry` 没有这个字段（`ports.py:737-740`），v8 只留列（`_migrations.py:479-487`）。写进排除集是**空减**（`model_fields - EXCLUDED_FIELDS` 本来就不含它，v2 的 NIT），它属于 §6.4 的**保留列注**，不属于排除集 | `_migrations.py:479-487` vs `ports.py:737-740` |

**`EXCLUDED_FIELDS` 的正当性必须可执行**（D-8）：每条排除都要有一个**会变红**的反证——例如把 `decay_weight` 也塞进 `nodes` 的排除集，它的 D-2 参数化用例立刻 RED。

**不许排除**（每条对应一条 D-* bar）：

- `text`（verbatim 红线）；`provenance.*`（provenance 不可变性）；`profile_id`（D5 隔离）；`chunk_id`/`node_id`/`version`/`valid_from`/`valid_to`（版本链身份）；`decay_weight`/`consolidated`/`needs_reconcile`（**可变但可复原**：`update_weights`/`mark_consolidated`/`update_chunk_state` 都能写）；`dense` 向量；`rules`；`cues.entities`；`score`；`last_reinforced`（M6 已把它变成端口要求）。

### 6.7 反空洞条款（**让实现者无法用空转满足它**）

| bar | 断言 | **必须 RED 的变异** |
|---|---|---|
| **D-1 字段完备性** | 对每族：`set(record_keys) == set(model_fields) - EXCLUDED_FIELDS[family]`；`EXCLUDED_FIELDS` 是**唯一**来源（导出器与测试同源） | 给 `ChunkStamp` 加一个字段（`monkeypatch` 子类）而不改导出 → D-1 RED。**防「导出函数悄悄漏列」**（今天 `_to_row`/`_to_stamp` 之间就有 `anima_id` 这种非对称字段，`lancedb_embedded.py:648`） |
| **D-2 逐字段敏感性**（**仅对可变族**） | 对每个非排除字段 × 每个**可原地修改**的族：改**一个**记录的**一个**字段 ⇒ 摘要必变（参数化，全集覆盖） | 摘要实现成只哈希 `chunk_id` → 除 id 外的用例全 RED |
| **D-2b 只追加族的黄金行相等**（取代 v1 D-2 的追加半边） | **一条融合夹具**：脚本化写入后 `export` 一次，其 JSONL **逐字节**等于 `docs/zh/eval/backend-golden/<family>.jsonl` 里的冻结黄金行（**全部族**，含只追加族） | 改动任一行任一字段/改排序键/改浮点格式（如 `float("%.6f" % x)`）→ 该族 RED。**这是唯一能钉住「排序 + 浮点格式化 + 只追加族」的机械 bar** |
| **D-3 插入序无关** | 同一份数据用两种插入序写入同一后端 ⇒ 摘要相等 | 排序键改成 `rowid`/插入序 → D-3 RED |
| **D-4 verbatim 逐字节** | 导出流里的 `text` 与源 `ChunkStamp.text` **字节相等**；含 `\r\n`、emoji、NUL 相邻字符时仍相等 | 导出 `text.strip()` 或 `text[:4096]` → RED |
| **D-5a 同后端确定性** | 同一脚本化场景在**同一后端**上跑两遍 ⇒ **字节相同**（pins 排序、浮点、`history` 全序） | 把 `provenance.history` 的次序改成驱动返回序 + 驱动内部用 set → RED |
| **D-5b 跨后端相等（首发即可跑）** | **内嵌 vs `reference` 测试驱动**：P2 相等，且仅 `backend`/`preset`/`corpus_identity`/`engine_versions` 不同 | 某驱动写 `cues.host` 时丢值 → RED |
| **D-5c 跨后端相等（Postgres，**首发不跑**）** | 内嵌 vs `server`：同上 | **未跑 ⇒ UNKNOWN，不是 PASS**（§7.8） |
| **D-6 覆盖率/能力闸** | 两份摘要 `coverage` 或 `capabilities` 或 `comparability` 不同 ⇒ `IncomparableDigests`；**不许**返回「不相等」 | 比较器忽略 `coverage` → 它会先报不相等，掩盖覆盖率差异 → RED |
| **D-7 无损往返** | `export(A) → import(B) → export(B)` ⇒ `digest(A) == digest(B)`，且 `counts` 全等 | `import` 用新 uuid 生成 id（`stamp.py` 的 `uuid4` 默认）→ RED |
| **D-8 排除集的正当性** | §6.6 每条排除都有可执行反证：把 `decay_weight` 加入 `EXCLUDED_FIELDS["chunks"]`（临时）⇒ 它的 D-2 用例必须 RED | 排除集实现成「难比就排除」→ 该反证 RED |
| **D-9 join 完整性（B-3 的核心，独立成条）** | **对每个 join 族**：`len(emitted) == expected`，其中 `expected` 由其驱动读者给出（`pool_states()` 的键集 == `list_profiles()` 的 id 集；`get_dense(ids)` 的键集 == ids 集；`versions(node_id)` 对每个当前节点非空；`query_*` 的分页拉满后 `total` 与累计行数相等；`config` 每个 key 发出的版本集 == `{1..get_config(key).version}`）。不满足 ⇒ `IncompleteCoverage(family, missing_ids[:5], expected, actual)` | **`get_dense` 返回 `{}`**（忠实实现里最容易发生的「静默省略」，`ports.py:1219-1226` 明写允许）→ D-9 RED。**这条是 v1 三处空转里的第一处，必须单独成条**；**`config` 只发每个 key 的最新版本 ⇒ 同一族 RED** |
| **D-10 不可比即拒** | 对 `unreported` 的 `embedder_model_version`：`compare` 必须抛 `IncomparableDigests` | 比较器把 `unreported == unreported` 当相等 → RED |

> 纪律：**D-1..D-10 全部是机械断言，没有一条依赖「我觉得」。**

### 6.8 与 470 的接口（re-freeze 的输入，不是本稿的权限）

- 470 identity 制品的 `digests_algorithm` 由 `semantic_digest_v1` 改为 `logical_export_digest_v1`，并**新增** `backend_identity`（= 头里的 `backend`+`preset`+`drivers`+`schema_version`+`engine_versions`+`comparability`）。
- 470 的 **S1a**（「整段 S0 序列前后 `GOLDEN_HOME` 的摘要逐字节相等」）在 `GOLDEN_HOME` 是内嵌后端时**语义不变**（文件没变 ⇒ 记录没变），但**判据换成 P2**；`GOLDEN_HOME` 若将来是 server 后端，S1a 的判据是**导出摘要**且 `corpus_identity` 指向那个库。
- **本稿不执行任何 re-freeze**：它只提供输入。470 的字节在 owner 签字前保持唯一权威（`470-addendum:3`）。
- **P1 继续留在 S0 harness 里**（`cli.py:169-174` 的 `pristine restore mismatch` 断言），因为它是 harness 自身的正确性检查，不是数据同一性检查。
- **一处必须提前说清的时序**：`storage export` 会写 `latest_version_hint.json`（§8.3），因此**任何需要 P1 复现的 home 上不得跑 export**；若 470 的 S1a 未来要在 `GOLDEN_HOME` 上跑 export，它必须先在**副本**上跑（471 的纪律），否则 P1 会被 export 自己破坏。

## 7. 服务器后端（第 4 问：Postgres 安装要做什么、服务挂了怎么办、承诺什么、不承诺什么）

### 7.1 首发形态：**契约预留，不发布驱动**（OD-2）

**必须一字不改地进用户文档、`doctor` 输出、as-is 边界**：

> **首发里 `server` 是一个预留契约，不是可用后端。** 配置面、可用性探针、typed 失败路径、导出/导入契约与方言规格都已就位并有测试；`pg_*` 驱动本体**不发布**，直到它在一台真实 Postgres 上被测量过（§7.8）。`init --backend server` 会写出配置并说明这一点，`up` 会 typed 失败，**绝不回退到内嵌**。

- **它是 opt-in，永远不是默认**。
- **它只换存储，不换 embedding**：embedding 仍在本机（`bge_m3_onnx`），所以**没有任何用户文本被送到外部服务**——除非用户自己的 Postgres 在别的机器上（那是用户的部署决定，本产品不代劳、不掩盖）。
- **它不是「托管版」**：不提供数据库、不管理备份、不做多租户隔离。

### 7.2 setup 必须做的事（`init --backend server` 的顺序，逐条可测）

| # | 步骤 | 判据 / 消息 | 首发可测？ |
|---|---|---|---|
| 1 | 读 `dsn_env` 指向的环境变量 | 缺失 → **不写任何文件**，退出非零：`error: MNEMOSEED_PG_DSN is unset` | **是**（纯 env） |
| 2 | **有界**连通性探测（`connect_timeout=5`，`statement_timeout=5000`） | 失败 → 不写文件；`BackendUnavailable(reason="cannot reach <host>:<port> (timeout 5s)")` | **是**（用关闭的端口；探针实现不依赖驱动） |
| 3 | 版本 + 扩展探测 `SELECT version()`、`SELECT extversion FROM pg_extension WHERE extname='vector'` | 无扩展 → `error: the 'vector' extension is not installed in database '<db>'; run: CREATE EXTENSION vector;` | 否（需 PG） |
| 4 | pgvector 版本下限（OD-3：是否要求 0.8.0 的迭代扫描） | 低于下限 → 拒绝，给出实际值与所需值 | 否（需 PG） |
| 5 | 建表/迁移（M8） | 失败 → 事务回滚，**不写配置文件** | 否（需 PG） |
| 6 | **写配置**（唯一一次写）+ `load_config()` 回读 + `check_backend_purity()` | 回读失败 ⇒ 恢复原文件（写前先备份字节） | **是** |
| 7 | **打印后端身份**（`storage identity`） | backend / drivers / schema_version / engine_versions / 库名 | **是**（结构可断言） |

- **数据目录**：server 后端**没有数据目录**。home 仍存在，但只装 `config.toml`/`models/`/`daemon.log`/`daemon.lease`（`config.py:26-35`）。**「备份 home」在 server 后端上不再是备份**（§7.7）。
- **不改任何全局 PG 参数**：`maintenance_work_mem`/`shared_buffers`/autovacuum 一律不动；产品只在 `doctor` 里**报告**。

### 7.3 服务挂了：typed 失败，绝不挂起

| 时刻 | 行为 | 证据 / 机制 |
|---|---|---|
| **boot 时** | `build_stores` 抛 `BackendUnavailable` → `up` 打印并退出 1 | §4.6；`cli.py:354-358` |
| **运行中** | 每个端口方法捕获驱动层异常 → `StorageUnavailable(StorageError)`；**HTTP 面 → 503 + 稳定 detail 码**（如 `storage_backend_unavailable`），**不是** 500，**不是** 200 + 空集 | 先例：472 的 B-1c（`472:694`） |
| **超时预算** | `connect_timeout_s`（默认 5）、`statement_timeout_s`（默认 10）、池获取超时（默认 5）；三个都是配置项 | §4.3 |
| **不允许** | 任何「重试到成功」的无限循环；任何「服务不在就落回本地内嵌」；任何把连接失败吞成 `None`/空列表 | 红线：hook 可以 fail-open，**存储层不许** |

- **为什么存储层不能 fail-open**：记忆读失败时 hook 已按仓规退化（返回空注入）。若存储层再「宽容」地返回空集，用户永远不知道自己在裸跑。**503 是诚实的；空集是撒谎。**

### 7.4 迁移与方言（F-10 的落点：**规格**，首发不实现函数体）

`_migrations.py` 已是「结构化 DDL + 渲染器」，`AddTrigger.pg_action` 已有 12 处取值（`:374,384,551,561,620,630,687,697,774,783,796,812`）。本稿要写死的是**规格**：一个 `render_postgres(op) -> str` 的**契约表**（首发交付为本文 + 一组**纯字符串**断言样例，不交付函数）。

| # | 方言差异 | 规格（逐条，不许「到时候再说」） |
|---|---|---|
| 1 | `JSON` 列 | sqlite `TEXT`；PG `JSONB`。`_SQLITE_KINDS`（`:99-104`）需要一张 `_POSTGRES_KINDS` 镜像表 |
| 2 | `INTEGER PRIMARY KEY` | → `BIGINT GENERATED BY DEFAULT AS IDENTITY`；**自增语义必须一致**（`consumption_events.id`/`audit_log.id` 是稳定的 append 顺序，`ports.py:566-580,655-666`）。**导入时必须能显式写 id**（`OVERRIDING SYSTEM VALUE` 语义）——这直接决定 D-7 可行性 |
| 3 | `INSERT OR REPLACE`（`:49-51`） | → `ON CONFLICT (...) DO UPDATE`。**最容易写错的一处**：`replace` 会把未列出的列置空，`DO UPDATE` 不会。**规格钉死**：只更新被显式列出的列（且必须在渲染器里显式枚举），否则「重写不清计数」（M6）会在 PG 上失去 |
| 4 | 布尔 | sqlite 0/1，PG 真 `BOOLEAN`；`needs_reconcile`/`consolidated`/`explicit_pin` 的往返必须与 `_to_stamp` 的 `bool(...)` 一致（`lancedb_embedded.py:742`） |
| 5 | 时间 | `iso8601_utc`（`:21`、`sqlite_graph.py:537`）是 TEXT；PG 侧**继续用 TEXT ISO8601**（DRY、零语义漂移），把 `timestamptz` 留给未来。理由：P2 的排序与比较任何一处时区漂移都会变成 D-3 的假红 |
| 6 | `BEGIN IMMEDIATE` | → PG `advisory xact lock`：`ports.py:1519-1530` 的 `create_owner` docstring **已经写了**这个映射，照办，不许另发明 |
| 7 | append-only 触发器 | sqlite `RAISE(ABORT,…)`，PG plpgsql `RAISE EXCEPTION`——`pg_action` 的值已就是 plpgsql 语句（`:374` 等），**直接可用** |

- **账本**：`schema_version` 由迁移机制自己拥有（`:8-9,162-167`），PG 侧照建；**同一版本号序列两边相等**（M8），否则 `doctor` 无法比较两个后端。
- **明确不做**：不支持跨后端「同步」、不支持版本号单侧缺失、不支持双向迁移。

### 7.5 pgvector 的现实（F-11 的更正：**先澄清事实，再谈降级**）

**v1 说错了两处，更正如下（逐字对得上 README，访问日期 2026-12-02）**：

| 事实 | README 原文位置 | 数值 | 本仓 |
|---|---|---|---|
| `vector` 类型上限 | 「Vector Type」 | **16,000 维**；每向量 `4*dim+8` 字节 | 1024 维 ⇒ 4,104 B（**INFERRED**，公式直算） |
| `sparsevec` 上限 | 「Sparsevec Type」 | **16,000 个非零元**（原文：*"Sparse vectors can have up to 16,000 non-zero elements"*）；每向量 `8*nnz+16` 字节 | 本仓稀疏向量 ~250k **维**（`ports.py:66-71`），**非零元个数未测** |
| HNSW 对 `sparsevec` | 「HNSW / supported types」 | **1,000 个非零元** | 未测 |

**因此正确的产品句式是**：

> 在 Postgres 后端的首发（及之后），稀疏腿**可以被存储**（若非零元 ≤ 16,000），但**可能建不了 HNSW 索引**（>1,000 个非零元时），此时它只能用于精确重排或纯文本召回。

**v1 的「无法落地」是未验证断言，本稿删除它。** 需要的是**一次测量**（U-3b）：在 `eval/corpus-baseline-home` 的**副本**上取 n=1,000 条 chunk，统计 `SparseVector.indices` 的长度分布（p50/p95/max），并据此判定「索引可建 / 只能精确」。**在该测量落地之前，`VECTOR_HYBRID_SEARCH`/`EMBED_SPARSE_OUTPUT` 在 server 上声明为缺失（O1/O2），理由写「未测量」而不是「不可能」。**

**其余 pgvector 现实（这些不变，逐条可对上 README）**：

1. **autovacuum + 死元组 + HNSW 召回退化**：删除面（`delete_chunk`/`purge_range`）产生死元组；README 的 FAQ 明写加了 HNSW 后「结果会变少」，原因包括 **dead tuples** 与过滤条件。⇒ 维护不是可选项，它决定召回质量。
2. **REINDEX 必须是用户可触发的一个动作**：README「Vacuuming」原文 *"Vacuuming can take a while for HNSW indexes. Speed it up by reindexing first."* 随后给出 `REINDEX INDEX CONCURRENTLY index_name;` 与 `VACUUM table_name;`。⇒ 产品必须提供 `maintain --reindex --confirm`（`CONCURRENTLY` 不可省：README「Performance / Indexing」明写生产要 `CREATE INDEX CONCURRENTLY`）；`/maintenance/status` 暴露 `dead_tuples`/`last_autovacuum`/`last_reindex`/索引大小。
3. **`maintenance_work_mem`**：HNSW 建索引在图装不下时给 NOTICE 并显著变慢（README「Index Build Time」）⇒ 只报告，不修改。
4. **维度上限**：HNSW 对 `vector` 上限 2,000 维；本仓 1024 在范围内；换 4096 维模型须走 `halfvec`（上限 4,000）——写进文档，不写进代码。

### 7.6 profile 过滤与 pgvector 的近似索引（F-12）

事实链（全部可复核）：

1. 本仓每次检索都带 `profile_id`（`ports.py:119`）。
2. pgvector 近似索引**先扫索引、后应用过滤**（README「Filtering」：*"If a condition matches 10% of rows, with HNSW and the default `hnsw.ef_search` of 40, only 4 rows will match on average."*）。
3. README「Multitenancy」：多租户共用一个近似索引会让**一个租户的向量影响另一个租户的召回与速度**。
4. 本产品的 profile 隔离**不是**多租户安全边界，但它**是**召回边界。

⇒ **默认实现二选一（OD-3）**：

| 方案 | 做法 | 赢 | 成本 |
|---|---|---|---|
| A（推荐） | `hnsw.iterative_scan = strict_order`（≥0.8.0）+ 每查询 `SET LOCAL hnsw.ef_search` | 无需分区，召回可控 | 依赖版本；扫描放大 `[未验证]`（U-4） |
| B | 按 `profile_id` 做 list 分区 | 隔离物理化 | 分区管理进迁移面；`DEFAULT` 分区仍退化 |
| C | 精确检索（不建索引） | 召回 == 暴力，最诚实 | 大数据集延迟不可接受；**但它是 bar B-3 的 oracle** |

### 7.7 产品承诺 / 不承诺（逐条，必须进用户文档）

**承诺**：

- 「同一个安装只有一个后端，`doctor` 会告诉你它是什么、什么版本。」
- 「后端不可用时会**立刻**告诉你，不会假装成功。」
- 「你的 verbatim 文本按原样存储，任何后端都不会改写它。」（M6 + D-4）
- 「导出/导入是显式的、可验证的，校验用同一个摘要算法；**没被搬走的东西会逐条告诉你**。」（§8.5）
- 「维护（压实 / vacuum / REINDEX）由你能触发的动作完成，`status` 会说它上次做了什么、为什么拒绝。」
- 「首发里没有可用的 Postgres 后端；`server` 只是预留契约。」（§0.1）

**不承诺**：

- 不承诺**跨后端召回质量相同**（§7.5：稀疏腿的索引可行性未测）。
- 不承诺**零运维**（server 后端的 autovacuum/REINDEX 是用户的运维面）。
- 不承诺**备份**（server 后端是 `pg_dump`/PITR 的事）。
- 不承诺**多租户安全**（profile 隔离是产品语义，不是安全边界）。
- 不承诺**自动迁移**（§8.1）。
- 不承诺**混合栈**（§4.5）。
- **不承诺「导出携带一切」**：`tokens`/`dream_token_ledger`/`reconciliation_receipts`/`score_pool`/ingest 队列与水位（含 `ingest_applied`）/outbox 尾部**不迁移**（§6.4 X-1..X-8）。`config` **迁**（OD-7，§0.4）；**`tokens` 永不迁**：迁移后重新签发。这是一条**明确的**能力边界，不是缺陷单。

### 7.8 首发里 server 半边「测什么、不测什么」（OD-2 的机械形态）

| 交付物 | 测试 | bar |
|---|---|---|
| `preset` 取值 + 族表 + 模板 | 纯函数 | P-1..P-8、B-1 |
| `dsn_env` 缺失/为空 → typed | 纯 env | B-5 |
| 有界探针 → `BackendUnavailable(cannot reach …)` | 连接一个本地**关闭**端口（不假定 PG 存在） | B-5 |
| 未发布驱动 → `BackendUnavailable(not published)` | 纯配置 | B-5b |
| 「不可导入」路径 | 真实测试模块（§5.7 的假驱动） | B-5c |
| `render_postgres` 的**字符串样例** | 表驱动断言（输入 `DDLOp` → 期望 SQL 字符串），**不接 PG** | B-15 |
| 导出头的 server 形态 | 纯字符串 | D-6 / B-10 |
| **pgvector 索引行为、召回质量、REINDEX、扩展版本** | **不测** | **未跑 ⇒ UNKNOWN**（U-3/U-3b/U-4/U-8） |

**`server` 后端的 M1..M10 在首发中全部为「未证明」**，因此：**它不进 B-2 的「两后端全量套件」**，`MNEMOSEED_TEST_BACKEND=server` 在首发里必须 `pytest.fail("backend not published in this release")`——**不是 skip**（一个被 skip 的 bar 在报告里长得像通过）。

## 8. 迁移与退出（第 5 问：怎么搬家、怎么证明没丢东西）

### 8.1 边界与静默前置

- **不做自动迁移**：没有 `init --backend` 时的自动搬数据、没有 daemon 启动时的格式升级、没有「检测到旧后端就静默转换」。
- **不做双向同步、不做增量复制、不做在线切换**。搬家 = **停机 + 导出 + 导入 + 验证**。
- **搬迁前置：home 必须静默**（v2 新增，机械）。`storage export` 在以下任一为真时**拒绝**并退出非零：
  1. `ingest_pending()` 非空（有任何已见未应用的 envelope）——否则 `ingest_events`/`ingest_watermarks`/`ingest_applied` 的排除（X-4/X-5/X-8）会让搬家后的重放产生**近重复**；
  2. daemon 在跑（`daemon.lease`/endpoint 探活成功）——否则导出读到的是一个正在被写的库（P2 会不一致，且没法解释）；
  3. ~~`--home` 命中 `MNEMOSEED_LOCAL_PROTECTED_HOMES`~~ —— **v3 删除（I-2）**：该变量全仓**无读者无写者**（`src/`/`tests/`/`eval/` 零命中；只有 `472-fragment-compaction-v1.md:589,599,603,609,699,888` 与本文的文档文本），472 把生产者排为**未来 work**（`472-…-slices-v1.md:61,132,220`）⇒ 这条前置**永远为假、不可测**，写成 bar 就是一条永绿的假见证。改为 **U-13（UNKNOWN-on-472）**：472 落地 R2（`guard_path()`/`refused_protected_home`）后，`storage export` **经驱动自然继承**该拒绝（它打开的是同一个 `connect()`，**不新增第二个读者**）；在那之前，受保护 home 的防线由 471 的既有纪律承担（「连打开都不做」，§10.2），而 §8.3 的「打开会留 `latest_version_hint.json`」照实写进 as-is 边界。
  消息必须说清「先 `mnemoseed-local off`；队列未清空时 `storage export` 会拒绝」。

### 8.2 四条命令与**home 绑定（B-2 的落点，本轮最重要的可执行修复）**

```
mnemoseed-local storage export   --home <src-home> --out <file.jsonl>
mnemoseed-local storage import   --home <dst-home> --from <file.jsonl> [--into-empty-only]
mnemoseed-local storage digest   --home <home>              # 打印 P2 + 头；不写文件
mnemoseed-local storage identity --home <home> --json       # 打印 P3
mnemoseed-local storage verify   --home <src> --home2 <dst> --from <file.jsonl>   # V-1/V-2/V-3
```

#### 8.2.1 为什么必须「子进程 + 断言」（F-17）

`CONFIG_DIR`/`CONFIG_PATH` 是**import 期**常量（`config.py:34-35`），而 `load_config` 里的路径重绑用的是**调用期**的 `live_home_dir()`（`config.py:615`）。两者可以指向不同的 home。于是一个「读 `--home` 的 config.toml、但进程从未声明 home」的实现会：

- 用 `--home` 的 `config.toml` 决定 driver（正确），
- 却把相对 `path` 重绑到 **live home**（`config.py:582-594`）——**于是 export 读的是 live home 的库**，
- 而 `import` 会**写 live home**。

这不是「可能出错」，是**必然出错**（QA 已用探针证实）。修法只有一条能同时成立的路：

```python
def _run_storage_verb_in_home(home: Path, fn: Callable[[Config], int]) -> int:
    """Every storage verb runs in a subprocess whose home IS the target home."""
    if not (home / "config.toml").exists():
        return _fail(f"no config.toml under {home}")
    code = _spawn_verb(home, fn.__name__, ...)  # env: MNEMOSEED_LOCAL_HOME=<home>
    ...
```

**规则（v3 后五条：1、2（含 2b/2c）、3、4、5，缺一不可）**：

1. **每个 storage 动词以子进程运行**，子进程环境变量 `MNEMOSEED_LOCAL_HOME=<--home>` 在**导入 `mnemoseed_local.config` 之前**就已设置（子进程天然满足；`cli.py:30` 在模块 import 期取 `CONFIG_DIR`，所以**进程内 setenv 无效**）。
2. **进程内硬断言（进程绑定）**：`assert Path(config_mod.CONFIG_DIR) == Path(home)`（在子进程入口第一行，早于 `load_config`）。不等 ⇒ `StorageHomeMismatch(home, CONFIG_DIR)`，退出非零，**不做任何 I/O**。这是**证明**绑定成立的那一条断言，不是防御性代码。
   **2b（v3，I-1）：这条只证明「进程」，不证明「数据」。** `_resolve_storage_paths` 对绝对路径与 `~` **原样返回**（`config.py:582-594`，判定在 `:592-593`），所以 `--home A` 里一份 `path = "C:/Users/<u>/.mnemoseed-local/meta.db"` 会在 `CONFIG_DIR == A` 成立时**照样读写 live 库**。因此在 `load_config` 之后、**`build_stores` 之前**再加一条断言（顺序不是风格：每个驱动的构造函数都会落盘——`sqlite_meta.py:109-114` `mkdir` + 迁移、`sqlite_graph.py:298-301` 同形、`lancedb_embedded.py:133` `connect()`、`bge_m3_onnx.py:130` `mkdir`——「先断言再建栈」与「先建栈再断言」的差别，就是「拒绝」与「造一个空 store」的差别）。判定的对象**不是**「有没有 `path`」：向量驱动的位置参数是 `uri`（`lancedb_embedded.py:122`），而 `_resolve_storage_paths` 只重绑 `path`（`config.py:589-594`）——**这条不对称正是 v3 的 2b 一边看着仓库 store 一边全绿的原因**。

   ```python
   #: driver name -> the ONE config key that carries this driver's home location.
   LOCATION_KEY: dict[str, str] = {
       "lancedb_embedded": "uri",  # lancedb_embedded.py:122 (:67 default = CONFIG_DIR/chunks.lance)
       "sqlite_meta": "path",  # sqlite_meta.py:103
       "sqlite_graph": "path",  # sqlite_graph.py:290
       "sqlite_vec_exact": "path",  # not published yet: declared so it cannot arrive undeclared
       "bge_m3_onnx": "model_dir",  # bge_m3_onnx.py:114 (:128 default = CONFIG_DIR/models/bge-m3)
   }
   #: drivers that open no home-relative location (pg_* may enter only under rule 2c)
   NO_LOCATION_DRIVERS: frozenset[str] = frozenset({"synthetic"})  # synthetic_embedder.py:45
   #: location-ish parameter names; any of them other than the declared key is refused
   LOCATION_PARAM_NAMES: frozenset[str] = frozenset({"path", "uri", "model_dir"})

   home_r = home.resolve()
   for layer in LAYER_TYPES:
       if config.preset == "server":
           continue  # rule 2c: the binding object is the DSN value
       for name, inst in config.layer_instances(layer).items():
           key = LOCATION_KEY.get(inst.driver)
           if key is None:  # fail-closed: an undeclared driver is refused, never skipped
               if inst.driver in NO_LOCATION_DRIVERS:
                   continue
               raise StorageHomeMismatch(home_r, "<undeclared>", layer, f"{name} ({inst.driver})")
           stray = sorted((set(inst.params) & LOCATION_PARAM_NAMES) - {key})
           if stray:  # e.g. a path written for the vector layer, swallowed by **kwargs
               raise StorageHomeMismatch(home_r, str(stray), layer, f"{name}.{key}")
           raw = inst.params.get(key)
           if not isinstance(raw, str) or not raw:
               continue  # the default is CONFIG_DIR-derived (rule 2 covers it)
           path = Path(raw).expanduser()
           if not path.is_absolute():  # a relative value is resolved against the process CWD
               raise StorageHomeMismatch(home_r, raw, layer, f"{name}.{key}")
           if not path.resolve().is_relative_to(home_r):
               raise StorageHomeMismatch(home_r, str(path.resolve()), layer, f"{name}.{key}")
   ```

   判据一律 `resolve()` + `is_relative_to`，**不做**字符串前缀比较（`C:\home` 与 `C:\home2` 的前缀陷阱）。四条判据缺一不可：
   **(i) 声明的键必须存在且为绝对路径**——相对值由**进程 CWD** 决定，而动词从不控制 CWD，所以相对 `uri` 永远不是「在 home 里」的证明；`path` 的相对形态已在加载期被 `config.py:582-594` 重绑成绝对路径，因此这一条对它只是复核，对 `uri`/`model_dir` 是**唯一的**检查。
   **(ii)** `resolve()` 的落点必须在 `home.resolve()` 之下。
   **(iii)** 该实例**不得出现声明键之外**的位置参数名（`path`/`uri`/`model_dir` 三选一）——否则就是 F-21 的「写了却被 `**kwargs` 吞掉」（`lancedb_embedded.py:125,129` 读 `uri`，`sqlite_meta.py:106-108` 读 `path`）。
   **(iv) 声明完整性（fail-closed）**：注册表能构造的驱动**必须**在 `LOCATION_KEY` 里；`NO_LOCATION_DRIVERS` 只允许放「本来就没有 home 位置」的驱动（首发只有 `synthetic`，`synthetic_embedder.py:45`；`pg_*` 由规则 2c 接管，不进这张表）。因此一个将来新增的 `pg_*` **不可能**悄悄滑过这条断言。
   **声明表住哪里**：`LOCATION_KEY`/`NO_LOCATION_DRIVERS`/`LOCATION_PARAM_NAMES` 放在 B1 的**新**模块 `storage/transfer.py`（纯字符串键、**不 import 任何驱动**，既不产生环也不扩 allowlist）。搬进 `DriverInfo` 需要改 4 个驱动文件，本批不授权——这是**声明过的**不对称，由 (iv) 的完整性 bar 兜住。将来任何自己决定默认落地位置的驱动**必须**先登记，否则规则 2/2b 都看不见它——这条写进新驱动的接入清单。
   **错误消息必须逐字包含** `storage.<layer>[.instances.<name>].<key>` 与解析出的绝对路径（bar 断言这两个字符串都在 stderr 里）。**范围**：这条断言**只住 storage 动词的子进程入口，绝不搬进 `load_config`**——`tests/test_daemon_reinforce_async.py:88-95` 就用 tmp_path 的绝对路径配 `load_config`，搬进去会把这族夹具全判红（与本轮 B-1 是同一类错误）。
   **2c（server preset，I-1 的第二半）**：`server` 后端**没有任何 `path`**（§4.3），它的绑定对象是 **`dsn_env` 指向的 DSN 值**，不是 home。因此对 `server`：规则 2b **跳过**（没有路径可判），绑定的机械证据改成 **(i) `dsn_env` 变量名来自目标 home 的 `config.toml`（不是父进程 env）、(ii) 头里 `corpus_identity.kind="database"` + `engine_versions` 声明这次导出与 home 无关（§6.5.1）**。**不许**把 DSN 当路径重绑，也不许为了「也能 assert」而把 DSN 存进文件（§4.3）。
   **2d（v4，B-1 的第二个半边）：副本的 config 必须自锚，动词永不改写 config。** 现成反例就在仓里：`eval/corpus-baseline-home/config.toml:3-4` 的 `uri = "eval/corpus-baseline-home/chunks.lance"` 是**仓库相对**路径（`:7,10,12,15` 的 `path`/`model_dir` 同形），它一个都不落在 home 里：
   1. `uri`：`_resolve_storage_paths` 不管它（只认 `path`）⇒ 在仓库根跑就解析到**仓库自己的** `<repo>/eval/corpus-baseline-home/chunks.lance`，`connect()` 会在那里写 `_versions/latest_version_hint.json`（MEASURED：该文件存在，内容 `{"version":16754}`）；换个 CWD 跑就在别处**静默建空 store**。
   2. `path`：被重绑成 `<copy>/eval/corpus-baseline-home/*.db` ⇒ 落在副本里（2b 会**放行**）但**不存在**，构造函数的 `mkdir` + 迁移把它造成一张空库（MEASURED：`eval/corpus-baseline-home/eval/corpus-baseline-home/{meta,graph,isolated}.db` = 344,064 / 81,920 / 81,920 B，而 home 根上对应的是 152,743,936 / 172,032 / 114,688 B）。
   3. `model_dir`：既不重绑也不在旧断言里，构造期还会 `mkdir`（`bge_m3_onnx.py:130`）⇒ 在 home 之外造目录。

   **决策（二选一，已选前者）**：`storage digest|export|identity|verify` **一律不改任何 `config.toml`**。副本里一旦有位置键解析到 home 之外 ⇒ 按 2b **拒绝**：退出非零、**不创建输出文件**、不做任何 I/O，stderr 逐字含键名与解析出的绝对路径，并附一行 `copy the home with self-anchored location keys (design 59 §8.2.1 copy procedure)`。
   **明确拒绝「子进程把副本 config 的位置键改写成副本路径」这个选项**：`<copy>/eval/corpus-baseline-home/chunks.lance` 并不存在，`connect()` 会**创建**它，随后 digest 报一个**空语料**的摘要——那是把「可拒绝的错误」换成「空转的通过」，比错误更糟；而且一个标称只读的动词去写用户的 config，与 §8.3 的源库只读直接冲突。**全仓唯一允许写 `config.toml` 的地方仍然只有 `init`（§4.2.2）。**
   **copy procedure（唯一被允许的复制形态；U-10/U-11 与片 W1.10 都引用这一段）**：复制到 `%TEMP%\opencode\59-<id>\home\` 之后，把副本 `config.toml` 的**三个位置键**改成指向副本自身的**绝对路径**（该 home 的真实布局是扁平的：`<copy>/chunks.lance`、`<copy>/meta.db`、`<copy>/graph.db`、`<copy>/isolated.db`、`<copy>/models/bge-m3`），并把改写后的 config 打印进报告；这一步由**测量脚本**做，**不由动词做**。另外：动词仍会在 `<copy>` 上留下 `latest_version_hint.json`（§8.3），所以测量不得在 `eval/corpus-baseline-home` 本体上跑。
3. **`--home` 与 `MNEMOSEED_LOCAL_HOME` 在父进程也要一致**：父进程若不相等，直接拒绝（防止「父进程算路径、子进程算 home」的第二处漂移）。
4. **`--home2`（用于 verify）用第二次独立调用**：**不做**单次调用内比较两个 home。`verify` 实现为 `digest(src)` 与 `digest(dst)` 两次**子进程**调用 + 一个只吃两份摘要的**纯比较器**。理由：一次调用两个 home = 两套 import 期常量 = v1 的错误形态；两次调用 + 纯比较器是唯一不依赖全局状态的结构。
5. **（v3，I-4）子进程 env 必须删掉 `STORAGE_MODE`**：`env = {**os.environ}; env.pop("STORAGE_MODE", None)`。理由：`load_config` 今天让 env **覆盖文件的 `preset`**（`config.py:604-608`，live），父进程继承来的一个遗留 `STORAGE_MODE=server` 会把「读 A 的 config.toml」变成「按 server 建栈」，绑定当场失效。**删除，不是设成空串**（空串在今天的代码里落到 `:606-608` 的 `not in PRESETS` 分支，会把一个静默错误换成一个更难解释的报错）。**并且**在 `load_config` 之后断言 **preset 来自文件**：

   ```python
   raw = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
   if config.preset != raw.get("preset", DEFAULT_PRESET):
       raise StorageHomeMismatch(home, config.preset, "preset", raw.get("preset", DEFAULT_PRESET))
   ```

   （storage 动词要求 `config.toml` 存在，§8.2.1 入口检查，所以「文件里没有 preset 键」就等于 `DEFAULT_PRESET`，这句话是精确的。）**这条清理由 B1 自带，不依赖 W0.3 选了哪个变体**——片文档 §1 的 B1 依赖行据此改写。

**bar（B-6，逐字以 §10.1 的同名行为准）**：`storage export --home <A>` 在 `<B>`（live home，含一份**不同内容**的库）存在时，**只**读 A 写输出文件：断言（a）输出流里的 `corpus_identity.path == A`；（b）B 的 `corpus_digest` **逐字节不变**；（c）`storage import --home A` 后 **B 的族计数不变**。**v4 追加（d）**：A 的 config 带一个在 A 之外（指向 `<B>/chunks.lance`）的 `[storage.vector] uri` ⇒ 退出非零、**不创建输出文件**、stderr 含 `storage.vector.uri` 与解析路径；**（e）**相对 `uri`（`uri = "chunks.lance"`）⇒ 同样拒绝；**（f）**注册驱动的声明完整性（每条都可单独跑）。**RED 变异**：把子进程改回进程内 `setenv` → (b)/(c) RED；**把 2b 还原成 v3 的硬编码 `path` 探测 → (d) RED**（退出 0、输出文件被创建、它指向的那个 store 的 `latest_version_hint.json` 被写）；让相对值先按 `home` 锚定再 `resolve()` → (e) RED；删掉 `LOCATION_KEY["bge_m3_onnx"]` → (f) RED。

#### 8.2.2 `--home` 而不是 `--dsn`

后端由该 home 的 `config.toml` **决定**（§4.1）。命令读配置 → 建栈 → 走端口。**这保证「同一套代码路径」**：导出/导入与 daemon 用同一个 `build_stores`（`factory.py:85-109`），不是一套旁路 SQL。

#### 8.2.3 导入的安全

- 目标**必须为空**（每族 count == 0）；否则 `RefusedNonEmptyTarget`。`--into-empty-only` 是**默认行为**，写成显式参数只是为了让人看见。**没有** merge 模式。
- **必须先 `migrate()`（M8）再写**；先写后建是数据丢失的经典形态。
- **顺序**与 `FAMILIES` 一致（父表先于子表），**每族一个事务**；任一族失败 ⇒ 该族回滚 + 停止 + 报已完成的族清单（**已写入的族是真实数据，不静默删**）。
- **id 必须原样**：`chunk_id`/`node_id`/`version`/`valid_from`/`valid_to`/`nomination_id`/`outbox_id`/`audit_log.id`/`error_events.id` 全部原样写入。**禁止**由模型默认值生成新 id（`stamp.py` 的 `uuid4`、`graph.py` 的 `uuid4` 是**默认陷阱**，D-7 就是抓它）。
  **推论（v2 新增）**：`audit_log.id`/`consumption_events.id`/`error_events.id` 是自增主键，**导入必须能显式写 id**——这一条同时约束 PG 侧的方言规格（§7.4 第 2 项）。
- **`needs_reconcile` 的重放**：`ChunkStamp` 的该字段在插入期被驱动写死 `False`（`lancedb_embedded.py:685`），只能用 `update_chunk_state(needs_reconcile=…)` 写回。⇒ **import 对每个 `needs_reconcile=True` 的 chunk 追加一次 `update_chunk_state`**（同一族事务内）。**这一条必须写进 import 的规格**，否则 D-7 会在有 reconcile 标记的库上假红。

### 8.3 源库只读（搬家不得修改源）

- 导出**只读**源：`get_chunk`/`list_chunks`/`get_dense`/`list_nodes`/`versions`/`list_edges`/… 全是读方法。
- 对 sqlite 源：必须 `file:…?mode=ro&immutable=1`（471 已实测 `mode=ro` **仍会**造 `-shm`/`-wal`，`471-v2:38,271`）。
- 对 lance 源：`connect()` 会写 `_versions/latest_version_hint.json`（`472-slices:11`）。⇒ **v3 更正（I-2）**：v2 在这里写「对已签名/受保护的 home 一律拒绝（§8.1 第 3 条）」——那条前置**已删除**（永假，见 §8.1 与 U-13），所以现在**没有任何机制**会替用户挡这一下。因此诚实的写法是：**`storage export` 打开任何 home 都会留下一个 `latest_version_hint.json` 的更新时间**（这一条进 as-is 边界），**基线/受保护 home 必须先复制再导出**（471 的既有纪律「连打开都不做」）；472 的 R2 落地后，这个拒绝由**驱动的 `connect()`** 自动生效，届时 §8.1 才加回第三条，**不新增第二个读者**。

### 8.4 验证（三步，缺一即「搬家未完成」）

| # | 断言 | 命令 | 失败时 |
|---|---|---|---|
| **V-1 摘要相等** | `digest(src) == digest(dst)`（比较器允许 `backend`/`corpus_identity`/`engine_versions` 不同，§6.5.2） | `storage verify --home <src> --home2 <dst> --from <jsonl>`（**两次子进程 + 纯比较器**，§8.2.1 第 4 条） | 非零 + 打印**第一个**不同的族与字段路径 |
| **V-2 计数相等** | 头里的 `counts` 逐族相等 | 同上（头已含 counts） | 同上 |
| **V-3 双时态重放相等** | 对目标库跑一组固定的 `as_of` 查询 + `versions(node_id)`，逐项相等 | `storage verify --replay <script.json>` | 非零 + 打印第一个分叉的 `node_id`/`timestamp` |

- **为什么需要 V-3**：摘要是静态相等，而 `as_of` 依赖 `valid_from`/`valid_to` 的排序与边界。一个把 `valid_to` 写成「现在」的实现（F-8 现场）可能让摘要在排除集敲定后仍相等，但 `as_of` 已经错了。**V-3 是唯一能抓住「时间轴被压扁」的门。**
- V-3 的脚本是**冻结的**受控数据（`docs/zh/eval/backend-replay/<name>.json`），**不许**在实现里现编。
- 三步全绿才允许打印 `migration verified`。**任何一步未跑 = UNKNOWN，不是 PASS。**

### 8.5 导入完成时必须打印的「没搬走什么」（诚实边界，可测）

```
import complete: 15 families, 21,894 records
regenerated: hit_count, last_hit_at, updated_at, config.updated_at
not carried (by design, see design/59 §6.4):
  tokens                  -> re-issue tokens after migration (no credential is carried)
  dream_token_ledger      -> monthly counters restart at 0
  ingest_events/watermarks/applied -> queue must be empty before export (it was)
  reconciliation_receipts -> count only
  reconciliation_audit_outbox -> pending tail was empty
  score_pool              -> legacy singleton, superseded since v3
```

- **bar（B-9b）**：这**六行**必须**逐字**出现在 stdout（缺一行即 RED），且 `tokens` 那行必须含 `re-issue`（它是凭据的唯一契约——**没有任何 bar 断言凭据往返**）；它由 `EXCLUDED_TABLES` 反射生成（**加一张排除表而不加一行输出 ⇒ RED**）。
- **行 ↔ 表映射（v3，B-9b 的机械定义）**：**6 行来自 8 张排除表**，所以反射必须有一张**显式**映射，否则「加一张表」与「加一行」无法被同一条断言同时抓住：

  | 输出行 | 覆盖的排除表 |
  |---|---|
  | `tokens` | `tokens` |
  | `dream_token_ledger` | `dream_token_ledger` |
  | `ingest_events/watermarks/applied` | `ingest_events`, `ingest_watermarks`, `ingest_applied` |
  | `reconciliation_receipts` | `reconciliation_receipts` |
  | `reconciliation_audit_outbox` | `reconciliation_audit_outbox` |
  | `score_pool` | `score_pool` |

  断言：`sorted(chain(*(tables for _, tables in NOT_CARRIED_LINES))) == sorted(EXCLUDED_TABLES)`（**集合覆盖**，与 §6.4.1 同构）+ 每行逐字出现在 stdout。

### 8.6 退出（「我要回到内嵌」）

- 同一个动作的反向：`storage export`（server 源）→ 改 `preset`（或 `init --backend embedded` 到新 home）→ `storage import` → V-1/V-2/V-3。
- **没有**「卸载 Postgres 就自动回内嵌」的路径。卸载服务后 `doctor` 必须报 `BackendUnavailable`，**不许**报绿。

## 9. 默认安装承诺（第 6 问：不选的人得到什么，代价是多少）

### 9.1 三条硬承诺（每条都有机械判据）+ 一条**必须收窄的**承诺（I-8）

| # | 承诺 | 判据（bar） |
|---|---|---|
| N-1 | **永不提问**：`init` 无参数、安装器无开关时，**零交互**、不读 stdin、不弹向导 | B-6a：`subprocess` 不接 stdin 下跑 `init`，退出 0 且配置与今天**逐字节**相同 |
| N-2 | **永不需要服务**（收窄后）：默认后端不打开任何 socket 到 127.0.0.1 之外——**在制品缓存已就位之后** | B-6b1：种子化缓存后，`up` + 一次 capture + 一次 recall 的 `socket.connect` 审计里**零非 loopback** |
| N-2′ | **首次取回是唯一的 egress，且它只发生一次、只去一个 host** | B-6b2：冷缓存下 `up` 的 egress 集合 == `{制品 host}`，且**第二次** `up` 为**空集** |
| N-3 | **永不装重依赖**：默认安装**不**含 `psycopg`/任何 PG 驱动；`pyproject.toml` 的 `dependencies` 不变 | B-6c：构建默认 wheel 后 `import psycopg` 失败；`pyproject.toml` 依赖表**零改动** |

**为什么必须收窄（I-8，MEASURED）**：v1 写「默认后端不打开任何 socket 到 127.0.0.1 之外」，但首次 `up` **会取回** bge-m3 的 ONNX 制品——`cli.py:285-326` 的探测文案逐字说：`the first \`mnemoseed-local up\` fetches {missing} into {target}`（`:321-322`）。⇒ v1 的 N-2 在**冷缓存**下必然为假，而一条「必然为假」的承诺会在报告里被写成「未测」。

**v2 的拆分**：N-2（seed 后零 egress）+ N-2′（取回本身被约束成一个 host、一次）。两条各自有 bar，各自可翻红。**`init` 本身零 egress**：`init` 只写配置并 `_print_embedder_readiness`（探测不下载，`cli.py:286` 逐字 *"without downloading"*）——这一条也进 B-6b2 的断言。

### 9.2 每个后端的安装期代价

| 后端 | 新增 Python 依赖 | 新增外部进程 | 首次启动要等什么 | 磁盘（每 chunk） |
|---|---|---|---|---|
| `embedded`（今天） | 无（`lancedb==0.36.0` + `onnxruntime` + `tokenizers` + `numpy` + fastapi/uvicorn/httpx/pydantic/keyring，`pyproject.toml:12-32`） | 无 | bge-m3 ONNX 首次取回（字节数 `[未验证]`，U-7） | 29 列 + 稠密 + 稀疏；**每列字节 `[未验证]`（#476）** |
| `embedded_sqlite` | 目标：**减少**（lancedb/pyarrow 是否可退 `[未验证]`） | 无 | 无模型变化 | `[未验证]`（并座测量） |
| `server` | `psycopg[binary]>=3.2`（**optional extra**，形态照 `pyproject.toml` 的 `codex = ["zstandard"]`） | Postgres 13+ + `vector` 扩展 | 首次 `migrate()`；HNSW 建索引在图大时显著变慢 | 稠密 `4*dim+8` = **4,104 B/chunk**（1024 维，**INFERRED**）；`sparsevec` `8*nnz+16`（F-11 更正后） |

- **`server` extra 的声明形态**（写死）：`[project.optional-dependencies] server = ["psycopg[binary]>=3.2"]`。**首发不构造这个 extra 的可用性声明**（OD-2：驱动未发布），因此首发**不写**这一行；它随 OD-2 翻转一起进 `pyproject.toml`。**首发只写规格**。
- **默认安装不许「顺手带上」**：安装器**不**执行 `pip install '…[server]'`，也**不**探测/提示（用户没选就别烦他）。

### 9.3 默认后端的「重依赖」澄清（今天已经在付的账）

- 默认栈**已经**带 `lancedb==0.36.0` + `onnxruntime` + `tokenizers`（`pyproject.toml:15-23`）。「默认安装很轻」今天**不成立**，本稿也不假装它成立。本稿承诺的是**不变得更重**（N-3），以及——若 OD-1 裁决 `embedded_sqlite` 为默认——**变轻**（届时依赖表变化必须单独过一次 owner）。
- 「重依赖」的度量方式（供 OD-1）：安装后 `site-packages` 前 5 大目录字节 + 冷启动到 `/healthz` 200 的墙钟；**两者都要记机器与日期**。

### 9.4 向导（「最小的 CLI 向导」）

- 形态：**不是**新命令，而是 `init --backend` 的**交互回退**——仅当 `stdin.isatty()` **且** `--backend` 无值（或 `--backend ask`）。
- 只问**一个**问题：「后端：[1] 本地（默认，回车即选）[2] 服务器」。选 2 才继续问 DSN 的**环境变量名**（不读 secret 本体）。
- **非 TTY（安装器、CI、管道）= 不提问**（N-1 的机械兑现）。
- 向导**不探测硬件**、**不推荐**、**不下载**任何东西（token economy：零模型调用，这是 plumbing）。

## 10. 验收（第 7 问：可度量的 bar、确切命令、必须变红的变异）

### 10.0 通则（沿用 472 的四条纪律）

1. **唯一 oracle** 是本节 bar + `pwsh -File scripts/gate.ps1`。禁止用「感觉更快」「doctor 更绿」当验收。
2. **fail-closed**：任何 bar 未跑 / 跑不出 / 变异不变红 ⇒ 该片 UNKNOWN，**不是** PASS。
3. **强制发生**：跨后端相等、不可用、覆盖率不等、混合栈被拒——全部用确定性夹具逼出来。
4. **每条 bar 必须有一个能把它判红的变异**，且变异对「最像样的错误实现」生效（不是稻草人）。
5. **（v2 新增）每条 bar 必须能被一条命令单独跑起来**，且它的实现文件在片文档的 allowlist 里。

### 10.1 bar 表

| bar | 断言 | 确切命令 | **必须 RED 的变异** |
|---|---|---|---|
| **B-1 配置即切换** | 只改 `config.toml` 的 `preset`（不改代码/环境），`build_stores` 构建出另一族驱动；`storage identity --json` 的 `preset`/`drivers` 跟着变 | `uv run pytest -q tests/test_config.py -k backend_purity` + `-k config_only_switch` | 驱动选择改回硬编码 → 不变 → RED |
| **B-1b 纯度谓词具名用例** | §4.1.5 的 P-1..P-8 全绿 | `uv run pytest -q tests/test_config.py -k backend_purity` | 把 `PRESET_FAMILY["embedded"]["graph"]` 改成 `"lance"` → P-2 RED；把 `check_backend_purity(...)` 加进 `factory.build_stores` → 反向守门用例（桩 **或** `vars(factory_module)` 结构断言）RED |
| **B-2 两后端全量套件** | `tests/contract` 在 `embedded` 与 **`reference`（in-repo 测试驱动）** 上各自全绿；且 D-5b 跨后端摘要相等 | `MNEMOSEED_TEST_BACKEND=embedded uv run pytest -q tests/contract` / `MNEMOSEED_TEST_BACKEND=reference …` | `_support.build_stack()` 忽略 env 恒返回 embedded → 第二后端那次跑的是同一后端（用 `stack.backend` 断言抓）→ RED |
| **B-2b `reference` 驱动不能是空壳** | 它必须在**至少 3 条**语义上给出与 embedded 不同的实现事实（例：`snapshot_read` 用版本号、`invalidate` 保留历史 `updated_at`、`list_chunks` 分页真做偏移），且这三条各有一条断言 | 同 B-2 | 把三处都改成「转发给 embedded」→ 三条断言 RED |
| **B-3 server 召回质量（**首发不跑**）** | 固定语料上：精确检索 oracle vs HNSW 的 id 集合差 ≤ 报告值；`profile_id=A` 的结果里 `profile_id≠A` 的行数 **0** | — | **未跑 ⇒ UNKNOWN**（§7.8） |
| **B-4 停-重启数据不变**（N-7 的重写：给一条**真实**注入点） | 起 daemon（spare port + temp home）→ 写 N 条 capture → `off` → `on` → 同后端 `digest` 相等；**且强化计数（`reinforce_count`）在重启后**不丢（这是今天的异步强化队列的落盘点，`_flush_reinforcement`） | `uv run pytest -q tests/test_backend_restart.py` | 从 `close()`/关闭路径**删掉**强化队列的 flush（模拟「内存态未落盘」）→ 重启后 `reinforce_count` 少 → RED。**不是**「让 sed 不 flush」这种不对应任何代码路径的假变异 |
| **B-5 缺依赖 / 未发布 fail-closed** | ① 退出码非零；② stderr 含 `storage backend unavailable` 与 hint；③ home 下**没有**新建内嵌库文件 | `uv run pytest -q tests/test_backend_selection.py -k backend_unavailable` | `except ImportError: pass` 并落回 embedded → ③ 出现 `chunks.lance` → RED |
| **B-5b 未发布（首发）** | `preset=server` 且驱动不在 `_LAZY_MODULES` ⇒ `BackendUnavailable(reason="… not published …")`，`init --backend server` 退出码 2 | 同 B-5 | 把 `server` 悄悄映射到 embedded → RED |
| **B-5c 不可导入（OD-2 翻转后）** | 注册 `tests/support/fake_pg_driver.py`（模块顶部 `import a_module_that_does_not_exist`）⇒ `reason` 含 `not importable` | 同 B-5 | `_load_lazy` 吞掉 `ImportError` → RED |
| **B-6 home 绑定（进程 + 数据 + 位置键）** | (a) `storage export --home A` 的头里 `corpus_identity.path == A`；(b) live home B 的 `corpus_digest` **逐字节不变**；(c) `storage import --home A` 后 B 的族计数不变；**(d)（v4）** A 的 config 带 `[storage.vector] uri = "<B>/chunks.lance"`（绝对、在 A 之外）⇒ 退出非零、**不创建输出文件**、stderr 含 `storage.vector.uri` 与解析出的绝对路径、且该 store 的 `chunks.lance/chunks.lance/_versions/latest_version_hint.json` mtime 不变；**(e)** 相对 `uri`（`uri = "chunks.lance"`）⇒ 同样拒绝（CWD 不由动词控制）；**(f)** 声明完整性：`{d.info.name for d in 各层 DRIVER_REGISTRIES}` ⊆ `set(LOCATION_KEY) | NO_LOCATION_DRIVERS`，且 `LOCATION_PARAM_NAMES` 之外的名字不参与判定 | `uv run pytest -q tests/test_backend_transfer.py -k home_binding` | ① 子进程改回进程内 `setenv` → (b)/(c) RED；② **把 2b 还原成硬编码 `path` 探测** → (d) RED（退出 0、输出文件被创建、目标 store 的 hint 被写）；③ 相对值先按 `home` 锚定再 `resolve()` → (e) RED；④ 删掉 `LOCATION_KEY["bge_m3_onnx"]` → (f) RED；⑤ 让声明键之外的别名静默通过 → `[storage.vector] path` 那半个用例 RED |
| **B-6a 默认永不提问** | N-1 | `-k default_promise` | 非 TTY 下仍 `input()` → 挂起/`EOFError` → RED |
| **B-6b1 seed 后零 egress** | N-2（收窄版）：种子化缓存后零非 loopback connect | `-k no_egress_after_seed` | 让 `bge_m3_onnx` 每次构造都探一次远端 → RED |
| **B-6b2 首次取回是一个 host、一次** | N-2′：冷缓存 egress 集合 == `{制品 host}`；第二次为空；`init` 为空 | `-k first_fetch_is_bounded` | 让 `init` 也去取回 → `init` 那次非空 → RED |
| **B-6c 默认不装重依赖** | N-3 | `-k default_deps` | 把 `psycopg` 加进 `dependencies` → RED |
| **B-7 契约套件无私有接缝** | `git grep -n "_to_row\|_table\.merge_insert\|_lance_escape\|\._conn\|raw_meta_row" tests/contract/` 的**唯一允许命中文件**是 `tests/contract/test_sqlite_storage_invariants.py`（W2.3 的搬迁落点——它**必须**读裸行，否则那三条断言无处安放）；`tests/contract/_support.py` 与 `tests/contract/test_contract_*.py` **零命中**；`raw_meta_row` 这个名字在**整个目录**零命中（新文件用自己的局部 helper，例如 `_raw_row`） | `uv run pytest -q tests/contract` + 上面那条 grep | 保留 `_support.py:190-194` 的私有写法 → 第二后端全崩 → RED |
| **B-7b 搬走的断言仍在（I-2）** | `tests/contract/test_sqlite_storage_invariants.py` 的 3 个用例存在且通过（名字逐个断言） | `uv run pytest -q tests/contract/test_sqlite_storage_invariants.py` | 把该文件删掉（或改名）→ 断言名字时 RED |
| **B-9 导出/导入往返** | D-7 + V-1/V-2/V-3 | `uv run pytest -q tests/test_backend_transfer.py` | `import` 用新 uuid → D-7 RED |
| **B-9b 没搬走什么必须打印** | §8.5 的**六行**逐字出现（`tokens` 行含 `re-issue`），且由 §8.5 的**行↔表映射**反射生成：`sorted(chain(*(tables for _, tables in NOT_CARRIED_LINES))) == sorted(EXCLUDED_TABLES)` | 同 B-9 | 加一张排除表而不加输出行 → RED；把 `tokens` 行删掉、或删掉其中的 `re-issue` → RED；**把两行并成一行**、或映射里只写 6 张表（漏 `ingest_applied`/`ingest_watermarks`）⇒ 集合断言 RED |
| **B-10 摘要反空洞** | D-1..D-10（§6.7） | `uv run pytest -q tests/test_backend_digest.py` | 见 §6.7 每行 |
| **B-10b identity 两路一致** | §5.2.2 的三项（`preset`/`drivers`/`comparability`）在「只读 Config」与「已建栈」两条路径上相等 | `-k identity` | 从 `Stores.instances` 反推 driver 名 → `custom` 下 RED |
| **B-11 混合栈被族表拒** | `preset="server"` + 跨族 driver ⇒ load 期 `ConfigError`（键名精确）；`preset="custom"` ⇒ 允许但 `doctor` WARN；**且提示文案不含字面量 `sqlite_graph`** | `-k mixed` | 删掉 §4.1.2 的逐实例循环 → 混合栈静默通过 → RED；把提示改回字面量 → P-8 RED |
| **B-12a `STORAGE_MODE` 以文件为准（变体 a 的 bar）** | 文件**存在**且 env 不同 ⇒ 实际构建的是**文件**的 preset，且 WARN **恰好一条**（固定消息 token 在**一次进程启动内**计数）；文件不存在 ⇒ env 生效、无 WARN | `uv run pytest -q tests/test_backend_selection.py -k storage_mode_file_wins` | 恢复 `env_preset` 优先（`config.py:605`）→ 实际后端跟 env → RED |
| **B-12b `STORAGE_MODE` 不再静默（变体 b 的 bar）** | 文件**存在**且 env 不同 ⇒ 实际构建的是 **env** 的 preset **且** WARN 恰好一条 **且** `doctor` 打 `backend from STORAGE_MODE (file says <v>)`；文件不存在 ⇒ env 生效 | `uv run pytest -q tests/test_backend_selection.py -k storage_mode_env_warns` | 删掉那一条 WARN（或让 `doctor` 不报）→ 无 WARN → RED。**注意**：本 bar **不**断言「以文件为准」——那是 B-12a，选 b 时它不存在（§4.4、片 SG-1） |
| **B-13 pgvector 维护动作可达（**首发不跑**）** | `maintain --reindex --confirm` 走到 `REINDEX INDEX CONCURRENTLY` + `VACUUM`；无 `--confirm` 时拒绝 | — | **未跑 ⇒ UNKNOWN** |
| **B-14 已填充 home 的切换守卫（I-1）** | 有数据时 `init --backend X` 拒绝（退出 1，四步序列逐字出现，`config.toml` **字节不变**）；空 home 允许；`--i-have-exported` 允许 | `-k init_backend_guard` | 删掉守卫 → 配置被覆盖 → `config.toml` 的 sha 变化 → RED |
| **B-15 `render_postgres` 规格（首发）** | 输入 `DDLOp` → 期望 SQL 字符串的**表驱动**断言（含 `ON CONFLICT … DO UPDATE` 只更新列举列、`OVERRIDING SYSTEM VALUE`、`JSONB`、`RAISE EXCEPTION`）；**不接 PG** | `uv run pytest -q tests/test_backend_server_spec.py` | 把 `INSERT OR REPLACE` 直译成 `ON CONFLICT DO UPDATE SET *` → 字符串断言 RED |
| **B-16 覆盖率 vs schema（B-4a）** | §6.4.1 的三条集合断言 | `uv run pytest -q tests/test_backend_digest.py -k coverage_vs_schema` | 见 §6.4.1 |
| **B-17 导出前的静默前置** | daemon 在跑（`daemon.lease` + 探活）/ `ingest_pending()` 非空 ⇒ `storage export` 拒绝，退出非零，**不创建输出文件**。**受保护 home 那一支 v3 删除（I-2）**：随 472 的 R2 由驱动继承，届时才加回第三条（U-13） | `-k export_preconditions` | 删掉 `ingest_pending()` 检查 → RED；删掉 daemon 探活 → RED（**两个前置各有一个独立变异**，不能只留一条） |
| **B-18 契约扩张只有一个具名读者（OD-7）** | `EXPECTED_METHOD_COUNTS["MetaStore"] == 52`；`len(COVERAGE["MetaStore"]) == 52`；`COVERAGE["MetaStore"]["list_config_keys"]` 指向 `test_contract_meta.py` 里**存在且通过**的用例；**同一次运行内重新生成**的 `REPORT-method-mapping.md` 含 `## MetaStore (52 methods)`（该文件是**测试体**写出来的，`test_contract_coverage.py:91-114`，所以断言必须与生成器在**同一次调用**里跑，不能读上一次会话残留的文件） | `uv run pytest -q tests/contract/test_contract_coverage.py -k "coverage or report"` + `uv run pytest -q tests/contract/test_contract_meta.py -k list_config_keys` | 从 `COVERAGE["MetaStore"]` 删掉那一行（或把计数留 51）→ `test_every_appendix_b_method_has_a_contract_test`（`test_contract_coverage.py:39-49`）与 `test_reference_method_counts_match_appendix_b`（`:62-71`）RED |

### 10.2 全量 gate（每次都要）

```
pwsh -File scripts/gate.ps1
uv run pytest -q
uv run pytest -q tests/contract
MNEMOSEED_TEST_BACKEND=reference uv run pytest -q tests/contract
# 首发不跑：MNEMOSEED_TEST_BACKEND=server …（未发布，必须 pytest.fail，不是 skip）
```

- **测试隔离**（仓规）：任何 bar 不得碰 `~/.mnemoseed-local`；端口一律 `allocate_spare_port()`（`isolation.py:31-36`）；`eval/corpus-baseline-home` **连打开都不做**（471 的纪律）。
- **`reference` 驱动与服务端 bar 的物理隔离**：`reference` 在 `tests/` 下，**不进** `src/`，因此默认 wheel 里根本不存在（N-3 不被它破坏）。

## 11. 备选方案与取舍（每个重要决定把选项空间摊开）

### 11.1 后端的选择面：`preset` vs 新键 `backend` vs 只靠环境变量

| 方案 | 赢 | 成本 | 判定 |
|---|---|---|---|
| **A 用 `preset`**（本稿） | 零新概念；已有校验/文案/打印路径；已是 boot-scope 非可写键；`custom` 天然承接混合栈 | 「preset」这个词不够直白 | **推荐** |
| B 新顶层键 `backend` | 命名直白 | 立刻产生「backend 与 preset 谁赢」的第二套优先级 | 不推荐 |
| C 只靠 `STORAGE_MODE` | 零文件改动 | 不可审计、不随 home 走、已造成静默覆盖（F-3） | 拒绝 |

- 若 owner 一定要「backend」这个词：把**用户可见名词**叫 backend，**配置键**留在 `preset`，`doctor` 打印 `storage backend: server (preset)`。零成本消解。

### 11.2 纯度谓词：族判定 vs v1 的「显式即非法」 vs 物理禁止混合

| 方案 | 赢 | 成本 | 判定 |
|---|---|---|---|
| **A 族判定**（本稿） | 出厂模板合法；78 个测试文件零改动；`custom` 仍然自由；错误指向精确键 | 需要两张常量表（`DRIVER_FAMILY`/`PRESET_FAMILY`）与一条「未知驱动自成族」规则 | **推荐** |
| B v1 的「有显式覆盖即非法」 | 规则短 | **出厂模板非法**；78 个测试文件全红；把「显式」当「跨族」 | **拒绝（已证伪）** |
| C 物理禁止混合（`custom` 也拒） | 语义最干净 | 收掉既有能力（命名实例 + `custom`），是一次有迁移成本的收紧；且用户手改 TOML 时无法给「这是我要的」留口 | 拒绝（§4.5 已裁「不禁止、不支持」） |

### 11.3 回归 pin：逻辑摘要 vs 纯文件摘要 vs 逐后端两套基准

| 方案 | 赢 | 成本 | 判定 |
|---|---|---|---|
| **A 逻辑导出流摘要**（本稿） | 跨后端可证相等；导出/导入/重冻结**一个**序列化；文件副作用不可能干扰 | 需要导出器（约 20 个读面）+ 反空洞 bar；`hit_count`/`last_hit_at`/`updated_at` 必须显式排除 | **推荐** |
| B 保留 `corpus_digest`，每后端一份基准 | 零新代码 | 「同一份数据」变成「每个后端各自的基准」；server 上基准近乎空转（F-1） | 拒绝 |
| C 直接比 `pg_dump` / `sqlite .dump` | 实现最省 | 是**引擎**的序列化：列顺序/空值/时区一改全变 | 拒绝 |

### 11.4 第二后端：in-repo 参考驱动 vs 等 PG vs 等内嵌 SQLite

| 方案 | 赢 | 成本 | 判定 |
|---|---|---|---|
| **A in-repo `reference` 驱动（dict 支持，service-free）**（本稿，I-7） | **今天就能跑** D-5b / B-2 / 比较器全部 bar；不依赖 OD-1/OD-2/OD-3；把「等 PG」的 bar 从 5 条降到 2 条 | 约 700-900 行测试专用实现（vector/graph/meta 三层）；必须防止它变成「转发给 embedded」（B-2b） | **推荐（强制）** |
| B 第二后端直接上 Postgres | 一次到位 | **本机无法测**（owner 明示）；bar 不可复现 | 不可作为唯一第二后端 |
| C 等内嵌 SQLite（OD-1 未裁） | 可能是默认后端 | 与 OD-1 强耦合；若 OD-1 判 embedded，则一条 D-5 都跑不了 | 保留为 B3，**不**作为唯一第二后端 |

### 11.5 导出/导入 vs 自动迁移

| 方案 | 赢 | 成本 | 判定 |
|---|---|---|---|
| **A 显式导出/导入 + 三步验证**（本稿） | 可中断、可重跑、可验证、源库只读 | 要停工、要有磁盘放中间文件 | **推荐** |
| B 自动迁移 | 用户省事 | 一条静默数据丢失通道 | 拒绝 |

## 12. Owner 决策（逐条作为决定呈现，本席给推荐但不替 owner 决定）

| # | 决定 | 选项 | 本席推荐 | 阻塞什么 |
|---|---|---|---|---|
| **OD-1** | **哪个后端是默认**（由已落地测量裁决，本稿不选） | ① `embedded`（现状） ② `embedded_sqlite`（= 选项 B：SQLite 矩阵 + **精确**扫描，§4.1.1 注） ③ 其他 | **裁决量（全部已落地，v3 补两条否决项）**：site-packages 字节 / 冷启动墙钟 / 每 chunk 磁盘 / recall 基线不变 / 维护成本，**外加**：**(iv) 本仓真实 OR 过滤下不得静默截断**（`vec0`：median 7 of 20、min 0、51/60 short，`C/report.md:148` ⇒ 它**不是合法后端**，M4 会红，不只是「不当默认」）；**(v) 当 golden baseline 的候选必须声明 `VECTOR_SNAPSHOT`**（Chroma 无版本化读，`D/report.md:211-224` ⇒ 可当候选默认，**不可**当基准，§6.1） | 不阻塞工程；阻塞**冻结**与出厂模板行 |
| **OD-2** | server 后端首发形态 | ① 首发进本版 ② 首发但 `--experimental` ③ 不进首发，只冻结契约 | **③（owner 已裁，2026-12-02）** ⇒ §0.1 生效 | **已解除**：B4 片变成「契约预留」；pg 驱动与 B-3/B-13 bar 全部 defer |
| **OD-3** | server 的 profile 过滤策略 | ① `iterative_scan=strict_order` ② 分区 ③ 精确检索 | **①**（②留演进；③只作 oracle） | 阻塞 server 默认实现；**不**阻塞契约面 |
| **OD-4** | 是否为 `hit_count`/`last_hit_at` 付一次契约面扩张 | ① 不付：迁移后归零、摘要排除 ② 付：VectorStore 16→17 + 新契约测试 + `EXPECTED_METHOD_COUNTS` 改 | **①**（KISS；这两个数不是任何 bar 的判据） | 阻塞 §5.5 |
| **OD-5** | 是否允许一个安装并发跑一个以上后端 | ① 不禁止、不支持（现状语义） ② 物理禁止混合 | **①** | 阻塞 §4.1.2 的强度 |
| **OD-6** | 支持的操作系统矩阵 | 现状 `.ps1` + `.sh`；本机 Windows | **默认后端矩阵 = Windows + Linux**；server 矩阵另算（pgvector 在 Windows 需 C++ 工具链，README「Windows」段） | 阻塞安装器文档 |
| **OD-7（已关闭，不再重开）** | **导出要不要为「设置」与「凭据」付一次端口扩张** | **裁决 = 选项③（owner 2026-12-02）**：只加**一个**读方法 `MetaStore.list_config_keys()`（`EXPECTED_METHOD_COUNTS` MetaStore **51 → 52** + 1 条契约测试）⇒ `config` **转正为第 15 族**（§6.4）；`tokens` **仍不导出**、迁移即**重新签发**（§6.4 X-1）。v2 只摊开过 ①/②，③ 由 owner 补入并裁决 | 本席原推荐 ①（KISS）；owner 裁决 ③ ⇒ 按裁决执行：一个方法换掉整张「设置不迁移」清单，凭据面零扩张、零往返断言 | **已解除**（不再阻塞 CLOSABLE）：代价被 §0.4 逐条点名（端口 +1、契约测试 +1、`config` 族转正、`tokens` 打印行含 `re-issue`） |

## 13. 未验证清单（每个数字都写明修复它的那一次测量）

| # | 数字/假设 | 状态 | 修复它的测量 |
|---|---|---|---|
| U-1 | 默认后端每 chunk 磁盘、逐列字节、碎片归因 | **在飞（#476）** | #476 的逐列字节探针（不预占其结论） |
| **U-2** | 内嵌 SQLite 的检索形态与本机延迟 | **MEASURED（2026-12-02 已落地；v3 关账）** | 形态 = **选项 B（矩阵存 SQLite + 精确扫描）**：`backend-compare-20261202/B/report.md:22-27`（top-20 真实过滤 5.09 ms p50 / 5.81 p95、composed recall 6.37 ms p50、204.2 MiB 单文件、write 20 行 1.84 ms）；**`vec0` 形态不合格**：`C/report.md:148`（median 7 / min 0 / 51 of 60 short，无报错）；**Chroma**：`D/report.md:19-23`（2.81 / 91.58 / 123.17 ms）但无版本化读。**仍未测**：1 M chunk 的线性外推（`B/report.md:30`，INFERRED） |
| U-3 | pgvector 的 recall/延迟/索引大小/死元组增长 | `[未验证]`（**本机无 PG**） | 一台 Postgres 17 + pgvector 0.8.x 上跑 B-3 + B-13 |
| **U-3b** | **bge-m3 稀疏向量的非零元个数分布（决定 `sparsevec` 能否建 HNSW：≤1,000 可建、≤16,000 可存）** | `[未验证]`（**F-11 的更正靠它落地**） | 在 `eval/corpus-baseline-home` 的**副本**上取 n≥1,000 条，统计 `len(SparseVector.indices)` 的 p50/p95/max |
| U-4 | `iterative_scan=strict_order` 的扫描放大倍数 | `[未验证]` | B-3 的 `EXPLAIN (ANALYZE, BUFFERS)` + `pg_stat_statements` |
| U-5 | `doctor` 的 dead-tuple WARN 阈值 | `[未验证]`（默认留成配置项） | B-13 的对照组（autovacuum 关/开） |
| U-6 | `psycopg[binary]` 三平台 wheel 可得性 | `[未验证]` | `pip download --only-binary=:all: psycopg[binary]` × 3 平台 |
| U-7 | bge-m3 ONNX 首次取回的字节数与墙钟 | `[未验证]` | 干净 home 的 `init`→`up` 计时 + `cli.py:285-326` 的报数 |
| U-8 | HNSW 建索引在本仓典型库上的耗时 | `[未验证]` | B-13 的建索引计时（带 `maintenance_work_mem` 与库规模） |
| U-9 | `4*dim+8` 之外的 PG 行开销 | **INFERRED** | `pg_total_relation_size` / `pg_relation_size(index)` |
| U-10 | 导出流的规模与耗时（20 万 chunk 量级） | `[未验证]` | `storage export` 在 `eval/corpus-baseline-home` 的**副本**上计时（副本的 config 必须先按 §8.2.1 规则 2d 的 copy procedure 自锚；不自锚时动词按设计**拒绝**，跑不出数字） |
| **U-11** | **§6.4 的 15 个族在真实 home 上的 `counts`（哪些族真的有数据）** | `[未验证]` | 对一份真实 home 的**副本**跑 `storage digest --home <copy>`，记录 `counts`（**同一 copy procedure**：位置键先自锚） |
| **U-12** | **`tests/` 的 78 个「默认 preset + 显式 driver」文件在谓词下是否全为同族** | **部分 MEASURED**（§4.1.3 是字面量计数，不是逐夹具解析） | 片 B0 的 golden corpus（全套 pytest 零夹具改动）——**它就是那次测量**。**v3 补**：它现在同时是「安装期谓词的真实杀伤半径」那一次测量（§4.1.5 最后一条） |
| **U-13** | **`MNEMOSEED_LOCAL_PROTECTED_HOMES` 的实际拒绝语义** | **UNKNOWN-on-472**（v3 新增，I-2） | 472 的 R2（`guard_path()`）落地后，对一份**带该 env** 的 home 跑 `storage export`，断言拒绝且**不创建输出文件**；在那之前 B-17 只有两条前置（§8.1），受保护 home 靠 471 的「连打开都不做」纪律 |

## 14. 与既有冻结面/红线的逐条核对

| 红线 / 冻结面 | 本稿是否触碰 | 依据 |
|---|---|---|
| **verbatim 通道不丢字** | 不碰；反而被 D-4 机械保护 | `stamp.py`；§6.7 |
| **provenance 不可变** | 不碰；`provenance.*` 明确**不许排除**；`history` 的顺序被内容全序钉住（§6.2 第 8 条） | §6.6 |
| **capture neutrality** | 不碰（无新增字段、无新增打分） | — |
| **D5 profile 隔离** | 被 M5 + §7.6 加强 | `ports.py:119` |
| **`Capability` frozen exact list** | **不改**（472 已挡过一次）；`engine_version()`/`artifact_digest()`/`MaintenanceProfile` 是**鸭子方法**，不是 `Capability` 成员 | `ports.py:789-806` |
| **`EXPECTED_METHOD_COUNTS`** | **改动一次且具名**：OD-7 已裁 ⇒ `MetaStore` **51 → 52**（只有 `list_config_keys`，§0.4）；其余不动；OD-4 若选② 才 16→17（未裁，仍是「改就停」） | `method_mapping.py:171-176`；`tests/contract/test_contract_coverage.py:62-71`；`tests/contract/REPORT-method-mapping.md`（生成物，重新生成） |
| **470 冻结字节** | 不改；只提供 re-freeze 输入 | §6.8 |
| **471 的只读纪律** | 继承（导出只在临时副本或被允许的 home 上，§8.1/§8.3） | `471-v2:271` |
| **472 的维护面裁定** | 继承（维护不进 Protocol） | `472:627,841` |
| **仓规：不写 secret 进配置文件 / 不写 secret 进制品** | 由 §4.3（`dsn_env` 只装变量名）与 §6.6（`password_hash` 排除）强制执行 | `secrets/refs.py:1-15` |
| **仓规：fail-open 只属于 hooks** | 存储层明确 fail-closed（§7.3） | — |
| **仓规：hook 不改产品行为 / 本批无产品行为变更** | 本稿不授权工程；所有 bar 都是**新**增断言与**新**增命令面，唯一被改的既有行为是 `STORAGE_MODE` 优先级（F-3），它是**修一个已登记的缺陷**，并在 §4.4 单独标注 | — |
| **仓规：token economy（plumbing 里零模型调用）** | 本设计零模型调用 | §9.4 |

## 15. 一句话

**一个后端是一个取值（`preset`），纯度是「族相等」（不是「没写过 driver」），一个默认是一个字面量（模板里的 `embedded`），「同一份数据」是一个导出流的摘要（`logical_export_digest_v1`），「没搬走的东西」是一张必须打印的清单，服务端的运维现实是一份写进文档的承诺，而首发里服务器后端是一份**签好字的契约**——驱动等测量，测量不来就不发布。**
