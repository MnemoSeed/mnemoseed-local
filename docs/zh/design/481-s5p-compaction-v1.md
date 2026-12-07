# S5p：compaction 维护面 — 设计 v1

> 状态：设计门 **COMPACTION-AS-MAINTENANCE**（2026-12-07，solution-architect 席，基线 `e709e5e`）。owner 同日**全量批准**：自动维护循环 + 同批 prune + 顺序 S5p1→S5p2→S5p3→S5p4→S5e→S5d→S5h；首次真 home 用 attended CLI。
> 理论锚：**不借用（工程控制面 / 实测性能）**。本设计只处理物理形状与维护窗口，不改变排序语义；不引任何神经科学/心理学规律。

## 1. 为什么需要维护面

真实 home 的物理形状是 ingest 留下的：**1,661 live fragments、129,194 tombstones、1,061.7 MiB live**，每次 store search 付 **948.5 ms**。一次非破坏 `optimize()`（52.4 s）把同一语料变成 **1 fragment / 0 tombstones / 152.9 MiB**，seam **255.5 ms**，top-20 逐字节不变。

**成本定律**（四个实测点 0.01 s/2、0.61 s/202、22.27 s/4,158、52.4 s/16,757）：**≈3.0–5.4 ms × retained_versions**。52 s 是历史深度，不是行数。**不 prune 的 compact 是跑步机**：一次 +2 版本、+1 data file、0 字节回收（4.68→4.84 GB）。因此「保留深度」是预算闸门，不是脚注。

## 2. 触发与预算

| # | 指标 | 阈值 | 滞回/位置 | 预算 |
|---|---|---|---|---|
| T1 | `live_fragments` | ≥ **64** | 自动循环 60 s tick，`acquire(timeout=0)`；`MIN_CYCLE_SPACING_S = 20.0`、冷却 900 s；跑完自然回 ≤2 | 21,894 行 hold ≤5 s |
| T2 | `retained_versions` | ≤ **64** 才允许自动；>64 ⇒ `maintenance_due_manual` | 每 tick + boot 采样；硬闸门 | 用上面的定律约束 T1 成本 |
| T3 | `live_bytes` | ≤ **2 GiB** 才允许自动；超出 ⇒ attended | 每 tick | 约束未测的 bytes 项 |
| T4 | tombstone 行/比例 | **只观测**，不作触发 | 缓存快照 | 删除也产生碎片，T1 已覆盖 |
| T5 | 时间/空闲窗 | **否决** | — | 安静 home 不产生碎片 |

**永不 boot、永不召回线上、永不 lifespan**（52 s bootstrap 实测）。

## 3. 契约

- **一个实现点**：`maintain()`（驱动层）。默认非破坏 `optimize()`；稳态循环带 `cleanup_older_than=timedelta(0)` + `delete_unverified=False`（引擎明确警告 `delete_unverified=True` 可能损坏，绝不启用）。
- **一次调用内**：optimize → `checkout_latest()` → `_note_face_version()`（写锁内），否则下一次召回会整面重建（B1）。
- **状态面**：`maintenance_state()` 缓存为数据集旁的原子 JSON（**不新增 sqlite 句柄**，不碰 #495 claim）；`/healthz.maintenance` 只读缓存，不在 handler 里算 `count_rows`/目录列表（I5：1,661 碎片时 184.9 ms）；`CLI maintain --status|--compact`（S5p1）、`--prune`（S5p3）。
- **手动/自动**：T2/T3 任一越界 → `maintenance_due_manual`；**首次真 home 必须 attended CLI**（17k 版本）。
- **不阻塞写者**：`acquire(timeout=0)`；拿不到返回 `busy`，绝不让 `/session/end` 等在写锁上。
- **teardown 不等维护**：维护用独立 `DaemonExecutor(max_workers=1, name="mnemoseed-maintain")`，无 claim scope，取消即弃，不进 10 s 预算。

## 4. prune 的读者契约（同批落地）

