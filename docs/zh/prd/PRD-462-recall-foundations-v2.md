# 真实语料召回评测与执行态检索 · v2

## A1 输入核验（本次冻结）

- #539 仅限诊断评测。
- 输入为 `--home` 指向的现有副本，或由 `--source` 制得的副本。守护进程只在独立工作副本启动。
- 校验树、配置与现场模型身份。保留四字段清单，另记被测代码版本或 `unknown`。`copy` 明示 `--pin` 且不可覆盖。
- 只认可预置 v1 整集与逐条摘要。UTF-8 紧凑 JSON 按键排序，只去除当前对象的 `frozen_sha256`。草稿须显式 `--ad-hoc`。
- 报告无发布裁决权。无效输入在报告路径安全时追加一条 `UNKNOWN`，退出非零。输出不安全就拒写。
- 核验所有存储实例。相对 `path` 按工作副本根目录解析，`uri`、`model_dir` 拒绝未重绑相对路径和越界。模型须在工作副本 `models` 下。
- 源目录和原始资料不得改动。限静态本地输入。

## A2 语义摘要与 A3 签署（待验证）

- 使用新取得、来源可核对的离线数据，在一次性副本上验证。摘要应覆盖 Lance 可见行、文本、向量、删除语义与元数据、规范配置和模型、`scores.db` 和数据集的配对关系及评分覆盖率。
- SQLite WAL 中的已提交事务必须计入。只排除明确无语义的日志和临时文件，未知项阻断。测试只改日志摘要不变、只改分数摘要必变。
- 创建记录与所有者签署分开并绑定快照和查询集摘要。独立冷恢复和产品 HTTP 重放可复现后再评估。已确认的判据是 B1 漏召回用例必须命中、B3 无答案时必须返回空结果。其余门槛待定。

## A2.1 离线评分摘要（#541 设计冻结）

- `score_digest(conn, *, marker, visible_ids) -> str` 仅接受可信隔离的只读连接，须有活跃读事务且 `PRAGMA query_only=ON`，不打开路径、不改库或事务。调用方负责 WAL 感知的受信副本。
- 仅允许限定 `main` 的 v1 内省与 SELECT，核验 `schema_version=1` 及 `chunk_score`、`score_meta` 严格 v1 结构，不信任 A1 结论。元数据仅允许七个精确键，即 `schema_version`、`dataset_id`、`dataset_id_paired_at` 三项必需，`change_seq` 可选，`seed_state`、`seeded_at`、`seeded_rows` 可整组缺省或为 `complete` 三件套，额外键拒绝。`dataset_id` 须与独立 `StorageMarker` v2 完全匹配（`vector_schema_version=2`、`dataset_id`、有限 `written_at`），历史计数 `seeded_rows` 独立，可见 ID 集合须与主键严格相等且非空唯一。
- 字节文法冻结如下。头为 `MNEMOSEED-SCORE-DIGEST/1` 加 LF。`D` + u32be 长度 + UTF-8 数据集标识，`N` + u64be 行数。各行按 `chunk_id` 的 UTF-8 字节序排列，依次为 `R` + u32be 长度 + 原始 ID 字节、`f` + binary64be `decay_weight`、`f` + binary64be `last_reinforced`、`i` + u64be `hit_count`、`n`（NULL）或 `t` + binary64be `last_hit_at`、`i` + u64be `reinforce_count`。`decay_weight` 限于 [0,1]，数值仅允许有限值，负零归一为正零，NULL 与零区分。摘要为小写 SHA-256。
- 参考对为合成向量，不用于签署，`paired-01` 两行分别为 `('z',0.5,1,2,NULL,3)` 与 `('猫',0.25,2,4,0,5)`，共 144 字节，SHA-256 为 `47b75feebfc7bfaf8320d4effb4dac285081227f85c8a258a2aacd5c3e15b5cd`。缺失、多余、重复或空 ID、额外键、`running` 或部分种子态、非有限数等非法输入均抛 `InvalidRun` 拒绝。
- A2.1 仅冻结评分摘要，不生成或签署真实语料产物，无发布裁决权，不得据此宣称真实语料、排序或实现测试结论。A2.2、A2.3 与 A3 仍属后续，v1、CLI 与排序保持原状。后续验收须计入 WAL 已提交事务，无法核实或不完整 WAL 阻断。理论锚沿用 R4、R47。

## A2.2 可见记录与评分核验（#543 设计冻结）

