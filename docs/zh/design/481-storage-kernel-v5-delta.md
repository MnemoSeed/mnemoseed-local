# #481 存储内核：v5 delta（v2 + v3 + v4 + 本文件 = v5）

状态：DESIGN_REVIEW。v4 只剩 **1 个阻塞 + 2 个 IMPORTANT + 2 个「表外条件」**，全部一句话可修。本文件只列替换句；未列出的段落按 v2 / v3 delta / v4 delta 原样生效。

## R18（阻塞）— 播种必须是「只插入」

替换 v4 delta R14 的最后一页语义，并在 v4 delta R14 之后追加：

> 播种的每一页写入用 **`INSERT … ON CONFLICT(chunk_id) DO NOTHING`**，绝不覆盖已存在的评分行。理由：播种期间 legacy 仍在服务，强化已经把某 chunk 从 0.40 提到 0.55 并写进 `scores.db`；此时崩溃重启并从第 1 页重新播种，若用覆盖式复制就会把 0.55 **静默回退**成 0.40，而且没有任何测试能察觉。
> 若将来确需修复损坏，用**独立的、带审计的**修复 verb，不得让播种本身具备覆盖语义。

## R19（IMPORTANT）— 接缝必须覆盖全部六个产生戳记的方法

替换 v4 delta R16 的方法清单：

> 装饰器覆盖全部六个返回 `ChunkStamp` 的端口方法：`get_chunk`、`search`、`list_chunks`、`snapshot_read`、**`near_duplicate`（`lancedb_embedded.py:379`）**、**`near_duplicate_ranked`（`:386`）**。后两个不能漏：`near_duplicate_ranked` 的输出供给 drain 的回弹逻辑，而该逻辑读 `hit.decay_weight`（`capture/stamper.py:337`）——漏掉它，**摄入热路径**就会拿到冻结的评分，正是 R3 要关闭的失败模式。
> 批量取分：`search` 一次 80 个、`list_chunks` 每页 2,000 个、`snapshot_read` 每页 500 个、`get_chunk` 单 id；不得逐行 N+1。

## R20（IMPORTANT）— 冻结守卫要能证明「列已移除」

替换 v4 delta R17 的冻结面描述：

> 现有守卫只断言**存在**：`test_vector_schema_freeze_lance`（`tests/contract/test_schema_freeze.py:60`）逐字段 `assert field in names`，长度/去重断言在 **`:68`**（v4 引的 `:60` 是函数定义行，需更正）。因此 S3 若把五列从元组删掉、却忘了从表里删，套件仍绿、AC-6 空转。
> S3 必须同时做三件事：把 `FROZEN_A1_FIELDS` 从 23 列改为 18 列；**新增否定断言**（五个名字中的任意一个都不得出现在 `_schema()` 里）；更新 `docs/zh/design/59-backend-selection-v1.md:184` 与生成的 `tests/contract/REPORT-method-mapping.md`。

## R21（表外条件，两项）— 身份写盘的顺序与原子性

在 v4 delta R13 之后追加：

> - **顺序**：`vector_epoch` 必须在 Lance 提交**之前**递增。只递增不提交 = 无害重建；提交了却没递增 = **静默接受陈旧面**（最坏的一种）。
> - **原子性**：`chunks.face.json` 用**临时文件 + 重命名**写入——drain 与 `forget` 可以并发，直接覆写会留下半个文件。

## R22（表外条件，一项）— `purge_range` 的预取与删除同锁

在 v4 delta R15 之后追加：

> id 预取与 `delete_scores(ids)` 必须在驱动的**同一个** `_write_lock` 内完成（`lancedb_embedded.py:241`、`:258`），否则预取与删除之间新增的 chunk 会让计数对不上。该竞态本身无害（新 chunk 没有评分行，`turn_*`/`session_id` 不可变），但同锁是零成本的正确做法。

## 关项对照

| 判词要求 | 本 delta |
|---|---|
| 阻塞：播种覆盖会回退强化权重 | R18 |
| IMPORTANT：漏 `near_duplicate` / `near_duplicate_ranked` | R19 |
| IMPORTANT：冻结守卫只证存在 | R20 |
| 表外：epoch 先递增后提交 + face.json 原子写 | R21 |
| 表外：预取与删除同锁 | R22 |
