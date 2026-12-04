# 设计 59-backend-selection-slices v2 — 分片 / 依赖 / allowlist / stop 规则 / 验收闸

> 版本：**v3（2026-12-02，第二轮 QA 折叠轮）**。v1/v2 为同目录同名文件的旧内容，已被本轮字节覆盖；文件名保持 `-v1`（不新建文件），**正文版本号以本行为准**。本轮只折 QA 第二轮的 B-1 与 I-1..I-6（7 条）+ 7 条 NIT，见 §0 第 11–13 条与主设计 §0.5。**v4（同日第三轮）**：只折主设计 §0.6 的 1 条 BLOCKER（位置键判定）+ 2 条 NIT，见 §0 第 14 条与 W1.7/W0.11；片边界、依赖、allowlist 与 stop 规则不变。
> 状态：**PROPOSAL / DESIGN ONLY / 无门权**。配套主设计：`59-backend-selection-v1.md`（v2 正文；设计面 SHIP-WITH-ADJUSTMENTS；既有回归 pin REDESIGN；OD-7 已裁，见其 §0.4）。
> 声明：本席 solution-architect（只读席位）。**本文件不授权工程**：片内任何 work unit 的执行都需要 owner 显式 start。
> 定位：主设计回答「做什么、为什么」；本文件回答「按什么顺序、动哪些文件、什么算完、什么必须停下」。

## 0. 授权边界（硬）