`optimize(cleanup_older_than=timedelta(0), delete_unverified=False)` 会删除旧版本；`snapshot_read` 必须**重 pin 一次**，失败抛类型化 `SnapshotPinLost` → **503 `recall_snapshot_unavailable`（绝不 `[]`）**；`dream/snapshot.py` 的同一读点也要覆盖。`MIN_CYCLE_SPACING_S = 2×READ_WINDOW_MAX_S + 2.02` 沿用 #472 §6.4。**无行级回滚需求**（行不动，最新版本永不删）；破坏性动作靠 attended + 预估 + 「`/healthz` 能答就拒绝」守住。中断是**泄漏磁盘、绝不丢数据**（#472 已实测 kill-safe）。

## 5. 切片（顺序）

- **S5p1（本批）**：桌面面——`maintain()`（非破坏）、状态 JSON、`/healthz.maintenance`、`CLI maintain --status|--compact`、`_note_face_version`、成本/观察缓存。**不做自动循环、不做 prune**。
- **S5p2**：`daemon/maintenance.py` 自动循环（60 s tick、T1/T2/T3、冷却、独立 executor）。
- **S5p3**：prune + `snapshot_read` 重 pin + 503 契约 + `--prune`（`/healthz` 能答则拒绝）+ dream 读点。
- **S5p4**：U4 页长（`_admitted_ids` 的 `LIMIT 50,000 OFFSET n`；`_build_face` 共用 `_SCAN_PAGE` 是否同修需裁定）。
- **S5e**（主菜，compacted 后最大段 score_join 84 ms）：权重数组 + `change_seq` 刷新。
- **S5d**（小片，admit 31 ms）：band 缓存；不买 hydrate。
- **S5h**：在「重建 + compacted」形状上重测并发布触发值（850 ms / 38.738 µs 标为 INHERITED-not-comparable）。

## 6. AC（oracle + 必须抓到的变异）

| AC | Oracle | 变异 |
|---|---|---|
| 1 收益 | 真实副本 1,661→≤2 fragments、0 tombstones、store p50 ≤300 ms（base 948.5）、深度 ≤4 | 删 optimize 调用；退回 `cleanup_older_than=None` |
| 2 中立 | ids sha256 + 行文本样本 + 120 查询 top-20 一致 | 让 `maintain()` 走 `_to_row` 重写行 |
| 3 无读侧重建 | 跑后 `search()` 的 `face_rebuilds` 不变、p50 在 2× 内 | 删 `_note_face_version()` → 召回出现 ≥0.45 s 重建 |
| 4 有界 hold | 注入忙写者：`maintain()` ≤1 s 返回 `busy`；其间 `/session/end` 在预算内 | 把 try-acquire 改成阻塞 acquire |
| 5 bootstrap 不自动 | 17k 版本 fixture ⇒ `blocked_reason: retained_history`，optimize 从不被调用（spy） | 删深度闸门 |
| 6 prune 安全 |  pinned `snapshot_read` 经一次 prune 存活（`pin_lost == 0`）；强制第二次 ⇒ 503，绝不 `[]` | 删重试；返回 `[]` |
| 7 healthz 成本 | 碎片 fixture 上 `/healthz` p50 +≤5 ms | 在 handler 里算 `stats()`/`count_rows` |
| 8 U4 | 0/170k/300k 页数 ==1；walk ≤1.2× 单次扫描（今天 1.0/2.0/3.0） | 退回 OFFSET 分页 |
| 9 锚重derivation | S5′ AC 改写在 compacted 形状（255.5 ms / 11.67 µs，depth ≤4），850/38.738 标 INHERITED | 用 pre-compact fixture 量 AC |

## 7. 被否方案

boot/阻塞（52 s）；时间窗触发（安静 home 不退化）；tombstone 比例触发（碎片已覆盖删除）；字节作触发（字节只作**守卫**）；复用 drain lane/dream worker（延迟落盘/烧 token）；两个动词（一个 `maintain(prune=)`、两种许可）；`delete_unverified=True`；prune 完全推迟（跑步机、31× 磁盘）；把 band/face/ANN 工作塞进 S5p。

## 8. UNKNOWN 与最小证据

U1 深度≈2、21,894 行的 hold（一次实测）；U2 300k 深度≈2（一次实测，1M 仅在 T3 放宽后）；U3 `stats()` + 版本目录列出的 p50；U4 同一调用含 `cleanup_older_than` 时 `Δversion == 2` 是否仍成立（断言，否则 WARN）；U5 post-prune `_versions` 在 Windows 的列出成本；U6 `dream/snapshot.py` 的 503 是 fail-open 还是拒绝。
