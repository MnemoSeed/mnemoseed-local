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

## A2.3 合成语义摘要（#545 设计冻结）

- 公开函数固定为 `semantic_digest(*, table, scores, marker, config_toml: bytes, model_files: Mapping[str, bytes]) -> SemanticDigest`，返回冻结且使用 slots 的 `SemanticDigest(row_count, vector_sha256, score_sha256, config_sha256, model_sha256, root_sha256, authority="diagnostic")`。所有校验或驱动失败均抛 `InvalidRun`，失败即关闭且不返回部分结果，不接受调用方提供的任何预计算哈希。
- 调用方边界要求调用方提供可信固定版本静默合成 `chunks` 表、独立 v2 `StorageMarker` 与隔离评分连接，并独自以 `mode=ro` 打开合成源，用 `Connection.backup` 将含 WAL 的已提交状态备份至 `:memory:`，随后设 `PRAGMA query_only=ON` 并 `BEGIN`。函数先校验配置与模型再做表 I/O，然后仅调用一次 #543 的 `measure_snapshot_rows(table,scores,marker=marker,dimensions=derived)` 以取得计数、向量摘要和评分摘要并完成全部存储校验。Marker 在该调用内校验，`dataset_id` 已绑定于评分摘要，根哈希不包含独立 marker 字节或时间戳。
- 配置为显式语义投影，仅接受严格 UTF-8 TOML 且仅用 `tomllib` 解析，拒绝 BOM、重复键、畸形表以及任意层级未知键（含 graph、meta、命名实例与路径）。缺失键按精确有效形状递归补齐，默认值为 `{"preset":"embedded","recall":{"path":"split","rescue_cue_min":0.2,"rescue_floor":0.15},"storage":{"embed":{"dimension":1024,"driver":"bge_m3_onnx","max_length":1024},"vector":{"dimensions":1024,"driver":"lancedb_embedded"}}}`。固定字段仅接受固定字符串，阈值须为 `(0,1]` 内有限数值且非布尔并经 `float()` 归一，两个维度必须相等并共同约束 Arrow 校验，`dimension`、`dimensions` 与 `max_length` 须为严格正整数 u32 且非布尔。
- `config_sha256` 为 `SHA256(json.dumps(effective,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode("utf-8"))` 且无尾换行，模型文件键恰为 ASCII 基名 `model_quantized.onnx`、`sparse_linear.pt`、`tokenizer.json`，每项值为非空字节，`model_sha256=SHA256(b"MNEMOSEED-MODELS/1\n" + 按文件键 ASCII 升序拼接的[文件键 ASCII 字节 + \x00 + SHA256(完整字节)])`，其中每个文件名后紧跟单个零字节再跟原始 32 字节摘要，无长度前缀。
- `root_sha256` 为 `SHA256(b"MNEMOSEED-SEMANTIC/1\n" + u64be(row_count) + vector32 + score32 + config32 + model32)`，各组成哈希均为原始 32 字节，除固定前缀内含换行外无额外分隔符或尾换行，除 `row_count` 与 `authority` 外输出哈希字段均为小写 64 字符十六进制字符串。
- 测试固定使用 #543 的 `z` 与 `猫` 合成夹具，`dimensions=2` 与 `embed.dimension=2`，其余取默认值，模型字节为 `model_files={"model_quantized.onnx":b"onnx\x00v1","sparse_linear.pt":b"sparse","tokenizer.json":b"{}"}`，独立计算得到 `config_sha256=f4b01020c2287bdf60a7f9719bb13a72c1ff4e50552b57c5bfb7dcd2e2699039`、`model_sha256=4f48f6fabaa5421f57f8e717027e30f1af2b3512fd2d82ced11e0cbc7d3732ab`、`root_sha256=f9d8934bb4543d989f1fb3dc4eeabc106d836297db726bd4c28e127ad44afbd2`。覆盖显式与省略配置、内联、键序与数值等价、非法输入、逐分量敏感性、日志与环境独立性、不可变性、514→513 删除以及经组合路径的 WAL base、commit、uncommitted 与 checkpoint。
- 2026-12-18 已用合成数据完成定向验证。Python 和 Node 独立计算的三个摘要一致。首批 7 项测试与 4 项回归测试均先失败、修复后通过。后者覆盖超长整数、深层 TOML、模型映射读取失败和重复文件名。另用 1024 维合成表复验，41 种无效输入均在读表前被拒绝。
- 调用方负责提供可信的隔离备份。此接口仅用于诊断，不按路径读取数据，不执行模型，不改变 v1、CLI 或排序。本次未使用真实数据，不签署基线，不作发布裁决。A3 仍需单独授权。理论锚沿用 R4、R47。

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