1. **本批是 PROPOSAL**：独立设计 QA CLOSABLE + owner 批准之前，**不得**派工、不得改产品源码/配置/测试、不得 git 写操作、不得绑 7788/4096、不得写 `~/.mnemoseed-local`、不得改冻结的 450/451/452/460 与 470/471/472 的任何字节。
2. **唯一 oracle**：主设计 §10 的 bar（B-1..B-17 + D-1..D-10 + P-1..P-8）+ `pwsh -File scripts/gate.ps1`。禁止「看起来更快」「doctor 更绿」当验收。
3. **fail-closed**：任何 bar 未跑 / 跑不出 / 变异不变红 ⇒ 该片 UNKNOWN（**不是** PASS），片保持 `UNCLOSABLE`，风险作为 owner 可见项呈报。**降级只改 claim 的措辞，不改「片能否收口」。**
4. **强制发生**：跨后端相等、不可用、覆盖率不等、混合栈被拒、已填充 home 的切换被拒——全部用确定性夹具逼出来。
5. **测试隔离**：任何 bar **不得**碰 `~/.mnemoseed-local`；端口一律 `allocate_spare_port()`（`eval/realcorpus_recall/isolation.py:31-36`）；`eval/corpus-baseline-home` **连打开都不做**（471 的纪律：LanceDB 打开会写 `_versions/latest_version_hint.json`，sqlite `mode=ro` 仍会造 `-shm`/`-wal`）。任何测量先复制到 `%TEMP%\opencode\59-<id>\`。
6. **不预占在飞测量**：#476（逐列字节 / 碎片归因 / 评分态下沉）与并座（内嵌 SQLite + 精确检索）的结论**不得**由本批任何人提前写死；B0/B1/B2/B3 的任何 work unit **不许**依赖 OD-1 的取值。
7. **（v2 新增）OD-2 已裁**：server 半边以**契约预留**形态交付（不发布 `pg_*` 驱动、不写 `[server]` extra）。任何片若需要真 Postgres 才能验收 ⇒ 该 bar **defer 并标 UNKNOWN**，**不许**以「代码看起来对」收口。
8. **（v2 新增）本轮无产品行为变更**：唯一被改的既有行为是 `STORAGE_MODE` 的优先级（F-3 缺陷修复），它在 W0.3 里给**两个变体**由 owner 选；其余全部是**新增**命令面/断言。
9. **（v2 新增）每条 bar 必须有一条命令能单独跑**，且它的实现文件在下面的 allowlist 里；跑不起来 ⇒ 该 bar UNKNOWN。
10. **（v2 折入 OD-7）**：`MetaStore` 只加**一个**读方法 `list_config_keys()`（51→52），`config` 转正为族、`tokens` 仍不导出（主设计 §0.4）。这是本批**唯一**被授权的端口/契约计数扩张；其余方法签名与 `EXPECTED_METHOD_COUNTS` 改动仍触发 S-5。
11. **（v3，B-1）纯度是安装期谓词**：`check_backend_purity` 只在 `load_config`（抛）与 `doctor`（显示）调用，**不在 `factory.build_stores` 里**。任何进程内测试栈一律 `preset="custom"`；`tests/test_registry.py` **不进 allowlist、不改一行**（它的 3 条违规是「谓词越界」的证据，不是「夹具要改」的证据）。
12. **（v3，I-3/SG-1）开工前置**：owner 在 start 授权里**点名 W0.3 的变体**（`a` 文件优先 / `b` env 生效 + WARN）。未点名 ⇒ **本片不 start**；点名后**只跑**对应那条 bar（B-12a 或 B-12b），另一条记为「未实现，不是 bar」，**不得**在报告里写成通过。
13. **（v3，I-4）storage 动词的子进程不继承 `STORAGE_MODE`**：B1 自带这条清理（`env.pop("STORAGE_MODE", None)` + 「preset 来自文件」断言，主设计 §8.2.1 规则 5），**不依赖** W0.3 的取值 ⇒ B0 ∥ B1 仍可并行。
14. **（v4，主设计 §0.6 的 B-1）位置键判定**：规则 2b 从「只探 `path`」改成「按驱动声明的 `LOCATION_KEY`」+ 未声明即拒绝 + **相对值即拒绝** + **声明键之外的位置参数名即拒绝**（`path`/`uri`/`model_dir`）；声明表住 B1 的 `storage/transfer.py`（纯字符串键、不 import 驱动，**不扩 allowlist**）。副本的 config 由**调用方**自锚（规则 2d），**动词永不改写 config**。**B0 一行不动**（`config.py` 不在 B1 的 allowlist 里，也不需要改：`_resolve_storage_paths` 的现状就是被断言的对象，不是待修的东西）。

## 1. 切片总表

| 片 | 目标 | 依赖 | 文件 allowlist（只准动这些） | 验收闸 | 被 OD 阻塞？ |
|---|---|---|---|---|---|
| **B0** | 配置面：`preset` 取值、`BACKENDS`、**后端族纯度谓词（纯函数 + 8 具名用例）**、提示文案去字面量、`STORAGE_MODE`（**变体由 SG-1 点名**）、`init --backend` + **已填充 home 守卫**、模板按后端生成、`doctor` 收集后统一报告、`BackendUnavailable` | 无 | `src/mnemoseed_local/config.py`、`src/mnemoseed_local/cli.py`、`src/mnemoseed_local/storage/ports.py`（**只加** `BackendUnavailable` 一个类）、`tests/test_config.py`（**新 allowlist 条目**）、新 `tests/test_backend_selection.py` | B-1、B-1b、B-5、B-5b、B-11、**B-12a 或 B-12b**（随 SG-1）、B-14、B-10b 的 `identity` 半边 | 否（默认取值待 OD-1，但**机制**与之无关；W0.3 的**变体**由 SG-1 点名，见 §0 第 12 条） |
| **B1** | 摘要与搬运面：`logical_export_digest_v1`、族表、排除集两表、比较器（`comparability`）、导出/导入/`digest`/`identity`/`verify`、**子进程 home 绑定（进程 + 每驱动声明位置键 `LOCATION_KEY` + preset 来源）**、静默前置 | 无（**自含 `STORAGE_MODE` 清理与「preset 来自文件」断言**，不依赖 B0/W0.3，§0 第 13 条） | 新 `src/mnemoseed_local/storage/transfer.py`、`src/mnemoseed_local/cli.py`（**新 `storage` 子命令区段**）、新 `tests/test_backend_digest.py`、新 `tests/test_backend_transfer.py`、新 `docs/zh/eval/backend-golden/`（冻结黄金行）、新 `docs/zh/eval/backend-replay/`（冻结重放脚本）、`src/mnemoseed_local/storage/ports.py`（**只加** `list_config_keys` 一个方法，紧邻 `get_config`）、`src/mnemoseed_local/storage/drivers/sqlite_meta.py`（**只加**该方法的实现）、`tests/contract/test_contract_meta.py`（**只追加**一个用例、不改既有用例与取数路径——与 B2 的「只改取数路径」不重叠）、`tests/contract/method_mapping.py`（**一行** COVERAGE + MetaStore 计数 52）、`tests/contract/REPORT-method-mapping.md`（**生成物**，由 `test_contract_coverage.py` 重新生成） | D-1..D-4、D-5a、D-6、D-7、D-8、D-9、D-10、B-6、B-9、B-9b、B-10、B-16、B-17、B-18 | 否 |
| **B2** | 契约套件后端无关化：去 4 处私有接缝、**把 3 条无端口等价的断言搬到专属文件**、`MNEMOSEED_TEST_BACKEND`、缺后端时 **collection error** | B3（第二后端）| `tests/contract/_support.py`、`tests/contract/conftest.py`、`tests/contract/test_contract_meta.py`（**只改取数路径**）、新 `tests/contract/test_sqlite_storage_invariants.py`（**新 allowlist 条目**）、新 `tests/test_backend_matrix.py` | B-2、B-7、B-7b | 否 |
| **B3** | **in-repo 参考驱动（强制，I-7）**：dict 支持的 vector/graph/meta 三层 + 注册夹具 + 3 个「与 embedded 语义不同」的诚实实现点 | 无（不依赖任何 OD） | 新 `tests/support/reference_stores.py`、新 `tests/support/fake_pg_driver.py`、新 `tests/test_reference_driver.py` | B-2 的第二后端半边、B-2b、D-5b | 否 |
| **B4** | server **契约预留**：`render_postgres` 规格（字符串样例）+ `pg_common` 的探针/typed 错误接口 + 懒加载注册机制 + 「未发布」路径 | B0、B1 | `src/mnemoseed_local/storage/registry.py`（**新 allowlist 条目**）、`src/mnemoseed_local/storage/drivers/__init__.py`（**新 allowlist 条目**）、`src/mnemoseed_local/storage/drivers/_migrations.py`（**只加** `_POSTGRES_KINDS` 规格常量 + 单测，**不写** `render_postgres` 函数体）、新 `src/mnemoseed_local/storage/drivers/pg_spec.py`、新 `tests/test_backend_server_spec.py` | B-5c、B-15 | 否（OD-2 已裁 ③） |
| **B5** | 安装器 + 文档：`-Backend` 透传、as-is 边界、`doctor` 输出样例、用户承诺/不承诺 | B0 | `install.ps1`、`install.sh`、`README.md`、`docs/zh/design/` 新**增补**（不改既有字节） | B-6a、B-6b1、B-6b2、B-6c 的文档半边 | 否 |

**明确不在本批的片**：

- **不做**自动迁移（主设计 §8.1）。
- **不做** `hit_count`/`last_hit_at` 的绝对读接缝（OD-4 默认选①）；若 owner 改选②，它是一张**新片**（改 Protocol + `EXPECTED_METHOD_COUNTS` 16→17 + 新契约测试）。
- **不做** `list_tokens`：`tokens` 仍在导出之外（模型无 `token_hash`、凭据不导出、迁移 = 重新签发；主设计 §0.4）。`list_config_keys` **不再是「不做」**：OD-7 已裁，它由 B1 交付（§1 表），是本批**唯一**被授权的端口扩张（`MetaStore` 51→52 + 1 条契约测试）。
- **不做** `pg_*` 驱动实现、`render_postgres` 函数体、`[server]` extra 的实际可用性（OD-2 ③）。
- **不做**多租户/分区（OD-3 的选项②）。
- **不做**混合栈的物理禁止（OD-5 建议「不禁止、不支持」）。

## 2. 每片 work units

### B0 · 配置面

- **W0.1** `PRESETS` 增加 `server`（与待 OD-1 的第二内嵌项）；`DEFAULT_PRESET` **不改**（OD-1 未裁前保持 `"embedded"`，`config.py:51`）；`BACKENDS = tuple(PRESETS) - {"custom"}`。
- **W0.2** **纯度谓词**（主设计 §4.1.2）：`BACKEND_LAYERS`、`DRIVER_FAMILY`、`PRESET_FAMILY`、`driver_family()`、`check_backend_purity()` —— **一个模块常量 + 一个纯函数**，调用点**两处同源**（v3，B-1）：`load_config`（返回前，**抛** `ConfigError`）与 `doctor` 的 storage 段（**显示**，不抛）。**`factory.build_stores` 里没有这个调用**——v2 的「三处同源（`factory.py:85`）」就是本轮 BLOCKER：`tests/test_registry.py:151,168,187,203,228` 直调建栈，`_full_config()` 是 `preset="embedded"` + `fake_*`（`:98-107`）。
  **禁止**两处各写一份判断。**禁止**把「有没有显式 driver」当判据（v1 的证伪在此）。
  **`tests/test_registry.py` 不在本片 allowlist 里，也不许动**：进程内测试栈一律 `preset="custom"`，直拼 `Config(...)` 的夹具本就不是安装（主设计 §4.1.5 的「load 期开火半径 = 0」实测）。
- **W0.3** `STORAGE_MODE` 语义（主设计 §4.4）——**两个变体，owner 在 start 时点名（SG-1，§0 第 12 条）；未点名不 start**：
  - **W0.3a（推荐）**「文件优先 + WARN」：配置存在时 env **不生效**，WARN 恰好一条。**这是一处行为变更**（F-3 的唯一真修复），必须由 owner 在 start 时点名批准。→ 对应 **B-12a**。
  - **W0.3b（保守）**「env 生效但 WARN」：保持今天的优先级（`config.py:604-608` 原样），只加一条 WARN + 让 `doctor` 打 `backend from STORAGE_MODE (file says X)`。**零行为变更**，但静默回退通道**没有堵死**。→ 对应 **B-12b**。
  - **bar 的归属是排他的**：选 a ⇒ B-12a 实现并翻红，B-12b 记为「未实现，不是 bar」；选 b ⇒ 反之。**不允许两条同时存在**（否则又回到 v2「写死变体」的错误）。
  - **`tests/test_config.py:41-47` 跟着变体走**：选 a ⇒ 改为「无配置文件时才生效」（本批**唯一**允许被语义修改的既有配置用例）；选 b ⇒ **原样不动**。
  - 无论哪个变体：**不改** `preset` 键名、不改既有错误文案；`tests/test_config.py:57-60`（`STORAGE_MODE=nope` 报 `config[STORAGE_MODE]`）在两个变体下都必须保持绿。
- **W0.4** `init --backend <name>`：`cli.py:2551-2559` 加可选参数（`choices=BACKENDS`）与 `--i-have-exported`；无值时若 `sys.stdin.isatty()` 进入 §9.4 单问向导，非 TTY 按「未传」处理。
- **W0.5** **已填充 home 守卫（I-1，主设计 §4.2.2）**：`_backend_counts(config)`（`Page(0,1).total` 逐族）+ 五情形表 + 四步序列**逐字** + `--i-have-exported` 的 audit 行。**顺序**：读旧配置 → 建旧栈 → 计数 → 再写。写前备份原文件字节（`store` 侧不做，`cli` 侧 `read_bytes()` 留存），写后回读失败则恢复。
- **W0.6** `_backend_config_toml(backend, *, dsn_env)`：以 `default_config_toml()` 为基，**只改三处**（`preset` 行、`[storage.graph.instances.isolated].driver`、server 的三层 `dsn_env`）。**禁止**追加 `_SETUP_MODE_BLOCK` 形态。
- **W0.7** **提示去字面量（F-14）**：`config.py:743-748` 与 `cli.py:698-703` 的 `sqlite_graph` 字面量改为由 `PRESET_FAMILY`/`DRIVER_FAMILY` 派生。
- **W0.8** `doctor` 重构（I-5 / F-18）：storage 失败**不 return**；三态 `checks`（`True`/`False`/`None`）+ 依赖 `stores` 的检查各自 `None`；末尾单一 `return`。
- **W0.9** `BackendUnavailable`（`ports.py`，与既有 6 个并列）+ 三个产生点（主设计 §4.6 表）。
- **W0.10** 测试：`tests/test_backend_selection.py`（B-1、B-5、B-5b、B-11、**B-12a 或 B-12b**、B-14）+ `tests/test_config.py` 的 P-1..P-8 + W0.11 的反向守门用例。
- **W0.11（v3，B-1 的验收补充）**：`check_backend_purity` 的 8 条具名用例（P-1..P-8）全部**直接调纯函数**，不经过 `build_stores`；再加一条**反向守门**用例 `test_purity_is_not_called_by_build_stores`——用 `monkeypatch` 把 `config.check_backend_purity` 换成一个「被调用就 fail」的桩，然后对**合法**配置（含 `preset="embedded"` + 出厂模板）调 `build_stores`，断言它**没有**被调用。**这是「安装期谓词」这句话唯一的机械证据**，也是 B-1 不再复发的唯一保险。**并且（v4，NIT-1）同一个用例必须再加一行结构断言** `assert "check_backend_purity" not in vars(storage.factory)`：`storage/factory.py:16` 是具名直接 import（`from mnemoseed_local.config import LAYER_TYPES, Config`），`monkeypatch` 只改 `config` 模块的绑定，桩**永远不会被查问**；结构断言才是「调用不在建栈里」的机械证据，两条都过才算过。
- 验收：`uv run pytest -q tests/test_backend_selection.py` 全绿 + 全部变异红；`uv run pytest -q tests/test_config.py` 全绿；**全套 `uv run pytest -q` 零夹具改动**（golden corpus，U-12）——它同时是「**安装期谓词的真实杀伤半径**」那一次测量（v3）：谓词现在只对 `load_config` 开火，若某夹具把跨族 driver 写进 TOML 并 `load_config`，它就在这里翻红，然后走 S-7；`pwsh -File scripts/gate.ps1` 绿（`config.py`/`cli.py` 是大文件，注意 `disallow_untyped_defs`，`pyproject.toml:65-74`）。
- **禁止**：不改 `LAYER_TYPES`；不改 `layer_instances()` 的优先级语义（`config.py:494-532`）；不把 `preset` 注册进配置写；不动 `install.ps1`（那是 B5）；不改 `ChunkStamp`/`GraphNode`；**不改 `tests/test_registry.py`**（B-1：它的 3 条违规是证据，不是待修夹具）。

### B1 · 摘要与搬运面（本批的核心）

- **W1.1** 新模块 `storage/transfer.py`，**只依赖端口**（`Stores`/`build_stores`，`factory.py:33-82`），**不许** import 任何具体驱动类。
- **W1.2** 族定义 `FAMILIES: tuple[Family, ...]`（主设计 §6.4 的 15 行，含 OD-7 转正的 `config`）：`Family(name, table, reader, sort_key, model, excluded)`；`reader` 是「对端口的一次调用**或**一组调用的组合」；**禁止**任何后端专有读（`_table`、`_conn`、`rowid`）。
- **W1.3** 常量：`EXCLUDED_FIELDS`（`dict[family, frozenset]`）+ `EXCLUDED_TABLES`（`tuple`）——**两张表，不是一张**（B-3 第三项）。**一个模块常量，两处引用**（导出器与 D-1/B-16 测试）。
- **W1.4** `export(stores, *, quiescent: bool) -> Iterator[str]`：头行（§6.5.1 固定键集）+ 按 §6.2 块顺序与排序键产行；浮点量化 + `allow_nan=False`；`provenance.history` 按内容全序；**每块首行带 `count` 且与块内行数一致**。
- **W1.5** `digest(stream) -> str`、`compare(a, b)`（§6.5.2 的 `PRECONDITIONS` + `comparability` 规则，**只写一次**）。
- **W1.6** `import_(stores, stream, *, into_empty_only=True)`：先 `migrate()`，逐族一事务，id 原样（含自增主键），`needs_reconcile=True` 的 chunk 追加一次 `update_chunk_state`（§8.2.3），`RefusedNonEmptyTarget`。
- **W1.7** CLI：`storage export|import|digest|identity|verify`。**每个动词以子进程运行**，`MNEMOSEED_LOCAL_HOME=<--home>` 在 import 之前设置，并在子进程入口 `assert Path(CONFIG_DIR) == Path(home)`（§8.2.1 规则 1–2）。**四条补充（v3 的 2b/2c/5 + v4 的 2d），缺一条该片 UNCLOSABLE**：
  - **规则 2b（I-1；v4 改写，逐字以主设计 §8.2.1 2b 为准）**：`load_config` 之后、**`build_stores` 之前**（构造函数会建库/建目录），对**每个实例的声明位置键**判定，四条缺一不可：
    (i) `LOCATION_KEY = {"lancedb_embedded": "uri", "sqlite_meta": "path", "sqlite_graph": "path", "sqlite_vec_exact": "path", "bge_m3_onnx": "model_dir"}`，按**驱动**取键，**不硬编码 `path`**；驱动不在表里且不在 `NO_LOCATION_DRIVERS`（首发只有 `synthetic`）⇒ **拒绝**（fail-closed）；
    (ii) 有值时必须是**绝对路径**（相对值按**进程 CWD** 解析，动词不控制 CWD）且 `resolve()` 落在 `home.resolve()` 之下，否则 `StorageHomeMismatch`；
    (iii) 该实例不得出现声明键**之外**的位置参数名（`LOCATION_PARAM_NAMES = {path, uri, model_dir}`）——向量层写 `path` 会被 `**kwargs` 吞掉（F-21）；
    (iv) 判据一律 `resolve()` + `is_relative_to`，不做字符串前缀比较。
    声明表放在新模块 `storage/transfer.py`（B1 自己的文件），放这里而不是驱动里：改 4 个驱动文件不在本批 allowlist 内。**只住子进程入口，不搬进 `load_config`**（`tests/test_daemon_reinforce_async.py:88-95` 用 tmp_path 绝对路径 + `load_config`，搬进去全红）。
  - **规则 2c（I-1）**：`server` preset 没有 `path`，它的绑定对象是 **`dsn_env` 指向的 DSN 值**；规则 2b 跳过，机械证据是「`dsn_env` 变量名来自目标 home 的 config.toml」+「头里 `corpus_identity.kind="database"`」。`pg_*` 因此**不进** `LOCATION_KEY`，也**不许**为了让 2b「也能 assert」而进 `NO_LOCATION_DRIVERS`。
  - **规则 2d（v4，B-1 的第二半）**：动词**永不改写任何 `config.toml`**；副本里位置键解析到 home 之外 ⇒ 按 2b 拒绝（退出非零、**不创建输出文件**、不做 I/O）。**明确不做**「子进程把副本 config 的位置键改写成副本路径」——`connect()` 会把不存在的路径**建成**空 store，把可拒绝的错误换成空转的通过，且一个标称只读的动词去写用户 config 违反 §8.3。**copy procedure（唯一被允许的复制形态，U-10/U-11 都用它）**：复制到 `%TEMP%\opencode\59-<id>\home\` 后，把副本 `config.toml` 的三个位置键改成指向副本的**绝对路径**（`<copy>/chunks.lance`、`<copy>/meta.db`、`<copy>/graph.db`、`<copy>/isolated.db`、`<copy>/models/bge-m3`），并把改写后的 config 打进报告；由**测量脚本**做。
  - **规则 5（I-4）**：子进程 env **删除** `STORAGE_MODE`（`env.pop("STORAGE_MODE", None)`，不是设空串），并断言 `config.preset == toml.get("preset", DEFAULT_PRESET)`（preset **来自文件**）。这是 B1 自带的，**不依赖 SG-1 的变体**。
  - **命名消歧（保留 v2 原文）**：既有 `mnemoseed_local/importer/` 是「宿主历史导入」，与本面的「存储搬运」**不是一件事**；本面动词统一挂在 `storage` 子命令下。
- **W1.8** 静默前置（§8.1）：daemon 在跑（`daemon.lease` + 探活）/ `ingest_pending()` 非空 ⇒ 拒绝且**不创建输出文件**。**第三条（`MNEMOSEED_LOCAL_PROTECTED_HOMES`）v3 删除（I-2）**：该变量在 `src/`/`tests/`/`eval/` **零命中**、无生产者，写进 bar 就是永绿的假见证；改为 **U-13（UNKNOWN-on-472）**，472 落地 R2 后由驱动**继承**该拒绝（`storage export` 打开的是同一个 `connect()`，不新增第二个读者）。
- **W1.9** 冻结数据：`docs/zh/eval/backend-golden/<family>.jsonl`（D-2b 的黄金行，**由夹具生成一次后冻结并提交**）与 `docs/zh/eval/backend-replay/<name>.json`（V-3 的脚本）。二者都是**受控数据**，实现里**不许**现编。
- **W1.10** `storage verify`：两次 **独立子进程** digest + 一个只吃两份头的**纯比较器**（§8.2.1 第 4 条）。**禁止**单次调用内比较两个 home（v1 的形态）。
- 验收：D-1..D-4/D-5a/D-6..D-10 全绿 + 全变异红；`export→import→export` 在三处摘要上自洽；`digest` 对 `eval/corpus-baseline-home` 的**副本**跑一次并记时长（U-10），**副本必须先按主设计 §8.2.1 规则 2d 的 copy procedure 把三个位置键改成指向副本的绝对路径**（不自锚时动词按设计**拒绝**，跑不出数字）；B-6 的 (d)/(e)/(f) 三个位置键子项全绿 + 各自变异红。
- **禁止**：**不改** `manifest.py`、`corpus.py`、`realcorpus_recall/cli.py`；**不新增**端口方法（**唯一例外**：`list_config_keys`，OD-7 已裁）；**不改** `EXPECTED_METHOD_COUNTS`（**唯一例外**：MetaStore 51→52，与上一句是同一次改动）；**不写**任何后端专有代码；**不许**在需要 P1 复现的 home 上跑 export。

### B2 · 契约套件后端无关化

- **W2.1** `_support.build_stack(tmp_path)` 取代 `build_embedded`（`_support.py:61-69`），按 `MNEMOSEED_TEST_BACKEND ∈ {embedded, reference}` 分派；**未知取值 / `server` ⇒ `pytest.fail`（collection error），绝不 skip**。
- **W2.2** 去私有接缝（F-6）：`write_turn_chunk`（`:174-194`）改走 `upsert_chunk` 携带 `turn_start/turn_end`；`raw_chunk`（`:197-200`）改走端口读。
- **W2.3** **`raw_meta_row` 的三条强断言搬走（I-2）**：`tests/contract/test_sqlite_storage_invariants.py`（新文件）保留 `token_hash` 落盘、`revoked` 列、FK cascade 三条**裸行**断言；`tests/contract` 只留**弱等价**（`delete_profile`/`revoke_token` 后 `authenticate_token` 为 `None`），并在 `_support.py` 的迁移注释里写死「**这是能力损失，不是等价替换**」。
- **W2.4** 每个契约测试文件去掉对具体 driver 类的 import（`_support.py:19-23`）；测试模块**不得**直接 `from …drivers.… import`。
- **W2.5** `tests/contract/conftest.py` 加 autouse 断言：本 session 的 `stack.backend` 等于请求的 `MNEMOSEED_TEST_BACKEND`。
- **W2.6** `tests/test_backend_matrix.py`：B-2 的矩阵入口（`-k` 分档，避免每条 bar 起两个栈）。
- 验收：`MNEMOSEED_TEST_BACKEND=embedded` 与 `=reference` 两条命令各自全绿；**B-7b** 的用例名断言通过。
- **禁止**：不改任何断言的**行为语义**（只改取数路径，**除** W2.3 明列的搬迁）；不改 `test_schema_freeze.py` 的 A.1 23 列清单。**（A.1 清单已由 #481 S3 改为 18 列 + 否定断言，见 `481-storage-kernel-v5-delta.md:24` 与 `481-storage-kernel-v8-delta.md`；本行保留为当时的约束记录。）**

### B3 · in-repo 参考驱动（**强制，I-7**）

- **W3.1** `tests/support/reference_stores.py`：`ReferenceVector`/`ReferenceGraph`/`ReferenceMeta`，dict 支持、**无外部服务**、无文件、无网络；`info.name = "reference_*"`；`capabilities()` 如实申报（`VECTOR_METADATA_FILTER`/`META_TRANSACTION`/`GRAPH_VERSION_CHAIN`/`GRAPH_EDGE_LIST`/`VECTOR_SNAPSHOT`），**不申报** `EMBED_*`（用 `synthetic_embedder`）。`ReferenceMeta` 必须同签实现 `list_config_keys()`（OD-7，主设计 §0.4），否则 `MNEMOSEED_TEST_BACKEND=reference` 的契约套件在 `test_contract_meta.py` 处红。
- **W3.2** **它必须真的不同（B-2b）**：至少三处与 embedded 的实现事实不同，各有断言——(a) `snapshot_read` 用版本号而不是「同一文件的一次读」；(b) `invalidate` **保留**历史 `updated_at`（正好是 F-8 的反面，用来证明摘要排除是必要的）；(c) `list_chunks` 真做偏移分页（embedded 的分页行为由 lance 决定）。**禁止**把三处转发给 embedded。
- **W3.3** 注册夹具：`DRIVER_REGISTRIES[layer].add(cls)` 在 conftest 里完成，**不进** `src/`、**不进** 默认 wheel（N-3 不被破坏）。
- **W3.4** `tests/support/fake_pg_driver.py`：模块顶部 `import a_module_that_does_not_exist`，只用于 B-5c。
- 验收：`tests/test_reference_driver.py` 全绿（三层最小冒烟）；`MNEMOSEED_TEST_BACKEND=reference uv run pytest -q tests/contract` 全绿（与 B2 联动）。
- **STOP**：若 `reference` 驱动需要改 `src/` 才能跑通契约 ⇒ 停（那说明契约套件仍有后端假设，回 B2 补）。

### B4 · server 契约预留（OD-2 ③）

- **W4.1** `pg_spec.py`：`_POSTGRES_KINDS`（`_migrations.py:99-104` 的镜像）+ 7 项方言差异的**字符串样例表**（`DDLOp` → 期望 SQL）。**不写** `render_postgres` 函数体；样例表是**规格**，用表驱动断言钉住。
- **W4.2** `pg_common` 的**接口**：DSN 解析（`dsn_env` → 值，缺则 `BackendUnavailable`）、有界探针（`connect_timeout=5`/`statement_timeout=5000`）、`extversion` 读。**探针本体**用 `socket.create_connection` 语义（无 `psycopg` 也能测：连一个关闭端口必须 raise）。
- **W4.3** 懒加载注册（主设计 §5.7 方案 A）：`registry._LAZY_MODULES` + `_load_lazy()` + `ImportError → BackendUnavailable`；**首发表为空**（`pg_*` 不在表里 ⇒ `UnknownDriverError`，而「未发布」消息由 `preset=="server"` 预检给出）。`drivers/__init__.py` **不** import `pg_*`。
- **W4.4** 「未发布」路径：`init --backend server` 退出码 2 + 说明行；`up` typed 失败；`MNEMOSEED_TEST_BACKEND=server` ⇒ `pytest.fail("backend not published in this release")`。
- **W4.5** **不写** `pyproject.toml`（`[server]` extra 与 OD-2 翻转一起进）；**不改** `dependencies`。
- 验收：`uv run pytest -q tests/test_backend_server_spec.py` 全绿 + 变异红；`tests/test_backend_selection.py -k backend_unavailable` 覆盖 B-5b/B-5c。
- **STOP**：任何 work unit 需要真 Postgres 才能验收 ⇒ **defer 并标 UNKNOWN**（B-3/B-13 已在 defer 清单里）。

### B5 · 安装器 + 文档

- **W5.1** `install.ps1` / `install.sh`：新增可选 `-Backend <name>`，**缺省不透传**（保持 `install.ps1:541-543` 的现状形态）；**不**探测、**不**安装后端依赖。
- **W5.2** 用户文档：承诺/不承诺（主设计 §7.7）、**「首发里 server 是预留契约」**（§0.1）、server 的运维面（vacuum/REINDEX）、「备份 home 在 server 后端上无效」。
- **W5.3** as-is 边界文档（仓规要求的诚实边界）：不可迁移字段（`hit_count`/`last_hit_at`/`updated_at`）、**不迁移的表清单（`tokens`/`dream_token_ledger`/ingest 三项/`reconciliation_receipts`/`outbox` 尾部/`score_pool`）与 `tokens` 的「迁移后重新签发」步骤**（`config` 已转正为导出族，不再在此列）、`custom` 混合栈「不禁止不支持」、`manifest._EMBED_BY_PRESET` 与本设计**刻意分叉**、本机无法测 PG、首次 `up` 会取回 ONNX 制品（N-2′）。
- 验收：`pwsh -File scripts/gate.ps1` 绿；文档只**追加**新段（不改既有字节）；`-DryRun` 路径（`install.ps1:64-66`）可打印新开关的计划行。

## 3. bar → 片映射（一张表看清谁负责翻红）

| bar | 归属片 | 需要 PG？ | 首发可跑？ |
|---|---|---|---|
| B-1 / B-1b / B-5 / B-5b / B-11 / B-14 | B0 | 否 | **是** |
| **B-12a 或 B-12b**（**排他**：随 SG-1 点名的变体，另一条记为「未实现，不是 bar」） | B0 | 否 | **是** |
| B-5c / B-15 | B4 | 否 | **是** |
| D-1..D-4 / D-5a / D-6..D-10 / **B-6（含 v4 的 (d)(e)(f) 位置键子项；主设计 §10.1 已有独立行）** / B-9 / B-9b / B-10 / B-16 / B-18 | B1 | 否 | **是** |
| B-17（**两条前置**：daemon 在跑 / `ingest_pending()` 非空；受保护 home 那条改成 U-13） | B1 | 否 | **是** |
| B-10b（`identity` 两路一致） | B0（`preset`/`drivers`）+ B1（头） | 否 | **是** |
| B-2 / B-2b / B-7 / B-7b | B2（+B3 提供第二后端） | 否 | **是** |
| D-5b（跨后端） | B1 + B3 | 否 | **是** |
| B-3 / B-13 / D-5c | — | **是** | **否 ⇒ UNKNOWN（OD-2 ③）** |
| B-6a / B-6b1 / B-6b2 / B-6c | B5（+B0 的 `init` 半边） | 否 | **是** |

## 4. stop 规则（触发即停，不许「再试一次」）

| # | 条件 | 动作 |
|---|---|---|
| S-1 | 任何一个 bar 的变异**不变红** | 该片 UNKNOWN → **UNCLOSABLE**，回设计（不是「再看一眼」） |
| S-2 | 任何一步需要「跳过测试才能绿」 | 停；缺口写进报告，不许用 `skip` 掩盖（`server` 必须 `fail`，不是 `skip`） |
| S-3 | D-5b 失败（两后端摘要不等） | 停；**不许**把差异加进排除集来「消除」它（那正是 D-8 要抓的行为） |
| S-4 | 任何片需要动 allowlist 之外的文件 | 停；回本文件更新 allowlist 并经设计复判（不许「顺手」） |
| S-5 | 任何片发现必须改 `Capability` 成员或 `EXPECTED_METHOD_COUNTS` | 停；那是 OD-4/新片，不是顺手改。**唯一例外**：OD-7 已裁的 `MetaStore` 51→52 属 B1（一次、具名，§0 第 10 条 + B-18） |
| **S-6（v2 重写）** | **任何片想在断言里新写一个 `preset` 字面量** | 停。**v1 的 S-6 在今天已经是假的**：`preset = "embedded"` 字面量至少在 `config.py:948`（模板）、`cli.py:351`（`up` 的文案分支）、`manifest.py:66`（`_EMBED_BY_PRESET`）、5 个 eval harness 夹具（`eval/harness.py:422`、`bridge_harness.py:160`、`bridge_sweep.py:107`、`recall_harness.py:209`、`rescue_harness.py:43`、`warm_harness.py:81`）共 **9 处 src 命中**，另有数十处测试。⇒ 新规则：**断言可以引用 `DEFAULT_PRESET` 常量或模板输出，不得新写一个字面量**；已有字面量**不**在本批清理（那是另一批），但**不许增加**（B-1b 里加一条 `git grep` 计数不增的断言） |
| **S-7（v2 新增）** | 纯度谓词落地时，**除** `config.py`/`cli.py`/`tests/test_config.py`/新增测试外的任何文件必须改夹具才能让套件转绿 | 停；回设计复核 `DRIVER_FAMILY`/`PRESET_FAMILY`（极可能是把合法驱动漏登记成自己的族）。**禁止**顺手改夹具 |
| **S-8（v2 新增）** | `reference` 驱动为了跑通契约而需要改 `src/` | 停；说明契约套件仍有后端假设，回 B2 补接缝 |
| **S-9（v2 新增）** | 任何 bar 在首发里需要真 Postgres | 停；该 bar **defer + UNKNOWN**，不许降级成「代码审读过」 |
| **S-10（v3 新增，SG-1 的守门）** | B0 开工时 owner **没有点名** W0.3 的变体（a/b） | **不 start**。变体没点名就去实现 `STORAGE_MODE` 语义，等于让实现者替 owner 做决定，且会让 B-12 那一条 bar 变成「选了才知道满不满足」的空条 |
| **S-11（v3 新增，B-1 的守门）** | 为了让套件转绿而需要改 `tests/test_registry.py`（或任何直调 `build_stores` 的夹具） | 停。那是「谓词又跑到建栈里去了」的信号：回主设计 §4.1.2 的调用点表，**删掉那个调用**，不许改夹具 |

## 5. denylist（**任何片都不许动**）

- `docs/zh/design/450-*`、`451-*`、`452-*`、`460-*`、`470-*`（仓内已不在）、`471-*`、`472-*` 的既有字节；
- `src/mnemoseed_local/eval/realcorpus_recall/manifest.py`、`corpus.py`、`cli.py`、`isolation.py`（P1 保留原义；B1 只在**新**模块里加 P2；`_EMBED_BY_PRESET` **刻意不改**，见 §6.5.1）；
- `src/mnemoseed_local/storage/ports.py` 的 `Capability` 枚举与 `DEGRADATION_TABLE`（`ports.py:789-806,858-924`）——**唯一例外**：B0 允许在其后**新增** `BackendUnavailable` 类（不改既有类）；
- `src/mnemoseed_local/storage/ports.py` 的**任何方法签名**（**唯一例外**：B1 只加 `list_config_keys` 一个方法；OD-4 的 `chunk_state` 仍不许）；
- `tests/contract/method_mapping.py`（`COVERAGE` 与 `EXPECTED_METHOD_COUNTS`）——**唯一例外**：B1 为 `list_config_keys` 加一行 COVERAGE 并把 MetaStore 计数改成 52；
- `tests/contract/test_contract_*.py` 的**断言语义**（B2 只许改取数路径，**除** W2.3 明列的搬迁到新文件）；
- `pyproject.toml`（首发：`[server]` extra 与 OD-2 翻转一起进）；
- `~/.mnemoseed-local/`、`eval/corpus-baseline-home/`、`org/` 下的任何文件。

## 6. 并行与冲突（本席对并行计划的检查，AGENTS.md 要求）

| 片对 | 文件面重叠 | 结论 |
|---|---|---|
| B0 × B1 | `ports.py` **同一文件不同区段**（B0 加 `BackendUnavailable` 类，B1 加 `list_config_keys` 方法）、`config.py`/`cli.py` 不重叠（B0 动 init/doctor 区，B1 动**新** `storage` 子命令区） | **可并行**：`cli.py` 与 `ports.py` 都是同一文件 → 要求**不同区段 + 不同测试文件**；若两人同时改 `build_parser`（`cli.py:2543`）则**串行**。建议：B0 先落 `init`/`doctor` 参数与 `BackendUnavailable`，B1 后加 `storage` 子命令与 `list_config_keys` |
| B0 × B3 | 无 | 可并行 |
| B1 × B3 | 无（B1 走端口；B3 只加 `tests/support/`），但 `ReferenceMeta` 要同签实现 B1 新增的 `list_config_keys` | 可并行（B3 先落地才能跑 D-5b）；方法名以 B1 的 Protocol 为准，B3 **不许**自造第二个读者 |
| B1 × B4 | 无（B1 只走端口；B4 只动驱动/registry/规格） | 可并行；**B4 的 `identity` 形状依赖 B1 先定头字段** |
| B2 × B3 | 无（B2 动 `tests/contract`；B3 动 `tests/support`） | **串行**：B2 的验收需要 B3 已落地 |
| B0 × B5 | 无 | 可并行，但 B5 的 `-Backend` 透传要等 B0 的参数名冻结 |
| B0 × B2 | 无 | 可并行 |
| B1 × B2 | `tests/contract/test_contract_meta.py` 同一文件（B1 **只追加**一个用例，B2 只改既有用例的取数路径） | **可并行**，但同一文件 → 同一 PR 前必须互相 rebase；若与 B2 的改写落在同一函数 ⇒ **串行**（B2 先落） |
| B2 × B4 | `tests/` 不同目录 | 可并行 |
| B5 × 任何 | `install.*`/`README` 独占 | 可并行 |

**并行建议**：**B0 ∥ B1 ∥ B3** 三片起步（B0 与 B1 在 `cli.py` 上切区段）→ B2 接 B3 → B4 独立一条线（不需 PG）→ B5 收尾。

## 7. 交付物与报告落点

- 每片完成报告**只报数字与结论**，格式照 `org/templates/agent-report.md`：conclusion → assumptions → evidence（file:line / 命令 / 输出片段）→ 关键来源时效 → risks & counterarguments → confidence → recommendation。
- `[未验证]` 项**不许**在报告里被写成结论；引用外部文档必须带访问日期（pgvector README **2026-12-02** 取）。
- 任何测量写临时目录（`%TEMP%\opencode\59-<id>\`）并把路径写进报告；**不许**写 `eval/` 下除 owner 指定 slug 之外的任何文件。
- **`server` 半边的报告必须有一节「未测清单」**：逐条列出被 defer 的 bar 与它需要的环境（B-3/B-13/D-5c + U-3/U-3b/U-4/U-8）。**这一节为空 = 报告不合格。**

## 8. v2 相对 v1 的 allowlist 变化（一表看完）

| 文件 | 变化 | 理由 |
|---|---|---|
| `tests/test_config.py` | **新增** | P-1..P-8 的住所；6 个「显式 driver 在默认 preset 下生效」的既有断言是「同族合法」的证人（B-1） |
| `tests/contract/test_sqlite_storage_invariants.py` | **新增（新文件）** | 接住 3 条无端口等价的强断言（I-2），并让 B-7b 能断言它们仍存在 |
| `tests/support/reference_stores.py` | **新增（新文件）** | 强制 in-repo 第二后端（I-7） |
| `tests/support/fake_pg_driver.py` | **新增（新文件）** | 让 B-5c 的变异是**真实模块**而不是 `monkeypatch`（I-6） |
| `src/mnemoseed_local/storage/drivers/sqlite_meta.py` | **新增（受限）** | `list_config_keys` 的实现（只读键枚举，`sqlite_meta.py:588` 起的 config 段） |
| `tests/contract/test_contract_meta.py` | **新增（只追加）** | `list_config_keys` 的契约测试（OD-7）；既有断言语义不动 |
| `tests/contract/method_mapping.py` | **新增（受限）** | 一行 COVERAGE + `EXPECTED_METHOD_COUNTS["MetaStore"]` 52 |
| `tests/contract/REPORT-method-mapping.md` | **新增（生成物）** | 由 `test_contract_coverage.py` 重新生成，不手改 |
| `src/mnemoseed_local/storage/registry.py` | **新增** | 懒加载表 + `_load_lazy`（I-6） |
| `src/mnemoseed_local/storage/drivers/__init__.py` | **新增** | 约束「不 import `pg_*`」（I-6） |
| `src/mnemoseed_local/storage/drivers/_migrations.py` | **新增（受限）** | 只加 `_POSTGRES_KINDS` 规格常量（不写渲染器） |
| `src/mnemoseed_local/storage/ports.py` | **新增（受限，两段）** | 只加 `BackendUnavailable` 一个类（B0，类区）与 `list_config_keys` 一个方法（B1，Protocol 区） |
| `pyproject.toml` | **移出 allowlist** | OD-2 ③：首发不声明 `[server]` extra（D-1 的「不改依赖」因此更强） |
| `tests/test_registry.py` | **明确不加**（v3，B-1） | 它的 3 条违规是「谓词越界」的证据；改它等于删证据，并让 S-7/S-11 永远无法再对真实套件开火 |
| `src/mnemoseed_local/storage/factory.py` | **明确不加**（v3，B-1） | 纯度**不**在建栈处调用；本批对 `factory.py` 零改动 |
| `install.ps1`/`install.sh`/`README.md` | 不变（B5） | — |
