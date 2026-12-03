# #481 存储内核：v4 delta（v2 + v3 delta + 本文件 = v4）

状态：DESIGN_REVIEW。v3 判 **NOT CLOSABLE**，仅剩 2 个阻塞（各一句话可修）+ 1 IMPORTANT + 2 NIT。本文件只列替换句；未列出的段落按 v2 与 `481-storage-kernel-v3-delta.md` 原样生效。

## R13（阻塞-1）— 向量面身份必须持久化

替换 v3 delta 的 R8：

> 向量面的身份是 **`(dataset_id, vector_epoch)`**，两者都**落盘**，不能是进程内计数器（重启归零会让上一次启动建的面与「0」相等而被接受——正是本设计要防的静默陈旧）：
> - 数据集旁写 `chunks.face.json`：`{"dataset_id": <uuid4>, "vector_epoch": <int>, "schema_version": <int>}`；`dataset_id` 在**数据集创建时**写入一次。
> - `vector_epoch` 在**磁盘上**递增，且只由 `upsert_chunk(s)`、`delete_chunk`、`purge_range` 三处在同一次写入里更新；`mark_consolidated`（`lancedb_embedded.py:250`）、`update_chunk_state`（`:346`）、`optimize`/cleanup **绝不**递增。
> - 面的接受条件：`face.dataset_id == chunks.face.json.dataset_id` **且** `face.vector_epoch == chunks.face.json.vector_epoch`。
> - **S3 的重建必须重新打戳**（新 `dataset_id`、`vector_epoch = 0`）。这正是两者不能从数据推导的原因：覆盖式重建会让「版本 1」与新建实例的「版本 1」内容不同却相等，旧面必须因 `dataset_id` 不同而被拒绝。

## R14（阻塞-2）— 播种门是完整性标志，不是计数比较

替换 v3 delta 的 R1 中关于门禁与事务的句子：

> `score_meta` 增加 `seed_state`，取值 `running` / `complete`。`split` 的准入条件是 **`seed_state == complete`**，不是 `seeded_rows >= count(rows)`——后者在播种后正常摄入时会因为 `count` 上升而**永久拒绝服务**（S4 之后 `split` 是默认路径），而一次清除会让 `count` 下降，反而让**不完整**的播种通过。
> 播种**按页进行、每页单独提交**，`seeded_rows` 只用于进度显示。整批一个事务会持有 21,894 行的写锁，让强化 worker 在 `busy_timeout`（5 s）之后丢命中（`daemon/memory.py:996-997`）。最后一页在核对每页行数后写入 `complete`。

## R15（IMPORTANT-3）— `purge_range` 的评分行删除

替换 v3 delta 的 R9：

> `purge_range` 只按谓词删除并返回计数（`lancedb_embedded.py:252-261`），没有 id 列表。**不改端口签名**：删除前用同一谓词做一次 id 预取，再 `delete_scores(ids)` 一次调用。`forget` 走物理删除（`daemon/memory.py:2995,3006`），可直接按 id 删。
> 如实记录两点：`purge_range` 当前**没有 daemon 调用方**（只有定义/透传/测试）；`retention` 在 `src/` 中**没有实现**，是**无测试的前向契约**，S1 为其留下一个具名的空实现点，不假装它今天存在。孤儿评分行按缺陷处理。

## R16（NIT-4）— 接缝的接线方式

替换 v3 delta R3 的接缝段：

> 用**读侧装饰器**实现，镜像已有的 `RecallVectorView`（`retrieve/readview.py:45-131`）：驱动完全不需要知道评分存储。每个读方法**批量**取分（`get_many(ids)`），`search` 一次 80 个、`list_chunks` 每页 2,000 个——不得逐行 N+1 查询。

## R17（NIT-5）— 冻结面给出确切文件

替换 v3 delta R6 的附录引用：

> 冻结面是**代码优先**的：`tests/contract/test_schema_freeze.py:33-57`（`FROZEN_A1_FIELDS`）与 `:60`（长度/去重断言）；散文侧唯一引用是 `docs/zh/design/59-backend-selection-v1.md:184`。v3 写的「`docs/zh/prd/` 附录 A」不存在（实测 `docs/` 下无该文件），S3 的文件面因此是这三处 + 生成的 `tests/contract/REPORT-method-mapping.md`。

## 关项对照

| 判词要求 | 本 delta |
|---|---|
| 阻塞-1 向量面身份持久化 | R13 |
| 阻塞-2 播种门改完整性标志 + 分页提交 | R14 |
| IMPORTANT-3 `purge_range` 删除契约 | R15 |
| NIT-4 接缝接线 | R16 |
| NIT-5 冻结面文件名 | R17 |
