# S5p 设计 delta r1：触发阈值修正与形状定律

> 基线：`481-s5p-compaction-v1.md`（`c16f14e`）。S5p2 独立 QA 判 NOT CLOSABLE（1 BLOCKER / 3 IMPORTANT / 4 NIT），本文件追加 owner 2026-12-08 裁定的修正；冻结正文不重写。

## R1 — 形状定律使 T2=64 与 T1=64 不可同时成立

实测（真实引擎、`lancedb==0.36.0`，每次 fragment 一次提交、每次提交一个版本）：

- `versions = 1 + commits`；`fragments ≈ 上次 compact 之后的追加数`。
- 63 commits → 63/64（T1 未到）；**64 commits → 64/65**（T1 到、T2 超一档）；删除/重捕获只让 versions 更大。
- 因此 `T1 (fragments ≥64) ⇒ versions ≥65 > T2 (≤64)`：原阈值的自动路径**按规格永不触发**。S5p3 的 prune 只把窗口开成**一个 commit 宽**（63 次追加且无删除/重捕获）；真实 home 有 129,194 tombstones，随时关窗。

**owner 裁定**：`AUTO_RETAINED_VERSIONS = 256`（= 4 × T1），理由用设计自己的成本律（≈3.0–5.4 ms × retained_versions ⇒ 256 版本约 0.8–1.4 s，仍在 ≤5 s 的维护持有预算内）；prune 后窗口约 192 次非追加提交。T1/T3 不变；S5h 继续重推全部触发值。

## R2 — 每 tick 只测触发所需的三个量

T4（tombstone 行/比例）是**观测项、不是触发项**（v1 §2），但 S5p2 的 tick 每次调用完整 `refresh_maintenance_state()`，会打开每个 deletion file 并扫描行 id：实测 43 ms（64 文件）/ 146 ms（640）/ **401 ms**（17,828 行、1,272 文件）。

**裁定**：自动 tick 用**廉价测量模式**，只取 `live_fragments / retained_versions / live_bytes`；tombstones 只由 attended `--status` 或一次真实 compaction 刷新。`/healthz` 继续只读缓存；tombstone 字段允许是上一次完整测量的值（并如实标注口径）。

## R3 — README 的自动承诺以「先 attended prune」为前提

在 S5p3 的 prune 落地前，真实碎片 home 的 `retained_versions` 远超 T2，循环只会记 `maintenance_due_manual`。README 必须写明：**自动维护需要先人工跑一次 prune/compact 把保留深度降下来**，否则守护进程只报告「需要人工维护」，不得声称「会自己保持形状有界」。

## R4 — QA 的其余项

- **I3**：busy/unsupported 的「+800 s 仍在冷却」补 oracle。
- **I4**：冷却中的 tick 仍刷新 `/healthz` 补 oracle。
- **N3**：stacking guard 补测试。
- **N4**：超预算只在 reason **变化**时 log 一次；每 tick 只写一次快照（refresh 与 defer 合并）。
- **N5**：`maintenance_driver` 校验循环实际调用的全部方法（或改为显式 Protocol），否则一个 2/4 驱动会每 tick 静默 AttributeError。
- **N6**：`MaintenanceStatus.MANUAL` 的映射要么由循环可达，要么删除；不得留死映射。