## 离线实测记录 2026-12-20

日期 2026-12-20，被测提交 `5c27cd11c56e4e29754d67aeef9b620fc948d795`，`authority=diagnostic`。本次实际测得产品召回 `FAIL`，无执行错误，三次独立冷启动运行完全复现同一失败。本节不产生新签署，不改变 v1 范围与排序，不构成 D3 放行、召回提升或发布结论。

**输入与派生诊断**

- 两次独立只读采集结果一致，均为 53,519 个文件、6,256,090,000 字节，冻结 v1 全树摘要 `fa5df980…`。首次采集整体保留，第二次数据文件核对一致后移除，仅留采集记录。阶段 B 只使用首次副本，复核时保持未变。
- 首次尝试在第 3 步中止。原始数据目录的 `config.toml` 与设置库 `config` 表存在未预期的 dream 模型路由，冻结前提不成立。第二次尝试时，第 3 步在设置库中检出 11 条模型路由记录，处理诊断副本后，第 4b 步复查为 0 条。这里统计的是记录数，多个记录可能指向同一模型。
- 随后仅在一次性诊断派生副本中移除 `config.toml` 的 `[dream.llm.dream]`、`[dream.llm.dream_verifier]` 两个配置块及 `meta.db` 设置库 `config` 表中全部 `dream.llm.%` 行，`auto_trigger=false`。配置以只读方式比对，派生前后冻结副本指纹不变，未验证或评估任何 LLM 行为。
- 除 `config.toml` 与 `meta.db` 外，其余文件逐字节一致。`meta.db` 内只核对其余表行数与 SQLite 完整性，未断言各表逐字节相等。预检无硬性问题，跳过 3 个内部状态键，未注册残留 0 条。
- 非注册表残留行默认只列出、不阻断，注册表键不匹配或形状异常仍在预检停止。去掉路由的派生目标默认继续，不改动原始数据且可回退，两项都不扩展其他路由或运行时行为。

**实测结果与限制**

| 项目 | 实测结果 |
|---|---|
| 独立恢复 | 两次从副本独立恢复的根均为 `f11e40630d2109a1d011338bc37717a7faaba017540213bd191e5f712a11a623`，共 22,585 行 |
| 标记分离 | 两次根、指纹与 marker 摘要一致，仅改变 marker 时其余全部相等 |
| 行与字段比对 | 旧库与迁移后评分库各 22,585 行，缺失 0、多余 0、字段不匹配 0，向量一致 |
| 签署目标引用 | 4 个引用全部解析，只表示引用存在，不等于检索命中 |
| A1 运行 | 3 次独立冷启动运行共用 1 个基线 `35b3ec930a7b7a67247f9fc2090c6fb21ffb274f1a0ac5de1b182d52cd55d481`，无效运行 0，命中、排名与 token 数一致 |
| B1（已批准） | FAIL，同一条历史漏召回查询在三轮中均未命中，成功轮数为 0/3。 |
| B2（未批准，阈值 0.8） | FAIL，每轮 Recall@8 均为 0/2，仅覆盖同一组两条已验证留出查询，离散度 0。两条不同计分查询不能估计总体召回，不得外推 |
| B3（已批准） | FAIL，空结果正确率最低为 0.5，低于要求的 1 |
| B4（未批准） | FAIL，噪声比例护栏仅为未批准观测 |
| P95（未批准） | UNKNOWN，缺少延迟基线，不推测数值噪声或延迟 |
| 总体 | FAIL，无执行错误 |
