# #481 存储内核：v8 delta（S3 的两处定案）

状态：FROZEN-AMENDED。冻结件与 v2/v3–v7 的字节不变；本文件记录 S3 实施中必须定的两件事，均由实现席提出、main 复核后采纳。

## R32 — 过渡期双形状：新数据集仍是 23 列，**迁移是到达 18 列的唯一路径**

**事实**：把 `create_table` 直接改成 18 列（冻结目标形状）会让 **633 个测试失败 / 114 个错误**，分布在 daemon、scan、eval、contract —— 因为所有 `.decay_weight` 读取、decay-floor 的 SQL 谓词、`update_weights` 都仍属 S4 要删掉的 legacy 面。

**定案**：
- `_schema()` = **18 字段目标形状**（A.1 冻结钉的就是它，含否定断言）；
- `_storage_schema()` = **创建数据集时的 23 字段形状**（过渡期）；S4 把 `create_table` 切到 `_schema()` 并删除 `_storage_schema` 与 legacy 路径。
- 因此本批的验收口径是：**迁移后**的表是 18 列；新建 home 仍可跑 legacy，直到 S4 切默认。

**代价（如实）**：迁移到 18 列的数据集**拒绝 legacy 读路径**（`StorageVersionError`）——legacy 把 decay 下限压进 SQL `WHERE`，而该列已不存在。这是响亮且早的失败，优于查询期引擎错误。S4 之后这个拒绝随其保护的代码一起消失。

## R33 — 数据集身份标记：`dataset.storage.json`，不是 R13 的 face 标记

v4 R13 曾要求**向量面**持久化 `chunks.face.json`（`dataset_id` / `vector_epoch`）；**v7 R29 已明确废止**（「向量面没有持久化身份」，身份 = `(version, count)` 绊线，进程内重建）。S2 按 R29 实现。因此 S3 的「重新打戳」不是给面打戳，而是：

- 迁移向**数据集**写入 `<vector-uri>/dataset.storage.json`：`{vector_schema_version: 1|2, dataset_id: <uuid>, written_at}`，临时文件 + 重命名原子写，**不在写路径上**；
- 旧的面不会服务重建后的数据集，因为 `drop_score_columns` 是**一次 Lance 事务并抬高 `table.version`**，旧面在 ≤1 s 的 `(version, count)` 检查时必然重建；再加 daemon-off 前置与进程内重建。
- **不**新增面侧 `dataset_id` 校验：那等于把 R29 否掉的方案重新引入。若要恢复 R13，须另立 v7 修订，不是 S3 的实现细节。

## 记录：S3 的已知残余（不隐藏）

1. `_restore` 先删目录再拷贝：**中途掉电会留下空目录**（快照仍在、可重跑），不是原子交换。真实产品应恢复到临时目录再换。
2. `drop_columns` 在本机便宜（`lancedb 0.36.0`，无 `pylance`）是**引擎版本观测**，不是契约；计划的 3× 最坏情况仍是应信任的数字。
3. 迁移在 S4 之前上线会让该 home 变成 **split-only**（默认仍是 legacy 时 `up` 会以恢复句拒绝启动）——这条属于发布说明。
4. 已安装 home 的 `hook-watermarks.<pid>.<uuid>.json` 会由实时 hook 轮换；将来任何「home 未被触碰」的摘要**必须排除**该模式，或改用窗口外比对。