- 公开接口固定为 `mnemoseed_local.eval.realcorpus_recall.snapshot_rows.measure_snapshot_rows(table, scores: sqlite3.Connection, *, marker: StorageMarker, dimensions: int) -> frozen SnapshotRows(row_count:int, vector_sha256:str, score_sha256:str)`。输入仅限可信合成、固定版本的静默 LanceDB `chunks` 表，独立 v2 `StorageMarker`，以及专用内存 SQLite 副本上的可信 `query_only` 活跃读事务。表 I/O 前用 `PRAGMA database_list` 核验仅 `main` 且为内存库。非法输入和驱动失败均抛 `InvalidRun`。失败即关闭，不返回部分结果。
- WAL 备份前提为可信合成静默存储，用 `mode=ro` 打开备份，禁止 `immutable`。不提供路径、CLI 或主目录入口，不生成签名或排序。
- 维度和 `count` 均须为严格整数，范围分别为 1..u32 和 1..u64。通过共享纯静态 `LanceDbEmbeddedStore.chunk_schema(dimensions)` 提取的精确 24 字段产品 Arrow 模式校验固定表及每批数据，并核验字段顺序、嵌套结构和可空性，同时不得改变既有 `_schema` 语义。读取固定为 `table.search().limit(None).to_batches(batch_size=512)`，并核验版本稳定和总行数。
- 规范 JSON 覆盖全部可见字段，包括嵌套元数据和列表，不得只取评测子集。`chunk_id` 为非空唯一 UTF-8 字符串，`text` 为任意字符串并允许空串，`vector_dense` 为定长有限非空向量，`vector_sparse` 缺失或为成对等长列表并允许空列表，索引为非负整数且值为有限数。逐行转 `pylist` 后按 Python binary64 最短往返 `repr` 表示。采用紧凑 JSON，键排序，`ensure_ascii=False`，`allow_nan=False`，不做 Unicode 规范化，保留 null 和列表顺序，递归将负零归一为 `+0.0`，任意非有限值拒绝。
- 向量摘要精确文法为 ASCII `MNEMOSEED-VECTORS/1` 加 LF、u32be(dimensions)、u64be(count)，再按 `chunk_id` 的 UTF-8 字节序逐行连接原始 32 字节 `SHA-256(row_json)`。可见删除必须改变摘要，物理布局、版本号和日志不得影响。该摘要独立覆盖全部可见记录。评分摘要仅由 #541 对同一精确 ID 集计算，两者必须同时成功返回，任一缺失即失败。
- 已知答案为合成数据，`dataset_id=paired-01`，`dimensions=2`，其余 20 个模式字段为 null。第一行 `chunk_id="z"`、`text="alpha"`、`profile_id="p"`、`vector_dense=[0.1,-0.0]`，第二行 `chunk_id="猫"`、`text="beta"`、`profile_id="p"`、`vector_dense=[1e-45,0.5]`，经产品模式以 pyarrow 插入并转为 float32 后，`vector_sha256=d92520e6dc614851dba5725d3513abf2411ce7aef0af59d0571445eb77578c27`。评分行为 `('z',0.5,1.0,2,None,3)` 与 `('猫',0.25,2.0,4,0.0,5)`，对应 `score_sha256=47b75feebfc7bfaf8320d4effb4dac285081227f85c8a258a2aacd5c3e15b5cd`。514 行后删除一行应得 512 加 1 个存活行，并按 512 批读取。
- 本节仅冻结契约、验证路径与合成判据，不宣称实现、真实数据、冷恢复、HTTP 重放或发布结论。真实语料验证仍受 A2.3 与 A3 约束，权威来源和签署权不在本节，禁止据此宣称召回、排序或模型结论。理论锚沿用 R4、R47。
- 2026-12-18 实现及定向验证完成，可信合成内存备份由调用方负责。`database_list` 仅 `main` 且文件名为空不足，表 I/O 前还须核验 `PRAGMA main.journal_mode=memory` 与 `query_only` 活跃读事务。首批25项测试先红后绿，新增匿名临时数据库回归先红后绿，26项通过，独立9项控制与31项拒绝，无真实数据、签名或排序。

## WS-B 执行态对齐（待验证）

- 此前目标和干扰项的 β 都是 1/7，单靠这项分数无法区分两者。操作不匹配、只讨论均不加分。匹配时按不同进度与状态证据计分并封顶。
- 阈值、上限和权重只在归一化后不相交的独立探针上确定，清空调参状态后才终验。禁用针对单个样本的词表、目标 ID 和跨宿主别名。B1 归 WS-B，M1 保留通用职责。

## 理论锚

- R4 出自 Tulving 与 Thomson 1973 年的编码特异性研究，见 [理论文献表](../design/REFERENCES.md)。经验规律是痕迹能否被提取取决于线索是否与编码时的语境匹配。设计规则是夹具必须保留原始提问的语境与形态，事后重写的线索不得替代原始线索。
- R47 出自 Tulving 与 Pearlstone 1966 年关于可得与可及的研究，经验规律是内容存于库中与在特定线索下可提取是两件不同的事。设计规则是评测须把未存储与线索不足分开报告。
- 工程校验不借用脑区类比、遗忘曲线常数或生物机制。

## A1 验收记录

2026-12-17 #539。A1仅改诊断评测CLI。实现前复现29个初始失败，补3个回归覆盖Windows别名、硬链接与环境场景，再加4个回归覆盖TOML点键、内联表和无关路径且修正前失败。最终聚焦评测套件73通过、1平台跳过，7个独立TOML变体成功。四个签署查询摘要已核验。独立stub确认9个唯一工作目录已清理。未运行真实语料，未改排序逻辑，未改A2、A3、WS-B，未对最终门禁或GitHub状态作结论。


## A2.1 验收记录
2026-12-17 #541。缺模块时 57 个有效红测失败后全部转绿，33 项独立对抗检查通过且源文件未改动。仅使用隔离合成数据。要求存储连接编码为 UTF-8 且可见集合非空，`change_seq` 与 `seeded_rows` 为非负十进制整数，WAL 完整性由调用方负责。
