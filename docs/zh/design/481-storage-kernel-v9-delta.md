# #481 存储内核：v9 delta（S3 修复轮：恢复路径与三条 oracle）

状态：FROZEN-AMENDED。冻结件 v2/v3–v8 的字节不变；本文件记 S3 的独立 QA 判词（NOT CLOSABLE）带出的修订，全部落在「恢复路径说清楚、oracle 能变红」这一面，不改 S3 的机制。

## R34（阻塞）— 快照是唯一回滚，因此第二轮的默认动作是**拒绝**，不是覆盖

原实现的三处叠加：`_take_snapshot` 无条件覆盖 `migration-snapshot/<dataset>`；没有任何门拒 0 行数据集；`_verify_post` 拿**运行时的** `plan.rows` 当真相。QA 探针（4 行 home → migrate → 删空数据集目录 → 再次 migrate）因此**成功并报 `rows: 0`**，同时把好的快照覆盖掉，还打印「the only way back」。

修订后的契约：

- **快照先行且可验证**：副本先落到 `<snapshot>.staging`，用自己的行数核对 `plan.rows`，只有核对通过才换入；换入用「旧快照改名 `.previous` → 换入 → 删 `.previous`」，任何一步失败都不会出现「旧快照没了、新快照又不对」。
- **存在快照即拒绝**：默认拒绝并要求显式 `--replace-snapshot`；`--replace-snapshot` 才允许替换（并保留上一份直到新副本核对通过）。
- **0 行拒绝**：`plan_migration` 直接拒绝空数据集——重建空壳会顶掉装着内容的快照。
- **计数对计数**：快照存在时，用快照自己的数据集行数（`count_dataset`）与运行时的行数比对；不等即拒绝，`plan_migration`（含 `--dry-run`）与正式运行同一道门。
- **`_verify_post` 对齐快照**：重建后的行数必须等于**快照复制时的行数**（`_take_snapshot` 的返回值），不是运行时的 `plan.rows`。
- **恢复步骤写进输出**：凡是提到快照的地方都给出机械步骤——「停 daemon，删 `<uri>`，把 `<snapshot>/<dataset>` 拷回原位」（`restore_instruction`），README 同步写明。
- **已重建即短路**：`plan_migration` 先判「已重建」，是则直接返回 `already_migrated=True` 的 plan 并**不评估任何劝退守卫**（0 行、快照/运行行数不符、存在快照的拒绝），因此健康的重建后 home 不会因「继续捕获」或「用户主动删空」而被劝去恢复快照；所有劝退守卫都活在这个判断之后（`_refuse_unsafe_retry` 只对未重建的数据集调用）。第三轮 QA 两次证明同一类缺陷（计数守卫、0 行守卫），本行固定的是规则而非单点。

## R35（IMPORTANT）— 覆盖门要有自己的 oracle：短投影必须变红

原覆盖检查只遍历**源投影返回的行**，所以「投影少给了一页」这种破坏恰好看不见（QA 的测试还因为 `source is targets.vector` 自递归而假绿）。修订：

- 审计在页循环之后加两道门：每一行都要解析到评分行（`ScoreCoverageError`），以及**源投影的行数必须等于数据集行数**（短投影 → 拒绝）。
- 判词点名的 oracle：`test_a_short_source_projection_refuses_the_migration` 断言 `stage == "verify"`、`cause` 类型为 `ScoreCoverageError`、消息含 `of 3 vector rows`；另有 `test_the_audit_pins_the_value_it_read_back` 直接驱动 `_audit_coverage`，用「存储值已被改」的页证明逐位比较不是空转。

## R36（IMPORTANT）— 迁移后的拒绝必须能照着做

`_require_score_columns` 只拿到一个「什么」标签，拒绝句因此只说「列没了」。修订：每个调用点自带 `Recovery:` 句子（写评分库 / 用 `ScoreUpdate.hit_increment` 记计数 / 用 `[recall] path = "split"` 服务 / 快照恢复），并统一点明是 `mnemoseed-local migrate` 重建过。

## R37（IMPORTANT）— S1 的「删 `scores.db` 再播种」回滚止于 S3

`slices-v2.md:15` 记的 S1 回滚只在**未迁移**的数据集上成立：迁移之后评分列不存在，`_require_complete_scores` 里「先用 legacy 起一次把播种跑完」这个指引会把操作者送进 `StorageVersionError`，而播种源也会拒绝。修订：`_require_complete_scores` 按 `_vector_schema_version` 分支——legacy 形状保留原指引，重建形状改为「种子源已不存在，唯一的路是恢复迁移前快照」。S4 删掉 legacy 路径后，前一支随之消失。

## S3 的已知残余（更新 v8 的四条）

1. `_restore` 与快照换入都不是原子交换：中途掉电会留下空目录或 `.previous`（快照/`.previous` 仍在，可重跑），不是一次 rename 的事。真实产品应恢复到临时目录再换入。
2. `_ABSENT_DECAY = 1.0` 仍是「重建数据集的行没有评分列，一律由读侧 ScoreReader 覆盖」的占位值；**记为 S4 事项**（S4 删掉 legacy 读路径时把它连同裸驱动读一起收口），本批不改。
3. `drop_columns` 在本机便宜（`lancedb 0.36.0`，无 `pylance`）是引擎版本观测，不是契约；计划里的 3× 最坏情况仍是应信任的数字。
4. 迁移后、S4 之前，home 是 split-only（默认 legacy 的 `up` 会以恢复句拒绝启动）——属发布说明。
5. 已安装 home 的 `hook-watermarks.<pid>.<uuid>.json` 由实时 hook 轮换；任何「home 未被触碰」的摘要必须排除该模式，或改用会话窗口外的比对。
