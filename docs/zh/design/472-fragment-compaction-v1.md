# 设计 472-fragment-compaction v4 — 碎片压实 + 有界版本清理（存储维护面）

> **supersede（2026-12-05，issue #481 S4）：碎片常量的归属移交 #481。** 本文的状态行、§3 理论锚与全部实测数字仍按原文有效；但「碎片只由 ingest 产生、触发条件就是『有导入』」之后由 `481-storage-kernel-v2.md` §3.6 接管——`FRAGMENT_INTERVAL_S`（按 drain 墙钟推导的假代理）删除，`hard_fragments` / `cooldown_s` 按「一次 compaction 预算 / 单 drain 产碎片」重推导，且**不得低于** `MIN_CYCLE_SPACING_S`。`MIN_CYCLE_SPACING_S = 2 × READ_WINDOW_MAX_S + 2.02`、「裁剪不得落在进行中的读窗口」、「`SnapshotPinLost` → 503」这三条不变式**仍归本文**。#472 的去留由 owner 裁定，本横幅不代为断言；工程常量与分片见 `472-fragment-compaction-slices-v1.md`。

> 状态：**PROPOSAL / DESIGN ONLY / 无门权**。本文件是设计门的输入，**不授权工程**；工程由 owner 另行 start 授权。本轮只写本文与配套 slices 文档（两文件、overwrite in place）：不改产品源码/测试/配置、不改既有与冻结的 450/451/452/460/470、不写 `~/.mnemoseed-local`、不绑 7788/4096、不运行 daemon、不建临时表、不 commit/push、不写 `eval/corpus-baseline-home`（只读）。
> **修订：v3, 2026-12-02。** v2 被独立设计 QA 判 **NOT CLOSABLE**（3 BLOCKER / 9 IMPORTANT / 10 NIT）。v3 **只修这 22 条**，不新增机制、不改 §3 理论锚（原文保留）、不动 ranking / recall 语义 / retention / decay 任何一处。三处结构性改动：①**读者契约**（B-1：`snapshot_read` 重试 + 「读可能跨维护周期」写进契约）；②**teardown 链**（B-2：写锁闸门覆盖强化写点 + `memory.close()` 出事件循环 + 整段墙钟）；③**单写者租约**（B-3：维护的排他性从「假设」变成一把持有整个守护进程生命周期的磁盘锁）。
> **修订：v4, 2026-12-02（v3 的 delta 复审：2 BLOCKER / 7 IMPORTANT / 6 NIT，逐条见 §16.4）。** v4 **只修这 15 条**：不动机制、不动 §3 理论锚（原文一字不改）、不动任何实测数字、不改 ranking / recall / retention / decay 语义。三处结构性更正：①**teardown 第 5 步的线程语义**（B-1：`asyncio.to_thread` 的 worker 是 loop **默认执行器**的线程、`asyncio.run()` 收尾会 join 它，所以「超时后随进程消亡」是假的；且 `wait_for` 的超时会**逃出 lifespan**、跳过第 6-9 步）；②**读者契约从口头论证变成数值界 + 显式结局**（B-2：串行化只约束「并发」不约束「连续」⇒ 引入代码常量 `MIN_CYCLE_SPACING_S`，并把第二次失败在召回面上的结局写成 503 + 计数器）；③**G4 的 oracle 与预算诚实**（I-1/I-2：凡是被 `wait_for` 封顶的段都不能当 oracle；11 s 是 *lifespan* 预算，不是进程退出预算）。
> 输入：issue #472 正文与 done-when；`eval/2026-12-01T18-55-42Z-retriever-body-profile.{md,json}`；`eval/2026-12-01T21-27-28Z-compact-probes.md`（= `.mnemoseeding/works/compact-probes-20261202/report.md`，原始 JSON 在其 `raw/`）；HEAD 源码逐点复核；`lancedb==0.36.0` 安装版**只读** `table.py` docstring 与注解（2026-12-02）。
> 标记纪律：**MEASURED** = 探针或当日只读实测、并写明来源行号的数字；**INFERRED** = 由实测值算术/上界推断，不当作实测；其余一律 `[未验证]`，并写明**修复它的那一次测量**（§11 的对应 bar）。

## 0. 本版裁决

**SHIP-WITH-ADJUSTMENTS（机制与收益不变）+ 逐条闭合 v2 判词**。v2 的中心论点（碎片只由维护控制、压实与清理是一个决定、收益与排名中性）**没有一条被推翻**；被推翻的是 v2 的三处**未闭合面**：它把「读者不受影响」写成承诺而没有重试（B-1）、它把 teardown 的超预算压到排水车道而漏掉 `memory.close()` 这条更早的链（B-2）、它在论证里承认跨进程读者又把「写者唯一性」当作结论用（B-3）。

v3 的一句话：**碎片只由维护控制；维护是「压 + 删」一个决定；读可能跨维护周期（契约，不是免责）；维护的排他性由一把守护进程租约给出。**
v4 的一句话：**同一个论证（碎片只由维护控制），但它的读者半边不再靠「没人会撞上」——它靠一条代码常量给出的数值界，和一条写在召回面上的 503。**

### 0.1 v1 → v2 的判定（历史，v3 沿用，不再重议）

| v1 主张（位置） | 实测证据 | 判定 | 换成什么 |
|---|---|---|---|
| 碎片第一大来源是强化写 | `report.md:41-67`（ingest 三张表恒 1.00 片/commit）；`:80-87`（强化 0.00-0.02 片/commit，100 commits 净 −1 片） | **推翻** | ingest 是唯一的每-commit 碎片源；强化是**字节与写延迟**问题（§4.2） |
| 写者半边的主攻面 = 强化写时间合并（M3 片） | `report.md:99-104` | **删除该决策** | 碎片只被维护节奏吸收；M3 移出本批（§5.4、slices §8） |
| 「一次 native 调用 = 一个 manifest 版本，所以可重试」 | `report.md:116-133`（4,001 → 4,003，**+2**） | **推翻计数** | 每次 +2；可重试性来自幂等（§6.1） |
| 被杀的压实留下的孤儿由下一次成功 `optimize()` 回收 | `report.md:155-164`（默认重跑：0 文件 / 0 版本 / 0 字节 / 20 s） | **推翻** | 只有显式清理参数回收 ⇒ 清理是维护面的必需项（§6.2） |
| v1 不清理版本（I-3、A7） | `report.md:179-218`（默认 / 7 d / 3650 d 全部 prune 0；只有 `timedelta(0)` 回收） | **反转** | 只压不清 = 每 cycle 净 +2 manifest、+1 data 文件且永不回收；改为**有界清理 + 显式读者契约**（§6.2-6.4） |
| `snapshot_read` 只有窄竞态，因此禁止清理 | `report.md:244-254`（167 次激进 prune 期间 0 失败） | **机制真、前提假——v2 又把这个前提丢了** | 竞态需要「钉住非最新版本 + 一次把它降格的 commit」；v2 的维护**恰好**制造这两件事（B-1，§6.4） |

### 0.2 v2 → v3 的四条主改动（完整 22 条见 §16）

| # | 严重度 | v2 的错 | v3 的修法（落点） |
|---|---|---|---|
| **B-1** | BLOCKER | 「`snapshot_read` 不受影响」是**假**：它先读 `self._table.version` 再 `open_table(version=…)`，两步无锁；`maintain()` 自己的 commit 把 V 推高、`timedelta(0)` 又把 V 删掉 ⇒ recall 线拿到 `ValueError`，而 recall 路径**没有任何 handler** | §6.4 重写契约 + `snapshot_read` 一次重试（W2.8）+ 并发 bar B-1b（含「并发 commit + prune」前提）+ 变异「去掉重试」 |
| **B-2** | BLOCKER | teardown 在 `memory.close()` 就超预算：`app.py:1264` 在事件循环上调它，它先 `_flush_reinforcement(timeout=15)`（`memory.py:1005`）再 `join(timeout=10)`（`:810`），而强化线程正在 `update_weights`/`update_chunk_state` 上无超时取写锁；一次在飞 `optimize()`（20-62 s）烧光整段预算并停掉 `/healthz` | §8.2 新增 **G4**（写锁闸门覆盖强化/衰减写点）+ §8.3 把 `memory.close()` 移出循环并加 deadline + B-6 增加「排队中的强化项 + 整段墙钟 + 变异「从 `update_weights` 去掉闸门」」 |
| **B-3** | BLOCKER | 「守护进程是唯一写者」是**假**：coordination lock 在 ready 后即释放（`daemon_state.py:41-48`、`cli.py:404,415`）⇒ `up --port 7799` 在同一个 `CONFIG_DIR/chunks.lance` 上起第二个守护进程；`doctor`（`cli.py:717`）与 `up` 的预构建（`:355`）也建 store；v2 自己下一段还列了短命跨进程读者 | §10.5 新增**守护进程租约**（磁盘排他锁，持有整个生命周期；`maintain()` 不持租约即 `refused_lease`）+ B-5b/B-5c + 变异「删租约检查」 |
| 机制 | — | 不变量：原生 `optimize()`、732.5 → 103.6 ms、top-200 逐字节相同、写序红线、单锁纪律、`+2` 版本预算 | **全部保留**；§3 理论锚原文不动 |

### 0.3 v3 → v4 的 15 条（本版唯一改动范围，逐条在 §16.4）

| 类 | 条目 | 落点 |
|---|---|---|
| BLOCKER | **B-1** teardown 第 5 步：默认执行器线程 + 超时逃逸 | §8.3、§11 B-6/B-6b、slices W3.7 |
| BLOCKER | **B-2** 「一个读窗口内至多一次 prune」是口头的；召回面结局未声明 | §6.4、§7.5、§12、§11 B-1b/B-1c/B-12d |
| IMPORTANT | **I-1** G4 没有能翻红的 oracle（断言被 `wait_for` 封顶） | §8.3、§11 B-6(b′) |
| IMPORTANT | **I-2** 预算把「进程退出」藏起来（默认执行器 join 可达 ≈27 s） | §8.3 预算表末行 |
| IMPORTANT | **I-3** `except ValueError:` 过宽；分页路径的保护没写 | §6.4 |
| IMPORTANT | **I-4** `checkout_latest()` 在无锁的读者线程上改共享句柄 | §6.4（W2.8 新形状） |
| IMPORTANT | **I-5** `mark_consolidated` 进了闸门清单，dream safe-clear 接缝未分析 | §8.2 末段 |
| IMPORTANT | **I-6** M5 没有合法的租约注入路径（`maintain()` 恒 `refused_lease`） | slices W5.1/W5.8 |
| IMPORTANT | **I-7** 一次性取租约把瞬时竞争永久化 | §10.5 |
| NIT | **N-10** `_write_guard()` 必须检查 `acquire()` 的返回值 | §8.2、slices W2.7 |
| NIT | **N-11** B-1b 必须**强制**触发重试，不是「允许它发生」 | §11 B-1b |
| NIT | **N-12** `begin_teardown()` 必须落在**同一个**实例上 | §8.2、§11 B-6 |
| NIT | **N-13** `memory.reinforce` 会吞掉 G4 的拒绝 | §8.2 末段 |
| NIT | **N-14** off 路径的上界是 `_OFF_POLL_TIMEOUT_S`（15 s），不是 watchdog | §8.3 |
| NIT | **N-15** 租约兜底的措辞：运行期拒绝 = **不维护**，不是「只压不清」 | §10.5 |

## 1. Steelman（目标与核心决策，用我自己的话）

问题不是「距离算术慢」，而是**表的物理布局把每次暴力扫描变成 1,661 次小扫描的拼接**：没有 ANN 索引，`search` 对全部 21,894 行做暴力 KNN；每个 commit 留一个新 fragment，于是 16,754 次 commit 留下 1,661 个活碎片（约 13 行/片）加 4,335 个删除文件。压成 1 片后同样的调用从 732.5 ms 掉到 103.6 ms，top-200 的顺序与浮点距离**逐字节相同**（MEASURED，`…profile.md:18,62,68`）——碎片只买来开销，没买来任何语义。

四个核心决策（v3）：

1. **压实由守护进程自己拥有，绝不在 recall 线上，也绝不在 `up` 的 boot 路径上**（v1/v2 不变）。它需要「谁 / 何时 / 持锁多久 / 期间谁在读」的完整答案。
2. **压实与清理是一个原子决定**：只压不清 = 跑步机（每 cycle +2 manifest、+1 data 文件、回收 0 字节，`report.md:155-164`）。维护面必须同时回答「压什么」与「删什么」。
3. **删除会重写读者契约（v3 首次如实写下）**：版本号从「只增不减的只读标识」变成「有效期到下一次维护 cycle」。契约的兑现方式不是承诺「没人会撞上」，而是**让 `snapshot_read` 在撞上时重试一次**，并把「读可能跨维护周期」写成行为约定。
4. **维护的排他性是磁盘事实，不是进程内假设（v3 新增）**：只有持有 `CONFIG_DIR/daemon.lease` 的进程可以压或删；不持租约的进程（第二个守护进程、`doctor`、CLI）即使能打开同一个数据集，也只能读、不能回收。

一句话：**把「碎片」变成一个被监视的、有上限的、由守护进程按版本深度有界回收的物理属性；写入路径一行不改；读路径唯一的改动是「撞上维护就重试一次」。**

## 2. 实测事实（本设计的全部数字来源）

| 事实 | 值 | 标签 | 来源 |
|---|---|---|---|
| 语料基线 | 21,894 行 / 1,661 活碎片 / 16,754 commit / `_versions` 17,009 文件 2.35 GB / `data` 16,999 文件 2.67 GB / 目录 5.02 GB / 活字节 1.09 GB | MEASURED | `report.md:14` |
| route-shaped `store.search(dense, sparse, filter, 20)` | 732.5 → 103.6 ms | MEASURED | `…profile.md:18` |
| `count_rows(route filter)` | 184.9 → 2.3 ms | MEASURED | `…profile.md:21` |
| assembler `_profile_chunk_count` | 677.2 → 51.1 ms | MEASURED | `…profile.md:71` |
| 压实的 ranking | top-200 顺序与 float 距离逐字节相同 | MEASURED | `…profile.md:62,68` |
| **ingest 碎片产出** | 50 commits → **+50 碎片**、+50 data 文件、+1.32 MB、1,153 ms/drain；压缩后表 50 → +50、74 ms/drain；1.00 片/commit 在三种 regime 恒成立 | MEASURED | `report.md:41-50,71-77` |
| **强化碎片产出** | 100 commits（50 recall × 2）→ **−1 碎片**、+100 data 文件、+16.8 MB、2.24 s/recall；压缩后 +1 片/100 commits、0.10 s/recall；0.00-0.02 片/commit | MEASURED | `report.md:52-77` |
| 每 1,000 事件成本 | ingest：1,000 commits / +1,000 片 / +1,000 data 文件 / +13.2 MB；强化：2,000 commits / −20 片 / **+336 MB 重写** | MEASURED | `report.md:66-67` |
| 60 drain + 60 recall 会话模型 | ingest 60 片 vs 强化 1.2 片 ⇒ 强化 ≈ 2 % | INFERRED | `report.md:89-93` |
| `optimize()` 版本推进 | **+2 版本/次**（4,001 → 4,003）；commit < 0.5 s 落盘，其余 ≈ 20 s 是 prune pass | MEASURED | `report.md:116-133` |
| 单次 `optimize()`（4,000 片合成表）墙钟 | **30.20 s** | MEASURED | `report.md:127` |
| 默认 `optimize()` 的磁盘方向 | 4,000 片→1 片：data 69.8 → 86.8 MB（**+17.0 MB**）；回收 0 | MEASURED | `report.md:118-133,159-162` |
| 中途 kill（8/4/2/0.5 s，四次独立） | 全部：表可开、4,000 行完整、`list_versions()` 1..4,003 **全可开**、无撕裂 manifest、**残留 4,000 个陈旧 data 文件**（磁盘上 4,001 = 4,000 陈旧 + 1 活） | MEASURED | `report.md:134-153` |
| 清理参数语义 | `None` / `3650 d` / `7 d` 全部 prune 0；只有 `timedelta(0)`（+`delete_unverified=True`）回收 4,000 文件 / 69.8 MB / 4,002 版本；**清理钟是 manifest 内记录的 commit 时间，不是 mtime** | MEASURED | `report.md:179-218`（机制 `:194-200`） |
| 并发读 | 3,863 次 search（3,784 次与压实重叠）+ 253 次 snapshot：0 空 0 异常 0 不一致；search p50 113 ms（压实前同表 p50 521 ms）；`snapshot_read` p50 447 ms、**max 8,990 ms** | MEASURED | `report.md:222-242` |
| 钉住版本 + 清理 | 167 次 snapshot 在**激进 prune** 期间 0 失败（前提：`snapshot_read` 钉的是最新版本，且期间没有把最新版本降格的 commit）；prune 后 `open_table(version=4001)` → `ValueError: Version 4001 no longer exists` | MEASURED | `report.md:244-254` |
| `optimize()` 代价律 | 2 版本/1 片/4,000 行 → **0.01 s**；202 版本/200 片/200 行 → **0.61 s**；4,158 版本/4,154 陈旧文件/4,100 行 → **22.27 s** | MEASURED | `report.md:266-271` |
| manifest 大小随碎片数 | 1,661 片处 ≈ 138 KB/个；4,000 片处 ≈ 356 KB/个 | MEASURED | `report.md:272-275` |
| `stats()` 运行期形态 | `Table.stats()` 在本机 0.36.0 返回 **dict**（`{'fragment_stats': {'num_fragments': …}}`），尽管注解写 `TableStatistics` 数据类 | MEASURED（v2 席位在 `%TEMP%` 临时表上 introspect；v3 未复测） | v2 §7.2 |
| `pylance` 未安装 | `find_spec("lance")` → None，`compact_files` / `cleanup_old_versions` 运行期不可用 | MEASURED | `report.md:12,298` |
| 语料压实的一次性墙钟 | **61.9 s**（单次、4.6 GB / 16.7k 片） | MEASURED（单次，非本设计任何 bar 的 pass 条件） | `…profile.md:73` |

### 2.1 单位与标签修正（v3 修正 v2 证据表的三个单位滑点 + 一个误引）

| v2 写法 | 错在哪 | v3 写法 |
|---|---|---|
| §4.1 ingest「≈ +13 KB / **commit**」 | 列头是「字节 / commit」，但 13 KB 是**每 chunk**（100 chunks / 50 commits，`report.md:49`）⇒ 每 commit 是 **26.4 KB** | `≈ +26.4 KB / commit（13.2 KB / chunk）` |
| §4.1 强化「≈ +168 KB / **recall**」 | 168 KB 是每 **commit**（16.8 MB / 100 commits，`report.md:60`）；每 recall 是 2 次 commit = **336 KB** | `≈ +168 KB / commit（336 KB / recall）` |
| §8.2「`07-*.md:94` 的 ≈9 s 预算」 | `07-*.md:94` 是设计估计；**代码常量自己的账**是 dream 5 + retriever 2 + drain 2 + store 1 ≈ **10 s**（`app.py:141-145`），且该账里**没有** `memory.close()` | 以 `app.py:141-152` 的 10 s 为准，并在 §8.3 把它加上 `memory.close` 后重新算到 **11 s**（与 watchdog 击杀线重合 ⇒ 无余量，见 OD-7） |
| §17 引 `…profile.md:122` 说「40 次收敛序列」 | `:122` 写的是 n=7 + 2 遍预热 + **20 次**收敛；40 次在 `:104`/`:132` | 引 `…profile.md:104,122,132` |

## 3. 理论锚：**不借用**

本特性是**存储维护**（物理布局回收），不是记忆机制。它**不借用任何经验证实的神经科学/心理学规律**，理由三条（v1 保留，实测后更强）：

1. **它不改变任何可观察的记忆语义**：压实的证据是 `top-200 顺序与 float 距离逐字节相同`（MEASURED，`…profile.md:62,68`），并发读期间零失败（`report.md:236-242`）。一个改变 recall 结果的压实会被 B-5/B-4 判 RED。凡「改变召回行为」的机制才需要理论锚（design/01 的 cue、design/09 的 decay 各有一个）；一个只改变扫描次数、不改变结果的机制没有可锚的实验面。
2. **现成的「像梦一样整理记忆」类比是错的且有害**：consolidation 在本仓是 `dream/*` 的独立机制（有自己的 PRD 与闸门），压实既不合并语义、不生成事实、不改权重。借那个类比会诱导出「压实可以顺手修数据」的错误实现——正是 B-4 的 A8 变异要抓的失败形态（`_to_row` 把 `hit_count/last_hit_at/reinforce_count` 写死，`lancedb_embedded.py:685-688`）。
3. **不借用清单**：①睡眠「突触修剪/再归一化」；②「遗忘=碎片回收」（遗忘在本仓是 decay，R29）；③间隔效应冷却（`decay/reinforce.py:24-28` 明示未实施）；④Miller 7±2；⑤厂商 benchmark 的「compaction 提升 N 倍」（本批数字只来自本仓探针）；⑥「压缩即理解」。

唯一外部依据是**存储引擎自己的语义**（LanceDB `optimize` = VACUUM：compaction / prune / index），属实现参考而非理论锚，登记在 §17 的时效表。

## 4. 碎片来源

### 4.1 三条写路径，谁真的留下碎片

| 路径 | 调用 | commit / 事件 | **Δ 活碎片 / commit** | 字节 / commit | 证据 |
|---|---|---|---|---|---|
| **ingest（drain 的批写）** | `upsert_chunks`（`stamper.py:387-388` → `lancedb_embedded.py:209-238`） | 1 | **1.00**（三种 regime 恒等） | ≈ +26.4 KB / commit（13.2 KB / chunk） | `report.md:41-50,71-77` |
| 强化（有命中的 recall） | `update_weights`（`:263-318`）+ `update_chunk_state`（`:320-346`） | 2 | **0.00**（语料）/ **0.01**（压缩后表） | ≈ +168 KB / commit（336 KB / recall） | `report.md:52-77` |
| 单写（standalone `write`） | `upsert_chunk` 等（`stamper.py:354-366`） | ≤3 | 行写入 ≈ 1（同 ingest 机制）；其余两路 ≈ 0 | 同 ingest | 源码；未单独测（`[未验证]`，修复：B-1 扩展单写路径） |

**结论（一句话）**：**ingest 是唯一按 commit 产生活碎片的路径；强化写改写行，几乎不改变碎片数——但不是零。** 强化在压缩后表上实测 **+1 片 / 100 commits**（`report.md:75`），这条非零贡献在 §7.3 被显式建模，不再用「永远不会」这种与自身测量矛盾的措辞。提交次数不是碎片的代理——这是 v1 判断错误的根源：v1 用「每次 recall 2 次 commit vs 每次 drain 1 次」推碎片速率，而实测显示 update 类 commit 重写行（碎片数持平、data 文件 +1）。

### 4.2 每个负载「花什么、不花什么」

| 负载 | 花掉（MEASURED） | **不**花掉 |
|---|---|---|
| ingest | 活碎片（1 个 / commit）、data 文件（1 个 / commit）、写延迟（语料 1,153 ms → 压缩后 74 ms / drain） | 版本深度之外的东西：不推进读延迟（碎片才是读延迟的成因） |
| 强化 | **重写字节**（336 MB / 1,000 事件）、写延迟（语料 2.24 s → 压缩后 0.10 s / recall） | **碎片数几乎不花**（−20 / 1,000 事件，压缩后 +10 / 1,000）、行内容（只碰 `decay_weight`/`last_hit_at`/`hit_count`） |
| 维护（压实） | 一次 `optimize()` 的写锁持有 + **+2 版本 / 次** + 一次新 data 文件 | 语义：rank 逐字节相同；行内容（原生压实不重写行） |
| 维护（清理，本版新增） | 旧版本与旧 data 文件的**可读性**（§6.4） | 最新版本（引擎 docstring 明写「The latest version is never removed」）、行内容 |

由此得到碎片预算（INFERRED，参数全部 MEASURED）：

```
live_fragments(t) ≈ F_last_cycle + 1.00 × C_ingest(t) + 0.01 × C_reinforce(t)
```

其中 `F_last_cycle ≤ 1`（压实后）、`C_ingest` 是自上次 cycle 的 drain 提交数、`C_reinforce` 是同一窗口内的强化 commit 数（2/recall）。维护一旦按 `min_fragments` 触发，上界 ≈ `min_fragments + 一个 tick 内新增的碎片数`（§7.6 给出该量的派生与**不再硬校验**的理由），而不是线性增长——这正是 B-7 要测的曲线。

### 4.3 为什么「强化合并」不解决碎片（v1 §5.3 的撤回）

- 强化 100 次 commit 净 **−1** 个碎片（`report.md:58`）：update 路径重写已有行的 fragment 内容，不新开 fragment。
- 压缩后表上 100 次 commit **+1** 片（`:75`）：0.01 片/commit，即 1,000 次 recall ≈ 10-20 片，而 1,000 次 drain = 1,000 片。会话模型下强化占总增长的 **≈ 2 %**（`:89-93`）。
- 强化真正贵的是**字节**（336 MB / 1,000 事件）与**写延迟**（2.24 s/recall）——而这两项都被**压实**治好了（0.10 s/recall，`report.md:278`）。
- **被重写替换掉的旧 data 文件不是孤儿，是「被更新替换的版本拥有的文件」**（§9.3 的分类）：它们由下一次 `cleanup_older_than` 随版本一起回收（`table.py:1787-1789` 的 docstring 语义；回收字节量待 B-9 实测）。v2 在这里同时写了「被清理回收」和「只有孤儿才被 `delete_unverified` 回收」两句互相打架的话，v3 只保留前一句并给出归类。

### 4.4 被拒 / 被延后的写侧替代

| 替代 | 机制 | 省什么 | 代价 | 判定 |
|---|---|---|---|---|
| 强化写时间合并（v1 §5.3） | 池 + 2 s tick | 0 个碎片；commit 数 2/tick | 多一层池 + 一个 tick 的丢失窗口；实现必须在 allowlist 外复制 `reinforce.py` 的回弹数学（QA I4） | **拒**（实测已无收益，§4.3） |
| ingest 行缓冲（攒 2 s 再提交） | 缓冲 chunk 行 | 碎片（1/批） | **踩红线**：drain 返回前 rows 未 commit ⇒ applied 水位超前 ⇒ 崩后永久丢一条已回执 chunk（`ingest_recovery.py:34-77`） | **拒**（§5.1） |
| 跨 session 合批（一次 `upsert_chunks` 覆盖 K 个 session） | 排水车道按 tick 攒 K 个 session 的 pending，一次批写，再逐个推进 applied | 碎片 ÷ K | 需要改 `capture.drain` 的按-session 契约（`stamper.py:368-392`、`ingest_recovery.py:41-77`），并让 K−1 个 session 的确认延迟到批提交；`capture/*` 是 denylist | **延后**（唯一仍然存在的写侧杠杆，§5.2） |
| 单 chunk 不 commit（把行写并入 meta 事务） | 需要 WAL 前置 | 碎片 ÷ N | 另一套持久化设计 | **拒（本批）** |

## 5. 写者半边：如实收口

### 5.1 为什么 ingest 行**不能**缓冲（红线，保留）

写序在代码里写死：`queue_drain_fn` 的 docstring「The chunk write happens in the vector store **before** that transaction」（`daemon/ingest_recovery.py:34-40`）；实现是 `capture.drain(...)`（`stamper.py:387-388` 落盘）→ `queue.apply(...)` 推进 applied 水位（`ingest_recovery.py:49-77`）；水位是崩溃重放的唯一依据（`:82-88`、`ingest_queue.py:1-7`）。

**若 drain 在行真正 commit 之前返回，applied 水位就超前于真实数据，重放不再是兜底，一条已回执的 chunk 会在崩溃后永久消失。** 这条红线不能为了拿一个 fragment 去踩。实测只是把它的代价说清：不缓冲 ⇒ **每 drain 一个碎片是耐久性的价格**（`report.md:41-50`）。

注（更正 v1 的过度表述）：一次 drain 最多发 **3 次** commit（行 / 权重 / reconcile，`stamper.py:387-392`），但只有第一次产生碎片。因此「一个 drain = 一个碎片」成立，「一个 drain = 一个 commit」不成立。

### 5.2 唯一仍然存在的写侧杠杆：跨 session 合批（本批**不做**）

- **提案**：排水车道把同一 tick 内到期的 K 个 session 的 pending 一次 `upsert_chunks` 提交，然后逐个 `queue.apply` 推进各自的 applied。碎片 ÷ K，且**耐久性不被削弱**（批提交仍在任何水位推进之前；崩了就是 K 个 session 都 unapplied，重放覆盖）。
- **代价（如实）**：①`capture.drain` 现在是「按 session 计算 + 按 session 落盘 + 按 session 推进」的单一契约（`stamper.py:368-392`），跨 session 合批要把「计算」与「落盘」拆开，`capture/*` 从 denylist 变 allowlist；②先收到的一批 chunk 的确认延迟到批提交，K 越大延迟越大；③`SessionSettledError` 等按 session 的语义要在批内逐个处理。
- **判定**：**不在本批**。它改变耐久性证明的结构（写序、重放、ack 语义），量级上又只影响「碎片÷K」这一个数字——而这个数字已经由维护面控制（§5.3）。它是 `#472` 之外的另一个设计，必须有独立的设计轮与独立 QA。**本设计明确不为它背书。**

### 5.3 结论 + 它对触发器的三条强制含义

**碎片只由维护节奏控制。** 直接后果：

1. **触发判据必须是碎片计数，不能是时间/commit 计数。** 时间是错的（闲置的用户永不压实，1x 现网表会一直 732 ms）；commit 计数也是错的（强化写 2 次 commit 只带来 0.02 片 ⇒ 按 commit 触发会把维护次数放大 100 倍而收益为 0）。
2. **软路径在持续 ingest 下永远不会满足静默窗**，所以**硬顶是忙碌系统的主路径**，不是兜底装饰：它的取值必须保证「锁持有时间 < 排水车道单次预算」，而不是「越大越省事」。
3. **tick 必须比碎片积累快。** 否则计数会越过硬顶而长时间不被观察（§7.6 给出该量的派生、日志与**为什么不再在 `load_config` 里硬校验**）。

### 5.4 本批删除 / 延后的写侧项（v2 的行内引用指向了这一节，但 v2 没有这一节——NIT-1 的修正）

| 项 | 处置 | 理由（带实测） |
|---|---|---|
| **M3 强化写时间合并**（v1 §5.3 的整片） | **删除** | ①强化 100 commits 净 −1 片（`report.md:58`），压缩后 100 commits +1 片（`:75`）⇒ 合并省 0 碎片；②强化的写延迟已被压实治好（2.24 s → 0.10 s/recall，`:75,278`）；③真正贵的字节（336 MB / 1,000 事件）由**清理**随版本回收（§4.3、§9.3）；④实现它必须在 allowlist 外复制 `decay/reinforce.py:105-149` 的回弹数学 |
| 跨 session 合批（唯一剩下的写侧杠杆） | **延后为独立设计** | §5.2、OD-6；改变耐久性证明的结构 |
| ingest 行缓冲 / 单 chunk 不 commit | **拒** | §4.4、§5.1 |
| 「强化写不改任何计数」的错误措辞 | **删除** | 实测 0.01 片/commit（`report.md:75`）；改为 §7.3 的「最多少推迟一个 quiet_s，且不会无限推迟」 |

## 6. 压实 + 清理：一个决定

### 6.1 引擎实测 + 只读 docstring 语义（先钉死事实，再谈策略）

| 事实 | 值 / 原文 | 来源 | 含义 |
|---|---|---|---|
| 一次 `optimize()` 推进 | **+2 版本**（commit 与随后的 prune/manifest 提交各一） | `report.md:116-133` | 「一次调用=一次版本」不成立；版本预算按 2 算 |
| commit 何时落盘 | **< 0.5 s**（4,000 片表上） | `report.md:134-153` | 物理合并很快；**昂贵的是 prune/scan 阶段** |
| 代价律 | 0.01 s（2 版本）/ 0.61 s（202 版本）/ 22.27 s（4,158 版本） | `report.md:266-271` | **代价随历史深度增长，不随活数据增长** ⇒ 清理本身就是性能策略 |
| 默认（`cleanup_older_than=None`） | prune 0、回收 0 字节、重跑仍 0 | `report.md:155-164` | 「只压不清」= 永久跑步机 |
| 清理钟 | manifest 内记录的 commit 时间（backdate 文件 mtime 完全无效） | `report.md:194-200` | 年龄策略只能按「版本被提交的时刻」表达 |
| **`cleanup_older_than` 的作用域** | docstring：「All files **belonging to versions** older than this will be removed. Set to 0 days to remove all versions except the latest. The latest version is never removed.」**默认 7 天** | 安装版 `lancedb/table.py:1786-1789` | 版本拥有的文件（含 data）随版本回收；**默认不是「不清」而是 7 天** |
| **`delete_unverified` 的作用域** | docstring：「Files **leftover from a failed transaction** … will not be deleted unless they are at least 7 days old. If true then these files will be deleted regardless of their age.」+ 引擎级警告（「only … if you can guarantee that no other process is currently working on this dataset」） | 同文件 `:1790-1800` | 只管**不属于任何版本**的残留；不改变版本文件的回收 |
| 无 pylance | `compact_files` / `cleanup_old_versions` 走 `to_lance()` → ImportError | `report.md:12,298` | 唯一可用的清理面就是 `optimize(cleanup_older_than=...)` |

**两处需要更正的 v2 表述（NIT-2）**：
1. v2 把「`cleanup_older_than` 回收版本文件、`delete_unverified` 回收孤儿」标成 `UNVERIFIED`。**install 版 docstring 已经把这条区分写死**（`table.py:1786-1800`），它不是读数而是一条可复核的接口契约；仍然 `[未验证]` 的只有**幅度**（`timedelta(0)` 单独、即不带 `delete_unverified` 时，data 字节能回收多少——B-9 的测量）。
2. v2 从「`None` prune 0」推出「默认永不回收」。探针只能造出 < 7 天龄的版本（`report.md:211-216` Limit 2），因此「默认 prune 0」是**深度 < 7 天的观测**，不是「默认永不清」。这句话对设计结论无影响（本设计显式传 `timedelta(0)`），但写成「永不」会误导后来者。

### 6.2 策略 P（写死的清理策略）

**P = 「压 + 按年龄清理」在同一次 `optimize()` 调用内完成，参数由配置决定，默认零年龄（只留最新）。**

```
maintain(*, reason: str) -> MaintenanceResult:
  guard_stop()                                  # G1: stop 已置位 ⇒ stopped
  guard_path()                                  # R1/R2: refused_path / refused_protected_home
  guard_lease()                                 # §10.5: refused_lease
  guard_spacing()                               # §6.4: too_soon（距上次 prune < effective_spacing；软/硬/verb 同一处）
  guard_nothing_to_do()                         # §9.3: already_compact（压无可压且删无可删）
  acquired = self._write_lock.acquire(timeout=MAINT_LOCK_ACQUIRE_TIMEOUT_S)   # G2
  if not acquired:
      return busy
  try:
      if stop_set(): return stopped             # 取锁后再查一次（排队期间可能 teardown）
      t0 = self._table.version
      self._table.optimize(cleanup_older_than=<retention>, delete_unverified=<reclaim>)
      self._table.checkout_latest()
      after = self.fragments()
  except <分类>:
      return <not_supported|busy|no_space|error>          # 永不逃逸
  finally:
      self._write_lock.release()                # NIT-8：acquire 形式必须 try/finally
  if after.version - t0 != 2:
      WARN("version_budget_exceeded", observed=after.version - t0)    # 不失败（NIT-5）
  return done
```

- **`effective_spacing = max(cooldown_s, MIN_CYCLE_SPACING_S)`** 在这里判、只在这里判：它是 §6.4 数值论证的**唯一**实现点（循环与 verb 都走 `maintain()`），`MIN_CYCLE_SPACING_S = 20.0` 是代码常量，配置只能抬高它。`last_maintain_started_at` 是内存态（重启重置；重启后的第一次维护不设下限，因为新进程没有在飞的读者需要保护）。
- `<retention>` 默认 `timedelta(0)`（**唯一被实测证明会回收的配置**，`report.md:192`）；含义是「只保留最新版本」（`table.py:1787-1789`）。
- `<reclaim>` 默认 `False`。它**不**参与版本回收（§6.1 第 6 行），只决定「不属于任何版本、且不足 7 天的残留」是否被删；打开它会触发引擎级「可能损坏 dataset」的警告。默认关＝更安全的一侧。
- **不注册 `keep_versions` 键**：引擎只能表达「0 = 只留最新」或「按年龄」，无法表达「保留最近 N 个版本」。一个无法被兑现的配置键比没有键更坏。
- 年龄轴（`[未验证]`，仅 owner 可开）：`cleanup_older_than=timedelta(days=K)` 在「历史跨度 > K」的表上**应当**清理，但探针无法制造「记录时间早于 K」的版本（`report.md:305-319` Limit 2），因此本设计**不把它作为默认**，只把它作为 OD-4 的选项。
- **版本预算断言（NIT-5）**：`Δversion == 2` 是唯一被实测的值（`report.md:120`）。v2 写 `2 <= Δ <= 3` 既与自己的 `== 2` 打架，也给了越界一个免罚窗口。v3 写死 `== 2`，**任何其它值都是 WARN + 一次状态行**（不判失败：引擎升级可能合法地改变这个数，此时要看的是日志而不是崩溃）。`Δ == 3` 的可能来源 `[未验证]`（尚无观测），修复它的测量就是 B-2 的版本断言本身。

### 6.3 安全性论证

**(a) 并发写者——这里必须推翻 v2 的结论，而不是换措辞。** v2 §6.3(a) 写「跨进程写者不存在（写者唯一性是现状：daemon 单进程 + 单锁，`lancedb_embedded.py:134-139`）」，而**同一节下一段的表格里就列了 `doctor` / CLI / eval 三类跨进程读者**（B-3）。事实是：

| 事实 | 证据 |
|---|---|
| 单把写锁只锁**一个进程内**的写者 | `lancedb_embedded.py:134-139`（`self._write_lock = threading.Lock()`，构造时创建） |
| coordination lock 在 ready 后即释放 ⇒ 同一 home 上可以存在**第二个守护进程**（`up --port 7799`） | `daemon_state.py:41-48`（docstring 明写「released before the daemon continues running」）；`cli.py:404`（acquire）→ `:415`（`_up_locked(args, lock.release)`） |
| `up` 在服务前**先建一次 store**（同一数据集） | `cli.py:355`（`_up_locked` 内 `build_stores(config)`），`:367` 才 `stores.close()` |
| `doctor` 也建 store | `cli.py:717` |
| 短命跨进程读者 | `report.md`/`eval` 与 §6.4 表 |

⇒ v3 的处置不是「论证它们不存在」，而是**把回收权收进一把磁盘排他锁**（§10.5）：只有持租约的进程可以 `optimize()`；不持租约的进程即使能打开数据集，也无法删除任何版本或文件。**残余风险**：两个守护进程同时**写**（ingest）的问题在本批之前就存在，本批不修（红线 14-10「不做跨进程压实」的同一理由：那是另一个设计）；本批只保证「第二个进程不会因为本设计而删掉第一个进程正在读的版本」。

**(b) `delete_unverified=True` 的危险**：引擎 docstring 明写只应在「能保证没有其它进程正在处理这份 dataset」时设（`table.py:1796-1800`）。分层处置：

| 层 | 谁可能并发 | 处置 |
|---|---|---|
| daemon 内的线程 | 读（search/snapshot/count）与写（同锁串行） | 无风险：读按版本快照，文件由引擎按引用管理 |
| 短命跨进程读（`doctor`、CLI、eval 脚本） | 只读、短命、打开即读最新版本 | **残余风险（不消除，声明）**：`delete_unverified=True` 只作显式 `maintain --reclaim` 且**必须持租约**；此时状态端口报 `reclaim_active=true` |
| daemon 自己的旧句柄 | `self._table` 在 `maintain()` 结束时 `checkout_latest()` | 无风险 |
| 第二个守护进程 | 同 home、不同端口 | `refused_lease`：它永不回收（§10.5） |

**(c) 「清理 = 数据丢失」吗**：不是。清理删的是**不改变的提交历史**，不是行；最新版本始终可用（`table.py:1789`）；行内容由 B-4 的逐列摘要在清理前后比对。

### 6.4 钉在旧版本上的读者看到什么（B-1 的重写：契约 + 重试，不是免责）

**机制（必须写清，因为 v2 用「不受影响」掩盖了它）**：`snapshot_read` 的实现是**两步无锁**——先读 `self._table.version`，再 `self._db.open_table(table_name, version=version)`（`lancedb_embedded.py:433-435`）。`maintain()` 的一次调用推进 **+2** 版本并在同一次调用内把 `cleanup_older_than=timedelta(0)` 生效 ⇒ 调用开始时存在的版本 V 在调用结束前**已被删除**。于是：

- 一个在 `maintain()` 之前读到 V、在 prune 之后才 `open_table(version=V)` 的 `snapshot_read` 会拿到 `ValueError: Version V no longer exists. Was it cleaned up?`（该异常本身是 MEASURED，`report.md:252-254`）；
- 一个 paged 读（`snapshot_read` 的 500 行分页，p50 447 ms、**max 8,990 ms**，`report.md:239`）可能在分页中途遇到 data 文件被删。

因此 v2 的「不受影响」是错的，而 v2 引用 `report.md:244-254` 时**丢掉了那段自己的前提**：探针写的是「The I-3 race needs an aggressive cleanup **plus** a concurrent commit that demotes the pinned version」（`report.md:249-251`）。本设计的维护**恰好同时提供这两个条件**——这是 v2 最大的自相矛盾。

**v4 的契约（进 docs）**：

| 读者 | 契约 | 依据 |
|---|---|---|
| `snapshot_read`（recall 线 freshness probe，`assemble.py:485-492`） | **一次读可能跨一个维护周期**：返回的集合在**某一个**单一版本上一致；该版本可能早于或晚于调用开始时观察到的版本。**不因维护删掉了被钉版本而失败**——实现重试一次（W2.8）。 | `lancedb_embedded.py:433-443`；W2.8 |
| 同一 reader 的失败面（**B-2：v3 的论证是口头的，v4 换成算术**） | v3 写「维护由单条执行路径 + 租约串行 ⇒ 一个读窗口内至多一次 prune ⇒ 重试必然成功」。**前半句只约束「并发」，不约束「连续」**：排他标记让两次 prune 不重叠，但不让它们相距够远。实测读窗口 p50 **447 ms**、max **8,990 ms**（`report.md:239`，单次采样，`:241` 自认 cause UNKNOWN），而 v3 的**硬顶路径根本不过 `cooldown_s`**（slices W3.3），`quiet_s`/`cooldown_s`/`hard_fragments` 又是**用户可写、彼此不校验**的配置键（slices W1.3）⇒ 两次 prune 可以落进同一个读窗口。v4 把它变成数值事实：**任何两条 prune 的开火时刻间隔 ≥ `effective_spacing = max(cooldown_s, MIN_CYCLE_SPACING_S)`，与触发路径（软/硬/verb）无关、与用户配置无关**（`MIN_CYCLE_SPACING_S = 20.0` 是代码常量，配置只能抬高不能压低，§12）。 | §7.5、§12、`report.md:239,241` |
| 为什么 20 s 就够（算术，不是概率） | 记读窗口上界 `W = READ_WINDOW_MAX_S = 8.99`。第一次 prune `p1` 落在第一窗内 ⇒ `p1 ≥ t0 − W`（`t0` = 第一窗结束）；重试窗从 `t0` 开始；第二次 prune `p2 ≥ p1 + 20`。第二次尝试失败需要 `p2 ≤ t0 + W`。三段连起来得 `t0 − W + 20 ≤ p2 ≤ t0 + W` ⇒ `20 ≤ 2W = 17.98`，**矛盾** ⇒ 第二次失败在 `W ≤ 10 s` 前提下**不可达**。 | INFERRED（由 MEASURED 8,990 ms 与常量 20.0 推出） |
| `self._table`（daemon 自己的长活句柄） | `maintain()` 在**写锁内** `checkout_latest()`，所以句柄总指向最新可读版本；**读者永不改这个句柄**（I-4，见 W2.8 新形状） | §6.2 |
| 任何**显式钉住旧版本号**的调用者（评测 pin、将来的时间旅行读、`tests/test_lancedb_embedded.py:649-663` 那种 pinned handle） | **立刻可预测地失败**：`ValueError: Version 4001 no longer exists. Was it cleaned up?`（MEASURED，`report.md:252-254`） | 这是契约，不是意外 |
| 短命跨进程读（`doctor` / CLI / eval） | 打开即读最新 ⇒ 正常；只有在清理窗口内读了刚被删的版本才会遇 `ValueError`，且它们**没有**本进程的重试 | 残余风险，§6.3(b) |

**重试的具体形状（W2.8，必须一字不差地实现）**：

```
def _latest_version_fresh(self) -> int:
    # 最新版本，从数据集现读；读者线程不碰 self._table（那个句柄归写锁）。
    return int(self._db.open_table(self.table_name).version)

def snapshot_read(self, filter) -> list[ChunkStamp]:
    try:
        return self._pinned_scan(self._table.version, filter)    # 热路径不变：只读一个属性
    except ValueError as exc:
        if _VERSION_GONE not in str(exc):                        # 窄化：只认 "no longer exists"（I-3）
            raise
        self._state.snapshot_pin_retries += 1
        logger.warning("snapshot pin pruned; re-pinning once")
    try:
        version = self._latest_version_fresh()                   # 新鲜的 latest；**不** checkout_latest
        return self._pinned_scan(version, filter)
    except ValueError as exc:
        if _VERSION_GONE not in str(exc):
            raise
        self._state.snapshot_pin_lost += 1
        raise SnapshotPinLost(str(exc)) from exc                  # typed：503，绝不返回空集

def _pinned_scan(self, version: int, filter) -> list[ChunkStamp]:
    snapshot = self._db.open_table(self.table_name, version=version)
    where = self._filter_sql(filter)
    total = snapshot.count_rows(filter=where)     # count_rows 与全部分页在同一句柄上
    ...
```

五点纪律：①重试**只有一次**（不设循环上限的隐藏参数，不重试到成功）；②重试的 pin **必须来自新鲜的 latest 读**（`_latest_version_fresh()`），**不能**用 `self._table.checkout_latest()`——后者在读者线程上改共享句柄，与写锁内的 commit 争同一个 `Table` 对象（I-4），而它换来的「新鲜度」用一次只读的 `open_table` 就能拿到；③重试**只认**「版本已不存在」这一种 `ValueError`（消息含 `no longer exists`），其它 `ValueError` 原样抛（I-3）；④第二次失败**抛 typed 异常**而不是返回空集——空集会被 assembler 当成「没有新 chunk」的合法答案，那是**静默的数据错误**；⑤`_latest_version_fresh()` 只在重试路径调用，**热路径一个字节不变**。

**第二次失败的召回面结局（B-2 要求显式声明；v3 把这一步留成「未发现」）**：

| 面 | 结局 |
|---|---|
| hook 的 recall POST（fire-and-forget，本仓 fail-open 惯例） | 非 200 ⇒ 这一轮**没有注入记忆**，对话照常继续；不重试、不阻塞 turn |
| 直接调 `POST /memory/recall` 的客户端 | **`503`** + `{"detail": "recall_snapshot_unavailable"}`（由 `app.py` 的 `@app.exception_handler(SnapshotPinLost)` 给出）——**不是** 500 的通用体，也**不是** 200 + 空集 |
| 数据 | 不丢：维护只删旧版本，行仍在最新版本里；下一轮 recall 正常 |
| 计数 / 告警 | `snapshot_pin_lost` +1、一条 WARN（同因不重复刷），`/maintenance/status` 可见。**它非零 = 目标机器的 `READ_WINDOW_MAX_S` 被低估** ⇒ 重测并抬高 `MIN_CYCLE_SPACING_S`，不是「加宽 except」 |
| 为什么仍不断言「总能成功」 | 8,990 ms 是**单次采样**（`report.md:239,241`）。20 s 的界建立在这个上界上；界若失效，`snapshot_pin_lost` 把它变成现场可见的事实，而不是一个静默的空集 |

**分页路径怎么被保护（I-3：`except ValueError` 窄化之后必须回答的问题）**：①`_pinned_scan` 的 `count_rows` 与**全部**分页都跑在同一个 `snapshot` 句柄上（`lancedb_embedded.py:435-442`），该句柄自己钉住版本，翻页不跨版本；②`cleanup_older_than` 只删「属于更老版本的文件」（`table.py:1787-1789`），所以只要被钉的版本还在，引擎就把它的文件视为在用；③维护间隔下限把一次读 episode 内的 prune 限制为 **≤1 次**，因此「版本在读**中途**被删」需要引擎在有读者的情况下删掉自己保留版本的文件，这是一个**未观测到**的失败形态（`[未验证]`；修复它的测量 = B-1b② 的真实并发形状记录**每一个**逃逸异常的类型）；④若它真的发生，异常**不被吞**：不是 `no longer exists` 的 `ValueError` ⇒ 不重试、原样抛出，并出现在 B-1b② 的计数里。**STOP 条件**：B-1b② 若观测到任何「读中途文件消失」的形态，回设计（slices §5），不许用「加宽 except」绕过去。

**as-is 边界（必须进 docs）**：本设计**把版本号从「只增不减的只读标识」改成「有效期到下一次维护 cycle」**。任何依赖「旧版本永远可读」的机制（现有测试里的 pinned handle、评测 pin、未来的重放读）都必须改为**在维护前复制数据集**（本仓已有该纪律：S0 的 `snapshot_pristine` 就是复制到 temp 再读，`realcorpus_recall/cli.py:168-170`）。这条边界不写清楚，就会有人用「压完再读旧版本」当作验证手段并在第一次清理时炸掉。

### 6.5 选项空间（让 owner 的确认决定看得见）

| 选项 | 机制 | 回收 | 代价 / 风险 | 判定 |
|---|---|---|---|---|
| **A 只压不清**（v1 的实际行为，最坏） | `optimize()` 默认参数 | **0 字节，且每 cycle +2 manifest +1 data 文件** | 跑步机；代价随历史深度增长（22.27 s / 4,158 版本） | **拒**（实测证伪） |
| B 压 + 版本清理（`timedelta(0)`，`delete_unverified=False`） | 本设计默认 | 版本文件与其拥有的 data 文件（docstring 语义 `table.py:1787-1789`；**幅度由 B-9 定**） | 旧版本号立刻失效；跨进程旧版本读、以及本进程的 `snapshot_read` 必须走 §6.4 的重试 | **默认选 B** |
| C 压 + 版本清理 + 残留回收（`delete_unverified=True`） | 显式 `maintain --reclaim`（**且必须持租约**） | B 的全部 + 不属于任何版本、不足 7 天的残留 | 引擎级警告：可能损坏 dataset（§6.3b） | **选 C，但只作 opt-in verb**，不进后台循环 |
| D 年龄保留（`timedelta(days=K)`） | 配置轴 | 与 B 相同，但保留 K 天历史 | 探针无法验证（无法制造「记录时间早于 K」的版本）；计数在 K 内无界 | **不默认**，列为 OD-4 |

推荐：**B 为后台循环的唯一模式，C 为显式 verb，D 留给 owner**。理由：B 是唯一被实测证明会回收、又不触发引擎级「可能损坏」警告的形态；C 的风险用「显式 + 排他（租约）+ 状态可见」隔离；D 无法在本机被验证，把它设成默认等于让设计依赖一条读数（`[未验证]`），而不是一条测量。

## 7. 谁压实、何时（触发）

### 7.1 三条硬约束（不变）

- **C1（不得上 recall 线）**：任何 20-60 秒级的重写都不能出现在一次 recall 的调用栈上。recall 线上已有的存储调用是 `search`（`:354-377`）、`snapshot_read`（`:433-443`）、`count_rows`（`:458-460`）。维护路径不得被其中任何一个触发。
- **C2（`up` 不得等待）**：`cmd_up` 打印地址后即可用（`cli.py:329-388`），lifespan 的 boot 序列已有一串必须完成的活（`app.py:1130-1244`）。把 20-60 s 的重写塞进去等于让 `up` 卡死。
- **C3（必须自愈）**：只靠手动，表会按 ingest 速率无界增长（每 drain 一片，实测）。阈值化触发是必需项——**但「自愈」不等于「首次迁移也自动」**，后者是 OD-3 的 owner 决定（§7.4）。

### 7.2 判据（读什么）+ 一个实现陷阱

判据：`Table.stats()["fragment_stats"]["num_fragments"]` + `Table.version` + `total_bytes`，外加**一次目录列表**（§9.3 的 `version_files`、B-8 的代价上限）。

**实现陷阱（必须进实现）**：0.36.0 的 `Table.stats()` 运行期返回 **plain dict**（`{'total_bytes':…, 'fragment_stats': {'num_fragments':…}}`），而类型注解是 `TableStatistics` 数据类（安装版 `table.py:6072-6110`）。因此 `stats().fragment_stats.num_fragments` 会在运行期 `AttributeError`，而 **mypy 不会报错**（注解是对的、运行期是错的）。落地要求：`fragments()` 用**字典访问 + 显式校验**（键缺失或类型不符 → `MaintenanceUnavailable`，fail-open），并让 B-1 的属性访问变异把它变红。

**耗时**：`[未验证]`（预期毫秒级；修复：B-8 的 20 次采样，若 p50 > 50 ms 则判据读移入线程）。备选判据「本进程自上次压实以来的 commit 计数」被拒：重启即失忆、外部写者不计入 ⇒ 判据失真。

### 7.3 软触发与静默窗（I-3 的修正：把「强化永不推迟」换成实测的非零贡献）

- 软触发：`fragments >= min_fragments` **且** 距「碎片计数最后一次**增加**」超过 `quiet_s`。
- **静默窗的定义**：`last_grow_at` := 维护循环观察到的、`num_fragments` **最后一次增加**的 tick 时间。它**只由计数增加推进**，不区分来源（ingest 或强化）——这是一个**纯观测**规则，不需要写路径钩子，也不需要知道是哪个写类。
- **v2 的错误措辞**：v2 写「强化写不改变计数，所以它永远无法推迟压实」——这与它自己 §4.1/§4.2 的 **0.01 片/commit**（压缩后表 +1 片 / 100 commits，`report.md:75`）直接矛盾。v3 如实写：
  - 强化的碎片贡献是 **非零但极小**：0.01 片/commit ⇒ 1,000 次 recall ≈ 10-20 片（`report.md:75,279-281`）。
  - 因此一次强化引起的 +1 片**会**把 `last_grow_at` 推后 `quiet_s`，即**最多推迟一个 `quiet_s`**；由于每次推迟都要求一次真实的计数增加（每 100 次 recall 才一次），在 `hard_fragments = 256` 的硬顶面前**不可能无限推迟**：强化最快的推迟速率是 `quiet_s / (100 commits × 0.10 s)` ≈ `15 / 10 s` = 1.5 倍实时……**这个上界对「压缩后表 + 高频 recall」是紧的**，所以硬顶不是装饰，而是必要的兜底（§7.4），并且 B-7 的脚本序列里必须**显式包含一次强化引起的 +1**，证明「推迟会发生、且硬顶仍然触发」。
  - 代价（如实）：静默窗的分辨率 = `tick_s`（§7.6），即最多晚一个 tick 判定。
- 这同时修掉 v1 的自激 bug：v1 让「任一**写事件**」重置 `last_write_at`，而强化 tick 每 2 s 一次 ⇒ 静默窗永远不满足。

### 7.4 硬顶与首次迁移闸（I-7 的修正：一个 owner 决定，代码跟着它走）

`fragments >= hard_fragments` 时**无视静默窗**直接压实（C3 的兜底，也是忙碌系统的实际主路径）。

**首次迁移不再由硬顶自动执行**。v2 在三处给了三种说法（§13 的「1x 首次走显式 verb 或闲置期硬顶」、§7.4 的「硬顶是唯一自动路径」、§10.1 的「默认全关」），并顺带替 owner 做了决定（I-7）。v3 的做法是**把决定留在 §15-OD-3，代码只跟随**：

```
maintenance.first_migration = "verb" | "auto"     # 默认 "verb"（fail-closed）
```

- `first_migration = "verb"`（默认）：当 `fragments()` 超过 `first_migration_fragments`（默认 = `hard_fragments`）时，后台循环**只记一条 WARN 与状态行**（`first_migration_pending`），把压实留给 `maintain --compact`。理由：首次迁移是 20-62 s 的锁持有 + 磁盘峰值（§9.4），它的代价必须由人看见。
- `first_migration = "auto"`：硬顶照常自动压，等价于 v2 的实际行为。
- 两种取值下，**稳态**（压完一次之后）都由同一个阈值路径驱动（§7.3），只有「第一次」不同。
- 三个选项与**实测的锁持有成本**见 §15-OD-3（这是 v3 唯一新增的配置键，P1 注册）。

### 7.5 显式 verb

`POST /maintenance/compact`（走全局 `auth_middleware`，`app.py:1368`）+ `POST /maintenance/reclaim`（选项 C）；由 `mnemoseed-local maintain --compact|--reclaim|--status` 调用。绕过阈值但**仍串行化在写锁之后、仍要求租约、仍服从 `MIN_CYCLE_SPACING_S`**（§6.4：距上次 prune 太近时返回 `too_soon` 并带 `retry_after_s`），且与后台循环共享一个「已有维护在进行」的排他标记（`try` 语义，不排队：第二个请求 `409 already_running`）。

**两条不变式、两个不同的理由，别混**：①**排他标记**（W3.6）保证两次 prune **不重叠**——这是锁的正确性；②**`MIN_CYCLE_SPACING_S`** 保证两次 prune **相距够远**——这是 §6.4 重试论证的**唯一**前提。v3 只写了 ① 并把它当成 ②，这是 B-2。两者都在 `maintain()` 内部实现（单一实现点，循环与 verb 自动继承），由 **B-12d** 同时钉住。

### 7.6 `tick_s`：boot 期计算并记录，不在 `load_config` 里硬校验（I-4 的修正）

v2 的做法是一个可校验不等式 `tick_s ≤ hard_fragments × 0.074`，它有两处硬伤：

1. **它否掉了自己的验收场景。** slices §5/§7 用「阈值 = 8」做脚本场景；按该不等式，`hard = 8` 要求 `tick ≤ 0.59 s`，而默认 `tick_s = 5.0 s` ⇒ 默认配置下这个场景**非法**。一个把自家验收脚本判红的不等式不能当校验器。
2. **它把「方向」说反了。** v2 写「`0.074` 随机器变慢而变大 ⇒ 上界变宽，方向保守」。真实情况：`0.074 s/片` 是探针机器上**最快**的碎片增长间隔（压缩后表 74 ms/drain，`report.md:76`）；该不等式用的是「最坏增长速率」，因此常数 **越小**（机器越快）边界越紧。用一台机器的常数去校验另一台机器，只能保证「这台机器上成立」；更快的机器上 `tick_s / interval` 更大，越过硬顶的 overshoot 更大。这不是「保守」，是**把一次实测当成跨机器定律**。

v3 的处置：

| 层 | 做法 |
|---|---|
| `load_config` | 只做**范围**校验：`ConfigError("maintenance.tick_s", …)` 当 `not (0 < tick_s <= 60.0)`（口径同 `config.py:822-828`）。不做与 `0.074` 的比较。 |
| boot 期 | 计算 `per_tick_growth_bound = tick_s / FRAGMENT_INTERVAL_S`（`0.074`，标注「探针机器实测」）并 INFO 一行；若 `> hard_fragments` 再 WARN 一行（`hard_ceiling_overshoot_bound=N`）。**日志，不是拒绝。** |
| 现场 | 判据读的是**观测到的** `num_fragments`，所以 overshoot 只影响「越过硬顶后多久被发现」= 一个 tick，不影响正确性。 |
| 跨机器 | `0.074` 标 `[未验证]`（对目标机器）；修复它会的那次测量 = M5 的 100-drain 计时（§11 B-12c 的 curve pass 顺带产出），产出后写进该机器的部署说明，**不改代码常数**。 |

默认 `tick_s = 5.0 s` ⇒ 探针机器上 `per_tick_growth_bound ≈ 68` 片（5.0 / 0.074）；`hard_fragments = 256` 时约 26 % of hard。**这两个数只作日志对照，不作门。**

**v4 的数值诚实（B-2 的延伸：把节奏上限算对）**：上面的 bound 用 `tick_s` 算，但 `tick_s` 只是「多久看一次」，真正的节奏上限是**两条 prune 的最小间隔** `effective_spacing = max(cooldown_s, MIN_CYCLE_SPACING_S)`（§6.4/§12）。v4 的 boot 日志改为打 `effective_spacing` 与 `per_cycle_growth_bound = effective_spacing / FRAGMENT_INTERVAL_S`（`per_tick_growth_bound` 保留，只作对照）。**这会让一个 v3 就存在的矛盾变可见，但不替 owner 裁决**：`cooldown_s = 300` 与 `hard_fragments = 256` 在探针机器上不能同时成立（300 / 0.074 ≈ 4,054 ≫ 256）。自洽判据只有一条：**`hard_fragments ≥ effective_spacing / FRAGMENT_INTERVAL_S`**（探针机器上 `effective_spacing ≥ 20 s` ⇒ `hard_fragments ≥ 270`），而 `cooldown_s` 与 `hard_fragments` 都仍是 `[未验证]`，由 M5 的曲线按 §12 的派生规则一起回填。**唯一在代码里被钉死的是下界 `MIN_CYCLE_SPACING_S = 20.0`（安全性），不是上界（节奏）。**

## 8. 锁纪律与 teardown

### 8.1 五条锁纪律（v1/v2 的四条 + v3 的租约）

1. 压实是 `LanceDbEmbeddedStore` 的**成员方法**，在 `self._write_lock` 内对 **`self._table`** 调 `optimize()`，返回前 `self._table.checkout_latest()`。
2. **禁止第二句柄**：不得 `self._db.open_table(...)` 另开表对象来压实（否则本 store 的 `self._table` 变陈旧；实测「另一句柄的 commit 直到 `checkout_latest()` 才可见」，`…profile.md:74`）。
3. **禁止跨进程**：CLI/评测脚本不得直接打开 live store 压实，只能打 daemon 端点（M4-W4.2）。
4. 压实**不新增**进程内锁语义：不引入 `RLock`、不改变获取顺序、不在持锁期间调用任何会再次取该锁的成员（`upsert_chunks` 内部 `_find_row` 是读，不取锁）。
5. **回收权由租约给出（§10.5）**：`maintain()` 与 `--reclaim` 在任何锁之前先验证「本进程持有**本 home** 的租约」（`lease_owned_by_this_process(process_home())`），否则 `refused_lease`。

### 8.2 B-2 的闸门：G1-G4（v3 把「强化写点」也纳入）

**失败的形态（v2 只写了后半段，漏掉了前半段——这是 B-2）**：

```
app.py:1264   app.state.memory.close()                      # 在事件循环上，同步调用
memory.py:807   self._reinforce_closing = True
memory.py:808   self._flush_reinforcement()                 # 默认 timeout=15.0（:1005）
memory.py:810   self._reinforce_thread.join(timeout=10.0)   # 再等 10 s
memory.py:990   → _reinforcer.record_hits(...)              # 该线程正在这里
                  → update_weights / update_chunk_state     # 无超时地 acquire 写锁
lancedb_embedded.py:317-318 / :345-346
```

一次在飞 `optimize()`（20-62 s，`report.md:127` 是 30.20 s，语料上 `…profile.md:73` 是 61.9 s）持有写锁 ⇒ `_flush_reinforcement` 烧满 15 s、`join` 再烧 10 s、**事件循环被同步阻塞 25 s** ⇒ `/healthz` 不答 ⇒ watchdog 在 ≈11 s 击杀线附近动手；而这 25 s 里 `app.py:141-145` 那条「≈10 s 预算」早已被击穿。**这是 v2 声称「只花延迟」的实际反面。**

**四道闸**：

| 闸 | 机制 | 语义 |
|---|---|---|
| **G1 协作式 stop 标志** | 维护循环持 `threading.Event`；`maintain(stop=…)` 在**取锁前**、**取锁后/进 optimize 前**、**返回后**各检查一次 | 已置位 ⇒ 返回 `stopped`，不开新一轮。**不能中断已经在飞的 `optimize()`**（单次 native 调用，不可取消）——如实写，不假装 |
| **G2 有界取锁（维护侧）** | `maintain()` 用 `acquire(timeout=MAINT_LOCK_ACQUIRE_TIMEOUT_S)` + 轮询 stop 标志；超时 ⇒ `busy` | 「排队中的压实」永远无法在 teardown 期间抢到锁 |
| **G3 有界取锁（排水侧）** | `begin_teardown()` 后 `upsert_chunks` 的取锁改为 `acquire(timeout=TEARDOWN_WRITE_LOCK_TIMEOUT_S)`；超时 → 抛 `StoreBusyDuringTeardown` | drain 变成 **failed**（不是被 wedged 成 abandoned），**且 applied 水位不推进** ⇒ 信封仍在 meta 里，重放覆盖。只在 teardown 窗口内生效 ⇒ 日常写路径失败面零变化 |
| **G4 有界取锁（强化 / 衰减 / dream 写点）** | **v3 新增**：同一个窗口内，`update_weights`（`:317`）、`update_chunk_state`（`:345`）、`mark_consolidated`（`:249`）也走有界取锁 → 超时抛 `StoreBusyDuringTeardown` | 强化线程**立即**失败返回而不是把 `_flush_reinforcement` 拖满 15 s；`_reinforce_loop` 的 `except Exception`（`memory.py:996-997`）把它记成「reinforcement write failed; dropped」——这正是该路径既有的 best-effort 语义；衰减扫描的 `except Exception`（`sweeper.py:164`）同理。**窗口外 `timeout=None`，语义逐字不变。** |

**实现形态（DRY，一条路径）**：不要在方法里各写一遍 `if self._teardown`。加一个**内部上下文管理器** `_write_guard()`：窗口外 `acquire()`（阻塞，`timeout=None`，语义逐字不变），窗口内 `acquire(timeout=TEARDOWN_WRITE_LOCK_TIMEOUT_S)`，**并且必须检查返回值**（N-10：`threading.Lock.acquire(timeout=…)` 返回 bool，`with lock:` 不会替你检查 ⇒ 写成 `if not acquired: raise StoreBusyDuringTeardown`，`__exit__` 只在取得成功时 `release()`；不检查就会把「没拿到锁」当成「拿到了」，G3/G4 变成最坏的一种假闸门）。然后**替换所有 `with self._write_lock:`** 为 `with self._write_guard():`（`lancedb_embedded.py` 的 7 处：`:153` `upsert_chunk`、`:222` `upsert_chunks`、`:241` `delete_chunk`、`:249` `mark_consolidated`、`:258` `purge_range`、`:317` `update_weights`、`:345` `update_chunk_state`）。`maintain()` 自己**不用**它：它有自己的 `MAINT_LOCK_ACQUIRE_TIMEOUT_S` + stop 轮询（§8.2-G2）。**这是本设计唯一触碰既有写路径形状的地方：只改「怎么取锁」，不改「锁里做什么」。**

**N-12：闸门必须落在同一个实例上**。`begin_teardown()` 是**实例属性**，而端口面有三层：`app.state.stores.vector`（真正的 `LanceDbEmbeddedStore`）、`RecallVectorView(stores.vector)`（`memory.py:718` 的纯透传包装）、`WritingPipeline(store=stores.vector)`（`app.py:1025`）。三者必须指向**同一个** store 对象，否则闸门静默失效（排水与强化写会穿过一个没置位的锁）。因此：①teardown 调 `stores.vector.begin_teardown()`；②B-6 **断言身份**（`app.state.memory._recall_view._inner is app.state.stores.vector` 且 `stores.vector` 的闸门已置位），而不是断言「某个 store 被置位」；③`build_stores` 每进程只建一次同一实例（`up` 的预构建与 daemon 是**两个进程**，各有自己的闸门与租约，§10.5）。

**I-5：`mark_consolidated` 的 dream safe-clear 接缝（分析，不是豁免）**。`mark_consolidated` 的唯一生产调用点在 dream 的 safe-clear：`dream/snapshot.py:363-379`（`_mark_consumed` / `_mark_range_legacy`）← `purge_snapshot` ← `app.py:857` 注入的 `purger` ← `dream/trigger.py:355-359`。G4 在这里抛 `StoreBusyDuringTeardown` 的后果链是：①`trigger._finish`（`:356-359`）把它吞成一条 WARN「safe-clear failed …; snapshot stays journaled」（该路径本来就是 best-effort，merge 已提交）；②`rec.state` 仍回 `IDLE` ⇒ dream 不卡死，也**不会**重试 safe-clear——因为 `purge_snapshot` **先把 `MERGE_DONE` 写进 journal 再调 store mark**（`snapshot.py:336-341`），重入时 `:327-328` 直接返回 0；③这些行停在 `consolidated=false`（**不是数据丢失**：行与 provenance 都在），下一轮 dream 的 delta 选择会把它们当未消费行再消费一次（重复的图写入工作量，有界）。结算：**不 wedged、不丢行、不重复 merge**，代价是「一次多算」。因此 `mark_consolidated` **保留在闸门清单里**——不放进去它就会在 teardown 里把一个 20-60 s 的 `optimize()` 等到天荒地老，那正是 B-2 的原病灶。B-6 若有 dream 在飞，必须把这条 WARN 计入预期（`[未验证]`：本批不构造在飞 dream；修复 = M6 的一次端到端 dream 观测）。

**N-13：`memory.reinforce` 会吞掉 G4 的拒绝，必须写明**。`MemoryService.reinforce`（`memory.py:2757-2761`）**同步**调 `self._reinforcer.record_hits(...)`，异常被 `except Exception` 吞成 WARN 并返回 `{"status": "ok"}`。所以 teardown 窗口内一次 `/memory/reinforce` 的结局是：写失败 → 端点仍回 200/ok → 调用方（hook）看不出。这是该路径**既有的** best-effort 契约（与钩子的 fire-and-forget 一致），v4 不改变它，但**必须写出来**：`StoreBusyDuringTeardown` 在这条路径上**不会**变成错误码，只会变成一条 WARN。B-6 的 (b′) oracle 正是靠这条 WARN 的**时刻**判 G4 是否生效。

**残余风险如实记**：G1/G2 只能挡住「还没开始」的压实；**已经开始的 `optimize()` 仍会持锁到结束**。压小它的不是标志，而是 §6.2 的策略：每 cycle 都清理 ⇒ 版本深度不累积 ⇒ 下一次调用的 prune 扫描很浅（实测 202 版本 / 200 片 = 0.61 s，是稳态的上界，INFERRED）。首次面对存量胖表（1,661 片）仍是数十秒——所以那一次必须走**显式 verb（默认）或 owner 选择 auto**（§7.4、OD-3），并且用户要看到日志（§10.6）。

### 8.3 teardown 顺序（写死；B-2 的修法含预算表）

```
1. maintenance.request_stop()                                   # G1
2. stores.vector.begin_teardown()                               # G3/G4，必须在排水与 memory.close 之前
3. 取消并 await decay/scheduler/idle_flush 任务（现有 app.py:1249-1256）
4. await decay.close(2.0)                                       # 现有 app.py:1257-1262
5. await _close_memory_bounded(app.state.memory)                # v4：专用 daemon 线程执行器 + 有界 deadline，超时记账后继续
6. await dream_worker.stop()                                    # 现有 :1269
7. drain lane flush：submit 全部 session → await lane.stop()     # 现有 :1276-1294；现在取锁有上界
8. await stores.close()                                         # 现有 :1296-1298
9. 释放租约（§10.5），必须**在** stores.close() 之后；**第 5 步超时也必须走到这一步**（B-1）
```

**为什么第 5 步是「专用 daemon 线程执行器 + 有界 deadline」而不是 `asyncio.to_thread`（B-1 的修法）**：

| 事实 | 证据 | 后果 |
|---|---|---|
| `memory.close()` 是**同步**的 | `memory.py:802-821` | 放在事件循环上会让 `/healthz` 与所有请求停摆 |
| `close()` 内部：`_flush_reinforcement(timeout=15.0)`（`:1005-1015`）→ `put(None)` → `join(timeout=10.0)`（`:810`）→ `self._retriever.close()`（`:821` → `hybrid.py:178-188` 的 `DaemonExecutor.close(2.0)`） | 源码 | 内部上界 ≈ **27 s**，**不是 25 s**——v3 漏了 retriever close 那一档，并在预算表里把它**重复计了一次** |
| `asyncio.to_thread` 用的是 loop 的**默认执行器**（`ThreadPoolExecutor`），worker 是**非 daemon** 线程；`asyncio.run()` 收尾时调 `loop.shutdown_default_executor(THREAD_JOIN_TIMEOUT)` 并**等它 join** | 本机 Python 3.14.7：`asyncio/runners.py::Runner.close`、`asyncio/base_events.py::shutdown_default_executor`、`THREAD_JOIN_TIMEOUT = 300`；daemon 经 `uvicorn 0.52.3 Server.run → asyncio.run` | **v3 的「线程是 daemon 线程，超时后随进程消亡」是假的**：超时后进程还活着等这个 worker，直到 `close()` 自己返回（上界 ≈27 s，硬顶 300 s） |
| v3 的第 5 步**没有 try** | v3 §8.3 原文 | `wait_for` 的 `TimeoutError` 会**逃出 lifespan 生成器** ⇒ 第 6-9 步（dream stop、排水车道、`stores.close()`、释放租约）**全部不执行** ⇒ 立即可见的 `up` 会继承 `refused_lease` |
| 而 1.0 s 的 deadline 必然早于 1.5 s 的排水闸门超时 | v3 的 `MEMORY_CLOSE_TIMEOUT_S=1.0` vs `DRAIN_TEARDOWN_LOCK_TIMEOUT_S=1.5`（§12） | 只要强化写真的在等锁，第 5 步**必然**超时 ⇒ 上面那条不是理论风险 |

**v4 的形态（与既有 `decay.close` 的处理同构，`app.py:1257-1262`）**：

```
async def _close_memory_bounded(memory) -> None:
    executor = DaemonExecutor(max_workers=1, thread_name_prefix="mnemoseed-memclose")
    try:
        await asyncio.wait_for(asyncio.wrap_future(executor.submit(memory.close)),
                               MEMORY_CLOSE_TIMEOUT_S)
    except Exception as exc:            # TimeoutError 也是 Exception；与 decay.close 同一形态：记账 + 继续
        state.memory_close_deferred += 1
        logger.warning("teardown: memory close deferred (%s); continuing", type(exc).__name__)
    finally:
        executor.close(0.0)             # 只置 closed，不 join 被放弃的 worker
```

四条纪律：①**超时不是失败**，但它的真实性来自 **worker 是 daemon 线程**（`util/daemon_executor.py:1-11,59-65`：不注册进解释器的退出 join 集合，随进程消亡），这正是 `DrainLane` 已有的先例（`app.py:649-659`「the abandoned worker stays a daemon thread and dies with the process」）——**不是** v3 那条「`to_thread` 是 daemon」的错误前提；②`except` 必须**吞掉并继续**：第 6-9 步是本设计对「不吞排水、不丢租约」的全部保证，任何一条路径都不许跳过它们；③`executor.close(0.0)` 只标记关闭、不 join，被放弃的 worker 后续的写会被 G4 拒绝（`begin_teardown` 已置位），所以「放弃一个 worker」不会变成「在 `stores.close()` 之后偷偷写」；④deadline 与闸门超时的关系被钉死：`TEARDOWN_WRITE_LOCK_TIMEOUT_S = 0.5 ≤ MEMORY_CLOSE_TIMEOUT_S / 2`，把余下的 ≥ 0.5 s 留给 flush/join/retriever 尾部 ⇒ 第 5 步不因「闸门等待」而常态超时（v3 的 1.5 + 1.0 组合做不到这件事，§12）。

**预算表（v3 重算，替换 v2 引用的 9 s）**：

| 段 | 上限 | 依据 |
|---|---|---|
| dream stop | 5.0 s | `DREAM_STOP_TIMEOUT_S`，`app.py:146` |
| retriever close | **0 s（不进总账）** | 它在 `memory.close()` **里面**（`memory.py:821`），被 `MEMORY_CLOSE_TIMEOUT_S` 覆盖；v3 的 2.0 s 那一行是**重复计账**（`RETRIEVER_CLOSE_TIMEOUT_S` 是它自己的内部上界，`hybrid.py:76,188`） |
| **memory close** | **1.0 s**（`MEMORY_CLOSE_TIMEOUT_S`） | v4：整段上限；内部上界 ≈ 27 s（15 flush + 10 join + 2 retriever），G4 生效时实际 ≈ 0.5 s；**超时记账后继续** |
| drain lane | 2.0 s | `DRAIN_STOP_TIMEOUT_S`，`app.py:152`（**整队**预算，不是每 session） |
| stores close | ~1.0 s | `app.py:141-145` 的既有估计 |
| **lifespan 合计** | **≤ 11.0 s** | watchdog 的 refused-grace 击杀线 ≈ 11 s（10 s grace + 1 s probe，`app.py:144-145`） |
| **进程退出（v4 新增）** | **+0 s** | 第 5 步的 worker 是 daemon 线程（`util/daemon_executor.py:59-65`），`asyncio.run` 的收尾**不 join** 它 ⇒ 进程退出不等第 5 步。**v3 的 `to_thread` 形态下这一行是「≤ 27 s」**（`Runner.close` join 默认执行器）——那就是 I-2 的账 |

**这张表要说实话（v4 重算）**：①**11.0 s 是 *lifespan* 预算，不是进程退出预算**（I-2）：v3 的 `to_thread` 形态下，即使 lifespan 按预算返回，进程还要在 `asyncio.run` 的收尾里 join 那个默认执行器 worker（上界 ≈27 s，硬顶 300 s）；这段时间 `off` 的客户端轮询（`_OFF_POLL_TIMEOUT_S = 15.0 s`，`cli.py:422,531`）**已经超时**，它会打印「daemon is still running; memory service disabled」并返回 1——**这就是用户看到的那 25 s**（N-14：上界是 `_OFF_POLL_TIMEOUT_S`，不是 watchdog 的 11 s 击杀线；watchdog 只管 `/healthz`，进程可能已经不答 `/healthz` 却还活着）。v4 换成 daemon 线程执行器后这一行变 0，**并且这是 B-6b 的 pass 条件，不是注释**。②加进 `memory.close()` 的整段上限后，lifespan 预算与 watchdog 击杀线仍然**重合**，余量为 0 ⇒ **G4 是预算的前提，不是优化**；要把余量拿回来只能压缩某个既有档（例 `DREAM_STOP_TIMEOUT_S` 5 → 3），那是 **owner 决定**（OD-7）。③B-6 的「lifespan 墙钟 ≤ 11 s」**只是地板，不能当 G4 的 oracle**——`wait_for` 把第 5 步封顶在 1.0 s，所以「`memory.close` 段 < 1.5 s」恒真（I-1）。G4 的 oracle 是 B-6(b′)：**强化写放弃的时刻**。

**排水侧语义（NIT-3 的措辞修正）**：`DrainLane.stop()` 是**整队** deadline（`app.py:706-718`）：到点仍 pending 的才被记 `abandoned`；在 deadline 内**抛异常**的记 `failed`（`app.py:731-735`）。v2 写「超过 2 s 后车道把排水记成 abandoned」在因果上是对的，但把「failed」和「abandoned」的区别说糊了——而 B-6 的 pass 条件正是靠这个区别（`failed ≥ 1 且 abandoned == 0`）来区分「G3 生效」与「G3 失效」。v3 在 §11 的 B-6 里写死这两个计数的来源（`app.py:731-735`、`:716-718`）。

## 9. 崩溃安全、磁盘、Windows 文件锁

### 9.1 已测的一半：commit 之后被杀是安全的

四次独立 kill（0.5 / 2 / 4 / 8 s，`TerminateProcess` ≡ SIGKILL）全部得到同一结果：表可开、4,000 行完整、`list_versions()` 1..4,003 **全部可开**、`num_fragments = 1`（合并已提交）、无撕裂 manifest、**残留 4,000 个陈旧 data 文件**（磁盘上 4,001 个，`report.md:134-153`）。

因此本设计**不设 journal、不设检查点**，可恢复性由三件事给出：①**原子性**（committed manifest 与非 committed 文件之间不存在中间态——在 commit 之后的那一段上实测成立）；②**幂等性**（重跑 `optimize()` 不需要知道上次压到哪）；③**可再入性**（原生压实不重写行，失败后 store 仍可服务）。

### 9.2 未测的一半：commit **之前**被杀（UNKNOWN，必须标出来）

探针自认：4,000 片表上 commit < 0.5 s 落盘，所以 0.5/2/4/8 s 的 kill **全部落在 commit 之后**；「写在 commit 之前的窗口」**没有被击中**（`report.md:308-312` Limit 1）。

- **修复它的测量**：在 ≥ 200,000 行的副本上，让合并阶段本身超过 1 s，再以随机微秒偏移做 50 次 kill；判据 = 每次重开都满足「行数不变 + top-20 稳定 + `num_fragments ∈ {旧, 新}` + 随后一次 `maintain()` 成功」。
- **在那之前本设计的态度**：不宣称已证明，标 UNKNOWN；STOP 规则是「若该测量显示撕裂，立刻回设计并重新引入 marker/journal」（slices §5）。

### 9.3 清理后 / 被杀的压实：文件分类与 `already_compact`（I-5 的修正）

v2 有三个错，都在这一节：

1. **分类错**：v2 §9.3 把「被杀的压实留下的、不属于任何版本的文件」和「被清理版本拥有的文件」并列为两类，但**探针那次 kill 的残留不属于第一类**——`report.md:145` 明写「every version openable: yes（4,001 / 4,002 / 4,003 都可读）」，所以那 4,000 个 data 文件**是版本拥有的**（属于 1..4,001 这些仍可打开的版本）。真正的「不属于任何版本」的残留只能由**pre-commit 窗口**的 kill 产生，而那个窗口没被击中（§9.2）。v3 的分类：

| 类 | 定义 | 谁能回收 | 可观测性 |
|---|---|---|---|
| **版本拥有的陈旧文件** | 属于某个仍存在的**旧**版本（data/`_versions`） | 下一次 `maintain()` 的 `cleanup_older_than`（`table.py:1787-1789`） | 可算：`retained_bytes − live_bytes`（§9.3 第 2 点） |
| **不属于任何版本的残留（unspecified/unverified）** | 引擎写了一半、没有 manifest 引用 | 只有 `delete_unverified=True`（`table.py:1790-1794`）；**或**等它自然满 7 天后被普通清理带走 | **不可算**：没有 manifest 引用就是没有清单；它只能被显式 verb 处理 |

2. **`orphan_bytes` 的公式错**：v2 的 `orphan_bytes ≈ data/bytes − stats.total_bytes` 把**版本拥有的陈旧文件**也算进「孤儿」。v3 改名并改写：

```
retained_bytes = Σ size(data/*.lance)          # 目录里还在的文件
live_bytes     = fragments().total_bytes        # stats() 报的活字节
history_bytes  = retained_bytes - live_bytes     # = 版本拥有的陈旧文件 + （可能的）未验证残留
```

`history_bytes` **不是**孤儿字节，它是「下一次 prune 要回收的量（+ 不可分离的未知量）」。状态面只报 `retained_bytes` / `live_bytes` / `history_bytes` 三个数，**不报 `orphan_bytes`**（因为那个数需要逐个 manifest 走引用图，代价与其价值不成比例，且本批不做）。这正是 `--reclaim` 存在的理由（选项 C），也是 §9.3 第一类文件的唯一回收路径。

3. **`already_compact` 让重试路径失效**：v2 的 W2.3 定义 `already_compact` 为 `num_fragments <= 1` ⇒ **一次被杀的压实之后，表看起来已经压实（`num_fragments == 1`，实测），于是 `maintain()` 直接返回、永不 prune**，而 §9.1 说那 4,000 个陈旧文件还在盘上。v2 的 B-11（「随后一次 `maintain()` 成功并且真的回收」）因此**要求一件被自己的守卫禁止的事**——这就是「vacuous bar」。v3 的定义：

```
already_compact  ⇔  fragments().num_fragments <= 1                              # 压无可压
                且  version_files(dataset/"_versions") <= 3                    # 删无可删
```

`version_files` 用**一次目录列表**（`os.scandir`）读取，不进 manifest；干净的表上它 ≤ 3（最新 manifest + 事务/提示文件，具体值由 B-11 实测校准）。被杀的压实之后它 ≈ 4,003（`report.md:144`）⇒ 守卫不触发 ⇒ 下一次 `maintain()` 真的去 prune。**成本**：一次 17k 条目录列表在 Windows 上 `[未验证]`（预期 5-30 ms）；修复 = B-8 把它与 `stats()` 一起采样，p50 超 50 ms 就把判据读移入线程。

### 9.4 磁盘峰值

`optimize()` 先写新文件再让旧文件失效，瞬态峰值 ≥ 压实后大小 + 尚未回收的旧文件。**倍数未测** `[未验证]`（修复：M5 在压实时轮询目录占用，Windows 用 `Get-ChildItem -Recurse | Measure-Object Length -Sum`），暂定 preflight 门槛 `free >= 1.5 × retained_bytes`。ENOSPC ⇒ 被维护循环吞掉、计数、退避到下一个 cooldown（fail-open，与 `idle_flush.py:110-136` 同构）。**绝不**因为维护失败影响 recall/ingest 返回。

### 9.5 Windows 文件锁

本仓已踩过并写在注释里：并发 commit 会在 `latest_version_hint.json` 上撞（`os error 5`）并抽干 lance 的单后台循环（`lancedb_embedded.py:134-139`）；重叠 enqueue 还会让 native writer 死锁（`:268-276`）。纪律：维护只有一条执行路径（daemon 内一个排他标记 + 写锁 + **租约**，§10.5），因此不会与自己的 commit 重叠；`OSError(EACCES/EPERM/EBUSY)` 按有界退避重试 3 次、总时限有界，仍失败 ⇒ 本次放弃（不进重试风暴，先例 `07-*.md:46`）。租约本身用同一套 `msvcrt.locking`/`fcntl.flock` 原语（`daemon_state.py:72-95` 的既有实现），不引入新依赖。

## 10. 冻结面、配置与排他性

### 10.1 默认值：`enabled = false`（v2 裁决保留）

v1 的 slices 给 `MaintenanceConfig(enabled=True)`，而 v1 主设计又写「未裁决项按不启用处理（fail-closed）」——自相矛盾（QA B2）。**一律默认关**：出厂 daemon 不自动压实，用户/owner 显式 `maintain --compact` 或改配置。理由：①「几十秒的磁盘重写」是产品姿态，必须由 owner 裁（OD-2）；②默认关让所有 eval/golden home 天然安全，即使某个注入点漏了也不会压错语料。

### 10.2 全部配置注入点（穷尽）

| # | 注入点 | 作用域 | 本设计要做什么 |
|---|---|---|---|
| 1 | `config.default_config_toml()`（`config.py:944-1090`） | `init` / setup 写出的模板（`cli.py:141,154,177`），即 **GOLDEN_HOME / 新 home 的字节来源** | 只加**注释行**（`# [maintenance]` / `# enabled = false`），不加活键 ⇒ 「缺席 = 关」 |
| 2 | `bridge_sweep._config_toml`（`bridge_sweep.py:105-123`） | `corpus_baseline` / `corpus_latency_profile` / `latency_drilldown` 的 rig home | 无需改（默认关已覆盖）；M5 需要显式开时用**显式 verb**，不改配置 |
| 3 | `bridge_harness._config_toml`（`bridge_harness.py:144-…`） | `rig_freshness` 的 temp home | 同上 |
| 4 | `rescue_harness._config_toml`（`rescue_harness.py:40-…`） | rescue 标定 rig | 同上 |
| 5 | `eval/harness.py`（rig 自写 `config.toml`，`:322`） | 单元实验 rig | 同上 |
| 6 | **`isolation.pin_home_in_config`（`isolation.py:109-122`）** | S0 **每次 run** 对 work 副本做路径改写（`cli.py:175`） | 它**只改路径、不增键**；本设计**不改它**，但必须知道：任何「往 eval home 塞 `[maintenance]`」的做法都只能在 #1 或 #6 之前的字节里做 |
| 7 | `rest_client.set_config_toml_offline`（`rest_client.py:202-…`） | 离线改键的公共面 | 注册 `maintenance.*` 键后自动可用（P1），无额外改动 |
| 8 | **`isolation.daemon_env`（`isolation.py:53-56`）** | **v3 新增**：harness 起守护进程时唯一的 env 生产者（`env["MNEMOSEED_LOCAL_HOME"] = str(home)`） | R2 的生产者（§10.3）；**+1 行** `env["MNEMOSEED_LOCAL_PROTECTED_HOMES"] = str(home)`，进入 allowlist（slices §4） |

**结论**：冻结面的防御**不能**建立在「某个生成器加一行」上，只能建立在 ①默认关 ②运行期拒绝（§10.3）③**排他租约**（§10.5）三条上；配置注入只是第四道皮带。

### 10.3 运行期路径拒绝：R1 + R2（I-6 的修正：给 R2 一个真实的生产者）

```
R1（allowlist，主防线）: resolve(dataset) 必须位于 resolve(process_home) 之内
    process_home = live_home_dir()（读 env，见下）或 config.CONFIG_DIR（被测试 patch 过的值）
    ❌ 否则 → MaintenanceResult(refused_path)：不取锁、不调用 optimize、版本不变
R2（protected roots，纵深）: resolve(process_home) 命中 MNEMOSEED_LOCAL_PROTECTED_HOMES（逗号分隔）
    ❌ 否则 → MaintenanceResult(refused_protected_home)：同上
```

**R2 的 v2 病**：`MNEMOSEED_LOCAL_PROTECTED_HOMES` 在仓库里**没有任何读者，也没有任何写者**（v3 全仓 grep：只有 v2 的两处文档提到它），而 v2 的 allowlist 里也没有一个文件可以写它 ⇒ 这是一条**死信**：它看起来是防线，实际永远为假。（I-6）

**v3 的生产者与消费者（都在 allowlist 内）**：

| 角色 | 位置 | 变化 |
|---|---|---|
| 生产者 | `eval/realcorpus_recall/isolation.py:53-56` 的 `daemon_env(home, …)` | **+1 行**：`env["MNEMOSEED_LOCAL_PROTECTED_HOMES"] = str(home)`（S0 起的守护进程因此**总是**知道自己跑在一个评测 home 上） |
| 消费者 | `LanceDbEmbeddedStore.maintain()` 的 `guard_path()`（M1-W2.5） | 读该 env，逗号分隔，`resolve()` 两侧后比较 |

- 为什么选 env 而不是磁盘哨兵：`daemon_env` 是 harness**唯一**的 daemon env 生产者，一行就能给出真实信号；磁盘哨兵需要在 `pin_home_in_config` 里写一个新文件，会落在 `directory_digest(work)` 的窗口里（`cli.py:173-174`）从而打破 S0 的 pristine 恢复断言（`cli.py:168-175`）——代价明显更高。
- R2 只回答「**这个 home 本身**是受保护根」；「数据集在 home 外」由 R1 回答。两者都只是**返回值**，不抛异常。
- **判据用 `Path.resolve()` + `is_relative_to`**（Python ≥3.9 语义），不做字符串前缀比较（`GOLDEN_HOME` 与 `GOLDEN_HOME_2` 的前缀陷阱）。
- **home 必须按调用时解析**（I-8 的实现前提）：`guard_path()` 读 `os.environ.get("MNEMOSEED_LOCAL_HOME")`，缺省时读**模块属性** `mnemoseed_local.config.CONFIG_DIR`（不是 import 时绑定的局部名）。仓库既有测试正是靠 `monkeypatch.setattr(_config, "CONFIG_DIR", tmp_path)`（`tests/test_daemon.py:56-57`、`tests/conftest.py:41-44`）与 `monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", …)`（`tests/test_daemon.py:2056`）来指路的；若 `guard_path()` 绑定的是 import 时常量，这些 patch 全部失效 ⇒ 每一个合成 bar 都会被 `refused_path` 判红。

### 10.4 冻结面交互表

| 冻结面 | 交互 | 结论 |
|---|---|---|
| `GOLDEN_HOME`（`G:\Development\MnemoSeed\Golden_Home`，470 增补 §OD-A6 引用 owner 2026-11-24 裁决） | 压实/清理会重写 `chunks.lance/data/*` 与 `_versions/*`；S1a 要求 S0 序列前后 `semantic_digest_v1` 逐字节相等，而 S1c-1 把 `data/*.lance` 当语义文件 | **永不压 GOLDEN_HOME**：靠 §10.1 默认关 + §10.3 R1/R2 + §10.5 租约，不靠「往它的 config 里加一行」 |
| S0 harness 的 pristine/work 副本（`450-*`、470 增补 §5.4） | 压实会让 work 副本的物理布局变化 ⇒ `run-writes` 分类 diff 与延迟测量被动到；v3 起 `daemon_env` 还会把 work home 标成 protected | 默认关即安全；R2 让「即使有人把 `enabled` 打开」也拒绝（B-5b）；测量片（M5/M6）用**显式 verb + 自己的 temp home**控制时机 |
| 470 的 `run_write_patterns`（`data/**`、`_versions/**`、`_transactions/**`） | 压实/清理的漂移落在既有写族清单内 | 无需改 470；M6 报告必须登记「维护属 daemon 写族」，并新增一条**删除**漂移的说明（清理会减少文件，diff 必须容忍） |
| 460（recall remediation，冻结） | 不改 ranking / `ConsumedEvent` / 知识面 | 不冲突；唯一交集是 harness 的配置注入，属 additive |
| `_write_lock` 语义 | 复用，不扩展**语义**；窗口内的取锁形态变为有界（§8.2 G3/G4） | 窗口外 `timeout=None`，行为逐字不变；由 B-6 钉住 |
| `snapshot_read` 契约（`tests/test_lancedb_embedded.py` 的 pinned handle 语义） | 该测试**不跑维护**，仍绿；其前提「旧版本永远可读」在本设计下变成「到下一次维护 cycle 为止」，并且**读路径多了一次重试**（§6.4） | 不冲突；§6.4 的 as-is 边界必须进 docs |
| `tests/contract/method_mapping.py:1-7`（端口方法覆盖硬失败） | `fragments()`/`maintain()` **不进 `VectorStore` Protocol**（否则 COVERAGE 表缺项即硬失败，而 `tests/contract/*` 是 denylist） | 维护面是**驱动类的能力**，不是端口方法；M2 用鸭子探测（§10.6） |

### 10.5 单写者租约（B-3 的修法：维护的排他性变成磁盘事实）

**为什么需要它**：coordination lock 只覆盖 on/off 的转换窗口，**在 ready 后立即释放**（`daemon_state.py:41-48`；`cli.py:404` acquire → `:415` 把 `lock.release` 传给 `_up_locked`，`:382-383` 在 server ready 时调用它）。因此同一个 home 上**可以**同时有两个守护进程（`up --port 7799`），`doctor`（`cli.py:717`）与 `up` 的预构建（`cli.py:355`）也会各自建 store。在这样的世界里，「维护只由一个进程做」是必须被**强制**的不变量，不是可以被论证掉的前提。

**设计**：

```
文件：`process_home()/daemon.lease`——`process_home()` **调用时**从 `MNEMOSEED_LOCAL_HOME` 解析，缺省回落模块属性 `config.CONFIG_DIR`（W2.5 的同一条解析）。**不用 import 期绑定的 `CONFIG_DIR`**：测量进程（M5）在 import 之后才钉 home，用旧值会把租约写进已安装的 home（`~/.mnemoseed-local`），那是破红线。所有租约 API 都显式收 `home`：`acquire_daemon_lease(home)` / `lease_owned_by_this_process(home)` / `release_lease(home)`
原语：与 coordination lock 同一套（msvcrt.locking / fcntl.flock，daemon_state.py:72-95），非阻塞取得
内容：取得后写一次 {"pid": …, "started_at": …}（仅供日志与 --status；**判据是 OS 锁，不是文件内容**）
持有：守护进程 lifespan 启动时取得；teardown 第 9 步（`stores.close()` 之后）释放；**取不到不放弃，按维护周期重试**（I-7）
拒绝：拿不到 ⇒ 日志一条 WARN + 状态面 `lease_state=refused`；**守护进程照常启动并服务**；此后每个维护周期再试一次（非阻塞、O(1) 的 `flock` 尝试）
```

四条纪律：

1. **不延长 coordination lock**。它的 docstring 明写「released before the daemon continues running」（`daemon_state.py:48`），而 `off` 的轮询语义（`cli.py:420-426`）依赖它只在转换窗口内存在。租约是**新文件**，两者互不干扰。
2. **用 OS 锁而不是心跳文件**：进程被杀时内核释放锁 ⇒ **不存在陈旧租约**（崩溃自愈）；心跳需要超时判定，会把「慢」误判成「死」，而本设计最慢的操作恰恰是 20-62 s 的压实。
3. **第二个守护进程照常启动（不改 `up` 的产品语义），但**只要另一个进程持有租约**就没有维护能力。** 理由：①把「第二个守护进程」直接拒掉是一次**产品行为变更**，不在本批授权内；②第二个守护进程的写（ingest）问题在本设计之前就存在，本批不修（红线 14-10）；③本批只需要保证「第二个进程不会因为本设计而删掉第一个进程正在读的版本」——租约恰好做到这一点。**I-7 的更正**：v3 把它写成「永久失去维护能力」，那是错的。持有者是**进程**，进程一退出内核就释放锁（§10.5-2），而按周期重试让 B 在 A 退出后**一个 tick 内**拿到租约；真正会「永久」的只有一种情形——A 一直活着，那本来就是租约的语义。若 owner 要更强的语义（拒绝第二个守护进程），列为 OD-5。
4. **`maintain()` 在任何锁之前验证租约**：`guard_lease()` 调 `lease_owned_by_this_process(process_home())`——`daemon_state` 里的模块级登记**按 resolve 后的 home 键控**（守护进程启动时 `register_lease(home, handle)`），所以同一个进程同时打开两个数据集（M5 的 work 副本、harness 的 rig）时，A 的租约不会替 B 开闸。**不给 `maintain()` 加 `lease=` 参数**：一个可传入的租约就是一个可伪造的租约，生产调用只会传错。**测试可注入**：同进程的 bar 先 `register_lease(home, handle)`，而「不持租约」的 bar 用 `monkeypatch` 把 `lease_owned_by_this_process` 置 False。用模块级登记而不是「拿 pid 比文件内容」，是因为**判据必须是锁本身**：pid 文件在 `TerminateProcess` 之后会留下假阳性（poisoned lease），把「进程已死」误判成「有人持锁」。

**兜底 + 两个不同的「没有租约」（N-15：分开写，别混）**：

| 情形 | 是什么 | 处置 |
|---|---|---|
| **设计期兜底**：租约**原语**做不出来（`msvcrt`/`flock` 在该环境不可用） | 没有任何进程能证明排他 | 唯一可接受的降级是把 retention 降到「不删任何版本拥有的文件」（`cleanup_older_than=timedelta(days=3650)`，实测 prune 0，`report.md:187-191`）= **选项 A（只压不清）**；收益只剩压实（732.5 → 103.6 ms 仍成立），磁盘不回收。**不推荐**，写进 STOP 规则（slices §5） |
| **运行期拒绝**：`guard_lease()` 为假（另一个进程正持着） | 本进程**不维护** | `last_result=refused_lease`；**不做任何压实、也不做任何清理**。v3 把它和上一行混在一起，会让人误读成「还能拿压实收益」——运行期拒绝的语义是**零维护**：第二个守护进程在 A 活着时是一个纯服务进程（读 + 写 ingest），维护全部由 A 承担 |

### 10.6 拒绝是可见的，不是沉默的跑步机（I-9 的修法）

一个永久 `refused_path` 的部署如果只在 debug 里记一行，就变成「配置了维护、永远不维护、没人知道」的静默跑步机。v3 要求：

| 面 | 内容 |
|---|---|
| 日志 | `refused_path` / `refused_protected_home` / `refused_lease` 各自**每次 boot 一条 WARN**（不是每 tick），含 `dataset=<resolve 后路径>`、`process_home=<…>`、`reason=<…>`；此后同因不重复刷 |
| `GET /maintenance/status` | `{"enabled":…, "lease_state": "held"|"refused", "lease_refusals":…, "last_result": "refused_path"|"refused_protected_home"|"refused_lease"|"too_soon"|"done"|"busy"|"already_compact"|"stopped"|"error", "last_cycle_at":…, "effective_spacing_s":…, "fragments":…, "retained_bytes":…, "live_bytes":…, "history_bytes":…, "version_files":…, "pruned_pin_retries":…, "snapshot_pin_lost":…, "memory_close_deferred":…, "reclaim_active":…}` |
| `doctor` | 一行 `maintenance: disabled|refused_path|refused_lease|ok (fragments=N, history=…)`，读同一份状态结构，不自己算 |
| 计数 | `pruned_pin_retries`（§6.4 的重试次数）、`snapshot_pin_lost`（重试后仍失败）、`memory_close_deferred`（§8.3 第 5 步超时）、`lease_refusals`（§10.5 的重试失败次数）都必须进状态面：前两个是「B-1/B-2 的竞态真的发生过」的唯一现场证据，后两个是 B-1 与 I-7 的现场证据 |
| 能力探测 | **鸭子探测，不加 Capability 成员**：`_maintainable(vector) = callable(getattr(vector, "maintain", None))`；不支持 ⇒ 端点 `501 not_supported`。理由：`Capability` 是**冻结的精确列表**（`ports.py:789-806`「frozen exact list」），加成员要同步 `tests/contract/*`（denylist），代价与本特性无关。 |

## 11. 验收 bar（每条：命令 / pass / 必须 RED 的变异 / substrate）

### 11.0 通则（5 条硬规则；v4 新增第 4、5 条）

1. **隔离**：**spare port**（不碰 7788/4096）+ temp `MNEMOSEED_LOCAL_HOME` + 真实语料一律 `robocopy` 到 `%TEMP%\opencode\472-<id>\` 后再压（`eval/corpus-baseline-home` **只读**，连打开都不做——打开会写 `latest_version_hint.json`）。合成表用生产 schema（`_schema()`）与单行 `merge_insert` 建造，与探针同法。
2. **每个合成 bar 必须显式钉住自己的 home，并断言它生效**（I-8）：
   ```
   monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", str(tmp_path))     # 先钉
   assert store.process_home() == tmp_path.resolve()              # 再断言钉住了（M1-W2.5 暴露该解析）
   ```
   理由：R1 要求「数据集在进程 home 之内」，而仓库既有测试正是在 `tmp_path/chunks.lance` 上建 store 而**不钉 home**（`tests/test_lancedb_embedded.py:43-44`；`conftest.py:41-44` 只在 CONFIG_DIR 仍是真实 home 时才把它改到 `tmp_path/.mnemoseed-local`，而 store 仍然在 `tmp_path` 下 ⇒ 不在 home 内）。**不钉 home 的合成 bar 会被 `refused_path` 判红——那不是被测代码的错，是 bar 的错。** 对应的变异见 §11.3 的 **M-env**。
3. **不做「感觉更快」的验收**：所有 pass 条件是可枚举的计数/时长/序列；`doctor` 更绿不算证据。
4. **不许把被 deadline 封顶的段当 oracle**（I-1）：任何被 `wait_for(T)` 包住的段，「时长 < T」的断言**恒真**，不能当证据。要么测**事件发生的时刻**（日志/计数的时间戳），要么测**没有被 deadline 覆盖的量**（进程退出、worker 存活、下一次调用的结果）。
5. **强制发生，不许「允许发生」**（N-11）：涉及竞态/重试的 bar，必须用确定性形状**逼它发生**（事件同步、monkeypatch 一个已被 prune 的版本号）；自然并发只作补充证据——「0 次逃逸」可以断言，「至少发生一次」不能靠运气。

**Substrate（每条 bar 写明用哪个）**：
- **S-syn**：`tmp_path` 上的合成表，N 次单行 commit（快、无依赖）；**必须**同时设置并断言 `MNEMOSEED_LOCAL_HOME=<tmp>`（规则 2）。
- **S-copy**：`%TEMP%\opencode\472-<id>\corpus\chunks.lance`（robocopy 自 `eval/corpus-baseline-home`，5.02 GB，40-55 s）。
- **S-app**：**进程内** `fastapi.testclient.TestClient` + 真实 store（temp home、spare 不用端口），可 monkeypatch 引擎调用（I-2）。
- **S-home**：temp `MNEMOSEED_LOCAL_HOME` + **真** daemon（spare port），只用于**端到端可观测**的少数 bar。

| # | bar | 命令 | pass 条件 | 必须 RED 的变异 | substrate |
|---|---|---|---|---|---|
| **B-1** | 碎片传感器（含 dict 形态陷阱 + 目录读数） | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k sensor` | 合成表 25 次单行 commit 后 `fragments().num_fragments == 25`；`fragments().version == table.version`；`total_bytes > 0`；`version_files >= 25`；强化 100 次 commit 后计数变化 ≤ 2 | ① 把传感器写成 `stats().fragment_stats.num_fragments`（0.36 运行期是 dict）→ `AttributeError` → RED；② `version_files` 改用「读一个 manifest 计数」→ p50 超 B-8 上限 → RED | S-syn |
| **B-1b** | **读跨维护周期**（B-1 的修法本体；**N-11：必须强制触发，不是允许发生**） | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k pruned_pin` | ① **确定性强制形状**：线程 A 读到 `version=V` 后**暂停**（事件同步），主线程 `maintain()`（`timedelta(0)`）完成后放行 A ⇒ **A 返回完整行集**（不是异常），`pruned_pin_retries >= 1`（不是「可能 ≥1」）；② **不碰共享句柄**（I-4 的 oracle）：记录 `handle_version_before = store._table.version`，跑完①后断言 `store._table.version == handle_version_before`（重试里若用 `checkout_latest()` 就会跳 ⇒ RED）；③ **真实并发形状**（补充证据，不是 oracle）：读线程循环 `snapshot_read`、写线程循环 `upsert_chunks`、维护线程跑 3 次 `maintain()`，断言 0 个异常逃逸、每次返回的集合都是**单一版本一致集**（行数 ∈ 预期的两个合法值之一），并把**每一个**逃逸异常的类型记入报告（供 §6.4 的分页保护 STOP 判据用） | ① 去掉重试（回到 v2 的两步无锁）→ ① 的 A 抛 `ValueError: Version … no longer exists` → RED；② 重试里改用 `self._table.checkout_latest()` → ② 的句柄版本跳变 → RED | S-syn |
| **B-1c** | **第二次失败的召回面结局**（B-2 的新 bar；v3 把它留成「未发现」） | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k pin_lost`（端点半边在 `tests/test_daemon_maintenance.py -k pin_lost`） | **强制**形状：monkeypatch `_latest_version_fresh()` 返回一个**已被 prune 的版本号** ⇒ `snapshot_read` 抛 `SnapshotPinLost`；① 单元面：`snapshot_pin_lost == 1`，抛的**不是** `ValueError`；② 端点面（`TestClient`）：`POST /memory/recall` 返回 **503** 且体里 `detail == "recall_snapshot_unavailable"`（**不是** 500，也**不是** 200 + `[]`）；③ `/maintenance/status.snapshot_pin_lost >= 1`；④ 同一 store 下一次正常 `snapshot_read()` 成功（失败不粘滞） | ① 第二次失败直接抛引擎的 `ValueError`（无 handler）→ 端点 **500** → RED；② 第二次失败返回 `[]` → 端点 200 + 空集 → RED | S-syn + S-app |
| **B-2** | **压 + 清 = 不涨盘**（拆成两条断言，§9.3） | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k reclaim` | 64 次单行 commit 的表：第 1 次 `maintain()` 后 `num_fragments == 1`、`Δversion == 2`；再连跑 4 个 cycle 后：**(i) 无条件** `version_files <= 3`（版本不涨）；**(ii) 条件于 B-9**：`len(data/*.lance)` 等于第 1 次之后的值（`timedelta(0)` 单独回收 data ⇒ 断言成立；若 B-9 显示不回收 ⇒ **本断言降级为记录**、改由 `--reclaim` 覆盖，不许把「正确实现」判红） | 改成 `optimize()`（默认参数）→ 每 cycle `_versions` +2 → (i) RED | S-syn |
| **B-3** | 清理策略与旧版本契约 | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k prune` | 同表先造 ≥64 版本；一次 `maintain()` 后 `len(list_versions()) <= 2`；`open_table(version=<latest-1>)` 抛 `ValueError` 且消息含 `no longer exists`；`snapshot_read()` 行集合与清理前相同；`self._table.version == latest`；`checkout_latest()` 之后 `fragments().version == latest` | ① `cleanup_older_than=timedelta(days=3650)` → 版本仍 ≥64 → RED；② 去掉 `checkout_latest()` → 下一次 `fragments().version` 停在旧值 → RED（**注意**：v2 写的是「`snapshot_read` 撞已删版本」，但在 `checkout_latest` 缺失时 `snapshot_read` 的**重试**会掩盖它，所以这条变异必须断言在句柄版本上，见 B-1b①） | S-syn |
| **B-4** | 列级不丢数据 | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k columns` | 摘要**由 `table.schema.names` 派生**（`assert len(names) == 29`，本日 MEASURED），按 dtype 规范化后逐列哈希；`maintain()` 前后全等 | ① 用「删全表 + `_to_stamp → _to_row` 重插」实现维护 → `hit_count`/`last_hit_at`/`reinforce_count`/`needs_reconcile` 归零（`lancedb_embedded.py:685-688`）→ RED；② 把手列 15 列当摘要、同时在往返里清空 `ingested_at` → 手列版**绿**（洞）、派生版 RED | S-syn |
| **B-5** | 路径拒绝 R1 | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k refuse` | store 开在**进程 home 之外**时 `maintain()` 返回 `refused_path`，且 `Δversion == 0`、`data` 文件数不变；开在 home 之内时正常压 | 删掉 R1 → 外部数据集被压出 2 个新版本 → RED | S-syn（+ 规则 2 的反向：不钉 home 时**必须**是 `refused_path`） |
| **B-5b** | 受保护 home 拒绝 R2（I-6 的新 bar；**拆两半**） | ①`-k protected`（M1，单元半边 `B-5b-i`）；②M6 的端到端半边 `B-5b-ii` | **B-5b-i**：显式 env `{"MNEMOSEED_LOCAL_HOME": H, "MNEMOSEED_LOCAL_PROTECTED_HOMES": H}` 下建 store 并 `enabled=true` ⇒ `maintain()` 返回 `refused_protected_home`、`Δversion == 0`、文件数不变；同一 home **不带**该键时能正常压。**B-5b-ii**（S-home）：用**真实生产者** `daemon_env(work_home)`（`isolation.py:53-56`，它会写该键）起一个 S0 形状的 work home ⇒ 同样拒绝，且断言 env 里确有该键（生产者存在性） | ① 删掉 R2 检查 → 该 home 被压 → RED；② 删掉 `daemon_env` 的那一行 → R2 永远为假 → 同一 bar 变成「正常压」→ RED（**这条变异证明生产者存在**） | S-syn |
| **B-5c** | 租约拒绝（B-3 的新 bar；**拆两半**：`B-5c-i` 进程内 / `B-5c-ii` 跨进程） | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k lease` | ① 同进程：未 `register_lease(home, handle)` ⇒ `maintain()` 返回 `refused_lease`、`Δversion == 0`；登记后正常压。② 跨进程（S-home）：daemon A 在 home 上起、daemon B 在**同一 home** 起 → B 的 `/maintenance/status` 报 `last_result=refused_lease` 且 B 的 `POST /maintenance/compact` 返回 409/refused；A 仍能压实成功。**③（v4，I-7 的 oracle）**：A 正常 `off` 并等到进程消失 ⇒ B 在 **≤ 2 个维护周期**内 `lease_state` 变 `held`，其下一次 `maintain()` 返回 `done` 且 `Δversion == 2` | ① 删掉 `guard_lease()` → B 也能压（版本被 B 推进）→ RED；② **租约只在 lifespan 取一次、不做周期重试** → ③ 里 B 永久 `refused` → RED | S-syn + S-home |
| **B-5d** | 拒绝可见（I-9 的新 bar；`B-5d-i` 进程内，状态面与 `doctor` 的端到端由 M6 覆盖） | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k refused_visible` | `refused_path` 之后：`/maintenance/status` 的 `last_result == "refused_path"`；`doctor` 输出含 `maintenance: refused_path`；boot 期 WARN 恰好**一条**（同因不重复）；`last_cycle_at` 未被更新 | 把 `last_result` 只在 debug 记 → 状态面 `last_result` 为 `None` → RED；把 WARN 改成每 tick 一条 → 计数 > 1 → RED | S-syn + S-app |
| **B-6** | teardown 不吞排水、不超预算、且 G4 被**直接**观测（B-2/I-1 的修法本体） | `uv run pytest -q tests/test_daemon_maintenance.py -k teardown` | **进程内**（S-app：`TestClient(app)` + 真实 store + temp home）。脚本化：压实在飞时 `optimize` sleep 20 s（monkeypatch 驱动类调用点），同时①一个**排队中的强化项**（真跑一次 `/memory/recall`，等它返回后再进入 teardown ⇒ 没有在飞 track future）、②一个**待排水 session**（真发一次 ingest）。teardown 触发后断言：**(a)** 从 `with TestClient(...)` 退出到返回的 **lifespan 墙钟 ≤ 11.0 s**（地板，不是 oracle）；**(b)** `memory_close_deferred == 0` 且 `memory.close` 的 worker 已完成（monkeypatched 包装置 `close_done` 事件）；**(b′)** **G4 的 oracle**：日志里「reinforcement write failed; dropped」的时刻 ≤ `begin_teardown() + TEARDOWN_WRITE_LOCK_TIMEOUT_S + 0.5 s`（强化写**在窗口内立刻放弃**，而不是 20 s 后才放弃）；**(c)** `lane.stop()` 返回 `failed ≥ 1 且 abandoned == 0`；**(d)** `queue.pending()` 非空；**(e)** 维护循环返回 `stopped`；**(f)** 第 6-9 步**确实执行**：`drain lane` 日志行出现、`stores.close()` 的 monkeypatched 计数器为 1、租约已释放 | ① 把置标志放到 `lane.stop()` 之后（v1 顺序）→ `abandoned ≥ 1` → RED；② `maintain()` 用阻塞 `with self._write_lock:` → G2 不生效 → RED；③ 去掉 G3 → 排水被 wedged 成 `abandoned` → RED；④ **去掉 G4** → (b′) 的 WARN 只在 20 s 后（或不来）且 (b) `memory_close_deferred ≥ 1` → RED；⑤ **让第 5 步的 `TimeoutError` 逃出去**（回到 v3 的无 try 形态）→ (f) 失败（`stores` 未关、租约未释放）且 `lane.stop()` 未执行 ⇒ `abandoned ≥ 1` → RED；⑥ `begin_teardown()` 调在包装层而不是 `stores.vector` → 身份断言失败 → RED | S-app |
| **B-6b** | 端到端可观测 + **进程退出墙钟**（I-2 的 oracle） | M6 的端到端（spare port，S-home） | 真 daemon、大表、显式 verb 触发压实：**(a)** 压实期间 `/healthz` 连续 200 次（间隔 100 ms，无 5xx/超时）；**(b)** `off` 的**输出**是「daemon stopped; memory service disabled」（不是「still running」），`off` 的墙钟 ≤ `_OFF_POLL_TIMEOUT_S`（15 s，`cli.py:422,531`），且从 `off` 返回到进程消失 ≤ 2 s；**(c)** 日志里 `abandoned == 0`、lifespan 墙钟 ≤ 11 s | ① 把 `memory.close()` 放回事件循环（v2 形状）→ `/healthz` 出现 > 2 s 空窗 → RED；② **把第 5 步换回 `asyncio.to_thread`** → 进程在 lifespan 返回后仍活 ≈27 s（`Runner.close` join 默认执行器）⇒ `off` 打印「still running」→ (b) RED；③ 让第 5 步的 `TimeoutError` 逃出去 → `off` 报「still running」，且下一次 `on` 的 `lease_state==refused` → RED | S-home |
| **B-7** | 触发矩阵 + 静默窗（含强化引起的增加） | `uv run pytest -q tests/test_daemon_maintenance.py -k trigger` | **进程内**（S-app），`fragments()` 与时钟均脚本化：① `count < min` 不压；② `count == min` 但 `quiet` 未满不压；③ `count == min` 且 quiet 满 ⇒ 压一次；④ `count >= hard` 无视 quiet ⇒ 压一次；⑤ **只发生强化写**：脚本序列里让一次强化把 `count` 由 N 推 N+1（模拟 `report.md:75` 的 +1/100 commits），断言 `last_grow_at` 前进、软触发被推后 `quiet_s`，但**随后 `count >= hard` 仍压一次**（证明「推迟一个 quiet_s」与「硬顶兜底」并存）；⑥ `first_migration="verb"` 时首迁移只 WARN 不压（§7.4） | ① `>=` 改 `>` → `count == min` 那次压了 → RED；② 让**任一写事件**（而非计数增加）刷新 `last_grow_at` → ⑤里静默窗永远不满、硬顶前不触发 → RED（正是 v1 的自激 bug）；③ 把 `first_migration` 默认改 `auto` → ⑥ 首迁移压了 → RED | S-app |
| **B-8** | 判据读的代价（含目录读数） | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k sensor_cost` | 4,000 片合成表上 `fragments()` 20 次 p50 **< 50 ms**，且 `version_files` 的 20 次 p50 **< 30 ms** | 把判据实现成 `snapshot_read` 式全扫（`search().limit(1)`）→ p50 > 50 ms → RED；把 `version_files` 实现成 `list_versions()` 逐 manifest → p50 > 30 ms → RED | S-syn |
| **B-9** | **测量（无判定）**：`timedelta(0)` 单独是否回收 data 文件 | `uv run python .mnemoseeding/works/compact-probes-20261202/p3_cleanup.py --uri %TEMP%\opencode\472-<id>\m1\chunks.lance --cleanup-days 0 --out …\p3_zero_no_unverified.json`（**不带** `--delete-unverified`） | 记录 Δversions / Δdata 文件 / Δbytes，写进报告 | **不适用（测量，无 RED）**——它决定 §6.5 的 B 与 C 谁做默认，以及 B-2(ii) 是否可作断言 | S-syn（4,000 片，同探针 `m1`） |
| **B-10** | 压实 vs 并发 **ingest** | `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k concurrency` | 线程 A 循环写 200 个 chunk，线程 B 跑 `maintain()`：200 个全在、无异常逃逸、`num_fragments` 收敛到 ≤2，并**记录** A 的最大停顿（不设阈，供 §13 回填） | 从 `maintain()` 去掉 `_write_lock` → 行丢失或 `os error 5` 逃逸 → RED | S-syn（4,000 片） |
| **B-11** | commit 后被杀 → **下一次维护真的回收**（I-5 的重写） | `uv run python …/p2_kill.py --uri %TEMP%\opencode\472-<id>\m2\chunks.lance --kill-after 0.5 --out …\kill.json` 后 `uv run pytest -q tests/test_lancedb_embedded_maintenance.py -k crash` | kill 后重开：`count_rows` 与 kill 前相等、`num_fragments == 1`、**`version_files` ≈ 4,003**（陈旧深度在）；随后**一次** `maintain()` **不返回 `already_compact`**，并使得 `version_files <= 3` 且 `history_bytes` 显著下降（Δversions 与 Δbytes 记入报告；data 字节按 B-9 决定是否断言） | 把 `already_compact` 改回 v2 的 `num_fragments <= 1` → `maintain()` 直接返回 → `version_files` 停在 ≈4,003 → RED | S-syn（4,000 片；kill 用子进程） |
| **B-12a** | 真实副本的延迟（真实语料） | `uv run python -m mnemoseed_local.eval.fragment_maintenance --home %TEMP%\…\corpus --work %TEMP%\…\work --out %TEMP%\…\eval --passes fragmented,compacted` | 压实前 route-shaped `search` p50 **≥ 500 ms**（实测 732.5，`…profile.md:18`，n=7 + 2 遍预热 + 20 次收敛）；压实后 **≤ 150 ms**（实测 103.6）；`_profile_chunk_count` ≤ 100 ms（实测 51.1） | before pass 放在压实之后 → before ≈ after → 「≥500 ms」RED | S-copy |
| **B-12b** | **压实中性 vs 一个独立 oracle**（I-1 的修法） | 同上 `--passes ranking` | 在**同一份 compacted 副本**上：①同一 build、两种布局（fragmented vs compacted）的 top-200 `(chunk_id, 1-_distance)` 序列**逐项相等**（这一条只证明「压实中性」，v3 明说它**不**证明「跨 build 的排名保持」）；②`search()` 的 top-200 与**独立穷举 oracle**（从 `get_dense()` 取全部稠密向量 + `list_chunks()` 取全部行，在 eval 进程内自算 `_fused_similarity` 并自行排序）**逐项相等**。oracle 不经过 `search` 的 `candidate_k` 与 `hits.sort`，因此下述变异才能翻红 | ① `candidate_k` 改小（`top_k*4` → `top_k`）→ `search` 取不全 ⇒ 与 oracle 不等 → RED；② **把 `hits.sort` 的 `reverse` 取反**（`lancedb_embedded.py:376`）→ 顺序反转 ⇒ 与 oracle 不等 → RED；③ **cross-build 排名保持**（与批前 build 的 top-200 比）：**NOT-EXECUTED**（需要一份批前的捕获件；那是 A9/S0 的地盘，§11.2），不许用同 build 自比冒充 | S-copy |
| **B-12c** | 碎片-代价曲线（回填 `[未验证]` 常数） | 同上 `--passes curve` | 同 21,894 行的 1/10/32/100/256/1000 片表，各测 `count_rows(filter)`、ids-only KNN、`maintain()` 墙钟、`num_small_fragments`；**并跑 100 次单行 commit 计时**以产出**本机**的碎片增长间隔（`FRAGMENT_INTERVAL_S` 的本机值） | 曲线在 1 片与 1,000 片之间「几乎一样慢」→ 碎片不是主因 ⇒ 停（slices §5），不是本 bar 的 RED | S-copy（+ 合成副本） |
| **B-12d** | 维护排他**与间隔下限**（支撑 §6.4 的数值论证） | `uv run pytest -q tests/test_daemon_maintenance.py -k exclusive` | 进程内：①**并发不重叠**：`maintain()` 与 `POST /maintenance/compact` 同时发起 ⇒ 一个 `done`、另一个是 `busy`（并发在飞时命中排他标记）**或** `too_soon`（第一个已完成、间隔下限生效）——两者都算**正确**，只有出现第二个 `done` 才是 RED；②**间隔下限**：把用户可写的键全部压到最小（`tick_s=0.1`、`quiet_s=0`、`min_fragments=1`、`cooldown_s=0`）并制造持续碎片增长 ⇒ 记录每次 `done` 的**开火时刻**，断言相邻两次的间隔 **≥ `MIN_CYCLE_SPACING_S`**，且窗口内的第二次请求得到 `too_soon`（带 `retry_after_s`）；③用 ② 的序列 + `version_files` 的单调计数反推「没有任何读窗口吃到两次 prune」 | ① 去掉共享排他标记 → 两次 prune 重叠 → RED；② **把间隔下限退回「只看 `cooldown_s`」**（v3 形态）→ ② 的最小配置下两条 prune 相距 < 20 s → 相邻 `done` 间隔断言 RED；③ 让 verb 绕过下限 → verb 的第二次 prune 落在 20 s 内 → RED | S-app |

### 11.1 被实测**已回答**、因此降级为「引用」的 bar

| v1/v2 bar | 现状 | 依据 |
|---|---|---|
| A3「kill 中途 → 撕裂状态」 | 已在 4 次独立 kill 上回答：0 撕裂。降级为引用 + B-11 管「下一次维护真的回收」 | `report.md:134-153` |
| A4 的 **search 半边**（压实期间 recall 的检索不受影响） | 已测：3,863 次 search（3,784 次重叠），0 失败，p50 113 ms。降级为引用 | `report.md:222-242` |
| A4 的 **snapshot 半边** | **v2 误把它当成已答**：探针那 253 次/167 次 snapshot 的前提是「钉的是最新版本，且期间没有把它降格的 commit」（`report.md:249-251`），而本设计的维护恰好制造这两个条件 ⇒ **不再是引用，升级为 B-1b** | `report.md:239,244-254` |
| A7「`list_versions()` 不减、旧版本可 open」 | 已被实测证伪其前提（清理必然减版本）。改写成 B-3 的新契约断言 | `report.md:179-218,244-254` |
| 「一次调用=一次版本」 | 已测 +2。改成 B-2/B-3 里的版本预算断言（`Δversion == 2`，越界 WARN） | `report.md:116-133` |

### 11.2 无法在本批执行的 bar（显式标注，不许声称绿）

| bar | 为什么不能执行 | 本批的替代 | 谁能执行 |
|---|---|---|---|
| **A9**（S0 oracle 重跑，B1/B2/B3 逐项不变） | `GOLDEN_HOME` 尚未创建（470 增补 §7 记「未创建」），S0 harness 需要它；本批无权限、也不该创建它 | `pwsh -File scripts/gate.ps1` 全绿 + `uv run pytest -q tests/contract`；A9 标 **NOT-EXECUTED** | owner 在 golden 落地后跑：`uv run python -m mnemoseed_local.eval.realcorpus_recall run --home <GOLDEN_HOME> --authority golden-baseline --oracle-identity <path> --out <out>` |
| **A3 的 pre-commit 窗口** | 需要 ≥200k 行表才能把写阶段拉过 1 s | B-11 只覆盖 post-commit；该项标 **UNKNOWN** | 一次专门的测量轮（§9.2） |
| **跨 build 的排名保持**（I-1 的诚实半边） | 需要一份**批前 build** 捕获的 top-200/距离；同 build 自比不能证明它 | B-12b 只证明「同一 build 的两种布局等价」+「与独立 oracle 等价」；跨 build 约等标 **NOT-EXECUTED** | owner / A9 的 S0 轮 |
| **10x-100x 首次迁移代价** | 需要更大副本与数十分钟的锁持有 | 只给上界推理，**不给数字** | 独立测量轮 |

### 11.3 变异与 bar 的对应（收口检查表）

| bar | 变异数 | bar | 变异数 |
|---|---|---|---|
| B-1 | 2 | B-6 | **6**（v3 的 4 + ⑤⑥） |
| B-1b | **2**（v3 的 1 + ②） | B-6b | **3**（v3 未计数，见下） |
| B-1c | **2**（新） | B-7 | 3 |
| B-2 | 1 | B-8 | 2 |
| B-3 | 2 | B-10 | 1 |
| B-4 | 2 | B-11 | 1 |
| B-5 | 1 | B-12a | 1 |
| B-5b | 2 | B-12b | 2 |
| B-5c | **2**（v3 的 1 + ②） | B-12d | **3**（v3 的 1 + ②③） |
| B-5d | 2 | | |

**共 41 个（40 个 bar 变异 + 1 个通则变异 M-env），全部要求「变了就红」。** 对账：v3 写「29 + 1 = 30」时**漏数了 B-6b 的那 1 个**（v3 的 §11.3 表里没有 B-6b 行）；v3 的真实基数是 **30 个 bar 变异**。v4 新增 **10 个**：B-1b +1（I-4/handle）、B-1c +2（新 bar）、B-5c +1（I-7 的周期重试）、B-6 +2（⑤ 超时逃逸 / ⑥ 闸门落错实例）、B-6b +2（② `to_thread` / ③ 超时逃逸）、B-12d +2（间隔下限）。30 + 10 = 40，+ M-env = 41。

| 通则变异 | 做法 | 期望 |
|---|---|---|
| **M-env**（§11.0 规则 2） | 从任一 S-syn bar 里删掉 `monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", …)` 与那一行 `assert` | 该 bar 的 `maintain()` 返回 `refused_path` ⇒ RED。**这条变异证明「钉 home」不是仪式，而是 bar 能成立的前提**（I-8） |

v3 的 30 个里：**全部保留**（其中 B-6 的 ③、B-12d 的 ① 语义不变，只把 pass 条件写得更严）；**新增 10 个**（B-1b-k2、B-1c-k1/k2、B-5c-k2、B-6-k5/k6、B-6b-k2/k3、B-12d-k2/k3）。任何一个不变红 ⇒ 该片不许收口，标签必须是 UNKNOWN（§11.4）。**v4 另外收紧了三条「恒真的断言」**：G4 的 `memory.close < 1.5 s`（被 `wait_for` 封顶 ⇒ 换成 (b′) 的时刻 oracle）、B-1b 的「至少一次 `ValueError` 是可能的」（⇒ 确定性强制形状）、`already_compact` 之外的「bar 一定会红」（⇒ 通则 4/5，§11.0）。

### 11.4 诚实条款与收口规则的优先级（NIT-10）

v2 有两句话互相矛盾：B-10 的诚实条款说「若 3 次都不重现，该 bar 降级为『未观测到丢失』并标 UNKNOWN，**不许仍称 RED**」；slices §0-4/§1 说「任何 bar 未跑/跑不出/变异不变红 ⇒ 该片不许收口」。v3 明确：

> **降级改变的是「claim 的标签」，不改变「片是否能收口」。** 一个标了 UNKNOWN 的 bar 意味着该片**仍然开着**（`UNCLOSABLE`），并把「并发写安全 = 未观测到问题」作为 owner 可见的风险呈报。没有任何路径允许「把 bar 标成 UNKNOWN 然后收口」——那正是 fail-closed 要禁止的。同理，B-2(ii) 的「条件于 B-9」不是把断言删掉，而是把「回收 data 字节」这个 claim 从**断言**降为**记录 + 由 `--reclaim` 覆盖**，并在报告里写清降级的理由。

### 11.5 为什么 B-6/B-7 从「真 daemon」搬到「进程内 TestClient」（I-2）

v2 把 B-6、B-7 放在 `S-home`（spawn 出来的真 daemon），而它们的 pass 条件都要求 monkeypatch（让 `optimize` sleep 20 s；脚本化 `fragments()` 与时钟）。**spawn 出来的进程里没有 pytest，monkeypatch 无从下手** ⇒ 那两条 bar 在 v2 里是不可执行的（这正是「不可执行 bar」的旧病复发）。

v3 的分配：

| 需要什么 | 用哪个 substrate |
|---|---|
| 改引擎行为（sleep / 抛异常）、脚本化时钟与计数、注入租约 | **S-app**：`fastapi.testclient.TestClient(app)` + 真实 store + temp home。仓库已有先例：`tests/test_daemon.py:41-57` 用一个 `tmp_path` 的 `config.toml` + `monkeypatch.setattr(_config, "CONFIG_DIR", tmp_path)` 起完整的 lifespan，`:2056` 用 `monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", …)` | 
| 「整段 teardown 墙钟」「`/healthz` 在压实期间是否应答」「两个真进程抢租约」 | **S-home**：真 daemon（spare port）。只保留 **B-6b**、**B-5c②** 与 M6 的观测 bar，其余全部进程内 |

这样既保住了「可 monkeypatch」，也保住了「端到端只有一个可观测 bar」——而不是让两条核心 bar 悬在不可执行状态。

## 12. 常量：每个都要派生或标 `[未验证]`

| 常量 | 值（暂定） | 状态 | 派生 / 修复它的测量 |
|---|---|---|---|
| `maintenance.enabled` | `false` | 裁决（§10.1） | — |
| `maintenance.first_migration` | `"verb"` | 裁决（§7.4，OD-3 未定前 fail-closed） | — |
| `maintenance.first_migration_fragments` | = `hard_fragments`（256） | `[未验证]` | 首次迁移的触发点；由 M5 曲线 + OD-3 决定 |
| `maintenance.tick_s` | `5.0` | **范围校验**（`0 < tick_s <= 60`）；与 `0.074` 的关系只**记录**，不校验（§7.6） | boot 期日志 `per_tick_growth_bound = tick_s / FRAGMENT_INTERVAL_S` |
| `FRAGMENT_INTERVAL_S` | `0.074`（探针机器） | **MEASURED（仅该机器）** / 目标机器 `[未验证]` | `report.md:76`；本机值由 B-12c 的 100-drain 计时产出，写进部署说明 |
| `maintenance.min_fragments` | `32` | `[未验证]` | 决策规则：在 M5 的碎片-延迟曲线上取「p50 仍 ≤ 1.2 × p50(1 片)」的最大片数；曲线未跑前 32 只是占位 |
| `maintenance.hard_fragments` | `256` | `[未验证]` | 决策规则：该片数下实测 `optimize()` 墙钟 ≤ 5 s（即锁持有不超过排水预算的量级）；由 M5 曲线回填 |
| `maintenance.quiet_s` | `15.0` | `[未验证]` | 修复：S-home 上测「一次对话内相邻 drain 的最大间隔」；quiet_s 取其次高百分位。分辨率 = `tick_s` |
| `cleanup_older_than` | `timedelta(0)` | **MEASURED**（唯一被证明会回收的配置，`report.md:192`）+ docstring 语义（`table.py:1787-1789`） | 年龄轴 `[未验证]`（§6.2/OD-4） |
| `reclaim_data`（`delete_unverified`） | `false` | 裁决（§6.5）：安全侧默认 | docstring 语义已知（`table.py:1790-1800`）；**幅度**由 B-9 定 |
| `already_compact` 的 `version_files` 阈值 | `3` | `[未验证]` | 干净表上的实测值（B-11 顺带产出）；超 3 即视为「还有版本可删」 |
| `TEARDOWN_WRITE_LOCK_TIMEOUT_S` | `0.5` | **派生（v4 取代 v3 的 `DRAIN_TEARDOWN_LOCK_TIMEOUT_S = 1.5`）** | 两个独立约束取小：①`≤ MEMORY_CLOSE_TIMEOUT_S / 2`（= 0.5），把余下的 ≥ 0.5 s 留给 flush/join/retriever 尾部 ⇒ 第 5 步不因闸门等待而常态超时；②`< DRAIN_STOP_TIMEOUT_S`（2.0）并给车道留出记 `failed` 的余量。**v3 的 1.5 配 1.0 的 deadline 会让第 5 步必然超时**（§8.3） |
| `MIN_CYCLE_SPACING_S` | `20.0` | **派生（v4 新增；代码常量，不是配置键）** | `2 × READ_WINDOW_MAX_S + 2.02 = 2 × 8.99 + 2.02`（§6.4 的算术）。`effective_spacing = max(cooldown_s, MIN_CYCLE_SPACING_S)`；配置只能抬高、不能压低 |
| `READ_WINDOW_MAX_S` | `8.99` | **MEASURED（单次采样）** / 目标机器 `[未验证]` | `report.md:239`（p50 447 ms、max 8,990 ms；`:241` 自认 cause UNKNOWN）。修复它的测量 = B-12c 的 curve pass 在目标机器上采样 `snapshot_read` 的 max；`> 10 s` ⇒ 必须抬高 `MIN_CYCLE_SPACING_S` |
| `MAINT_LOCK_ACQUIRE_TIMEOUT_S` | `1.0` | **派生** | 排队中的压实必须在下一个 tick 前放弃，而不是在 teardown 里等 |
| `MEMORY_CLOSE_TIMEOUT_S` | `1.0` | **派生（v4 重算）** | §8.3 预算表：lifespan 11.0 s 里留给 `memory.close()` 的整段上限（5 dream + 2 decay + 1 memclose + 2 drain + 1 stores）。**超时不是失败**：记账后继续第 6-9 步（§8.3） |
| `cooldown_s` | `300` | `[未验证]` | 修复：B-12 连跑 5 cycle 后，用「每 cycle 实际耗时 × 安全系数」回填。**v4：它不只是防自激**——`effective_spacing = max(cooldown_s, MIN_CYCLE_SPACING_S)` 就是 §6.4 的数值前提；自洽判据 `hard_fragments ≥ effective_spacing / FRAGMENT_INTERVAL_S`（探针机器上 ≥ 270），回填后不满足就必须重裁（slices §5 STOP） |
| 每次 `maintain()` 的版本成本 | `+2` | **MEASURED** | `report.md:116-133`；B-2/B-3 断言 |
| 稳态 `maintain()` 墙钟 | `≤ 0.61 s`（上界） | **INFERRED** | 实测 202 版本/200 片 = 0.61 s（`report.md:268`）是「深度 2、片数 ≤256」的上界；由 M5 曲线确认 |
| 首次迁移 `maintain()` 墙钟 | 单次 30.20 s（4,000 片合成表）；单次 61.9 s（真实语料） | **MEASURED（各一次）** | `report.md:127`、`…profile.md:73`；两个数**不可互换**（不同表、不同机器状态），§15-OD-3 并列 |

## 13. 失败模式与规模（10x / 100x / 1000x）

规模基准：21,894 chunks / 5.02 GB 目录 / 1,661 片；**一次性**压实 61.9 s（单次实测，`…profile.md:73`）。**新成本律**：维护代价随**版本深度**增长（0.01 / 0.61 / 22.27 s，MEASURED），不随活数据线性增长。

| 规模 | 碎片（不维护） | 一次 cycle 的墙钟 | 锁持有 | 主要失败模式 | 本设计的回答 |
|---|---|---|---|---|---|
| 1x（现状） | 1,661 | 首次 61.9 s（单次实测）；稳态 `≤ 0.61 s`（INFERRED 上界） | 同左 | 用户在 recall 中等首次迁移 | **首次迁移按 OD-3**：默认 `first_migration="verb"`（后台只 WARN，不压）；之后每 cycle 深度 2 ⇒ 秒级 |
| 3x（~65k chunks） | ~5,000 | `[未验证]` | 数十秒（首次） | drain 车道积压 | 一次性迁移 → 稳态；B-10 记录最大停顿 |
| 10x（~220k chunks） | ~16,000 | `[未验证]` | 分钟级（首次） | teardown 撞在飞压实（B-2/B-3） | G1-G4 把「撞上」变成「放弃 + 重放」；租约把「两个进程同删」变成「一个都不能删」；稳态 ≤ 秒级（INFERRED） |
| 100x | — | 稳态仍 ≤ 秒级（因为深度不累积） | 同上 | 首次迁移的**磁盘峰值 ×2** 到数百 GB | preflight 门槛 + 显式 verb（不自动跑）；B-9/§9.4 回填真实倍数 |
| 1000x | — | `[未验证]` | — | 单次首次迁移不可接受的停机 | 本批**不承诺** 1000x；届时的杠杆是增量压实 + ANN 索引（召回质量变更，需自己的闸） |

**其余失败模式（逐条语义，无 undefined behaviour）**：

| 失败 | 语义 | 落点 |
|---|---|---|
| `stats()` 抛错 / 返回形态不对 | 本轮放弃 + WARN + 计数；recall/ingest 不受影响 | 维护循环的 `except`（形如 `app.py:146-148`） |
| `optimize()` 抛未知异常 | 同上（fail-open） | 同上 |
| `busy`（EACCES/EPERM/EBUSY） | 有界退避 3 次，仍失败 ⇒ 本次放弃，下一个 cooldown | `maintain()` 的失败分类 |
| `no_space`（ENOSPC） | 同上 + 状态面 `last_error=no_space` | 同上 |
| `refused_path` | 不取锁、不写、不记 cooldown；**boot 一条 WARN + 状态面可见** | §10.3、§10.6 |
| `refused_protected_home` | 同上（R2） | §10.3 |
| `refused_lease` | 同上（§10.5）；第二个守护进程的常态 | §10.5 |
| `already_compact` | 不调用引擎（压无可压且删无可删）；**不是**「压过了」 | §9.3 |
| `stopped`（teardown） | 不开新 cycle，不更新 `last_cycle_at` | §8.2-G1 |
| `pruned_pin`（重试一次后成功） | 不失败；`pruned_pin_retries += 1` + 一条 WARN | §6.4 |
| `pruned_pin` 第二次仍失败 | **`SnapshotPinLost`**（typed）⇒ 端点 `503 recall_snapshot_unavailable`（**不返回空集**，也不是 500 通用体）；`snapshot_pin_lost += 1` | §6.4、§11 B-1c |
| `too_soon`（距上次 prune < `effective_spacing`） | 本轮不压、不更新 `last_cycle_at`；verb 返回 `429`/`409` + `retry_after_s` | §6.4、§7.5 |
| teardown 第 5 步超时 | `memory_close_deferred += 1` + WARN，**继续**第 6-9 步；被放弃的 worker 是 daemon 线程、其后续写被 G4 拒绝、随进程消亡 | §8.3 |
| 压实期间 daemon 收到 shutdown | 有界 teardown（lifespan ≤ 11 s，进程退出 ≈ +0 s，§8.3 两张表），不等待维护线程；在飞压实幂等 | §8.3 |
| 两次 cycle 都压不回 ≤1 片 | 停止自动触发 + 一次 WARN + 降级为只等 verb | 维护循环状态机 |
| verb 在维护进行中被调用 | `409 already_running` | 端点 |
| store 不支持维护（无 `maintain` 属性） | `501 not_supported`（鸭子探测，不加 Capability） | §10.6 |
| 阈值/硬顶/tick 非法 | boot 期 `ConfigError`（`tick_s` 只查范围，§7.6） | `config.py` 校验口径（`:822-828`） |

## 14. 本设计**未授权**的东西（红线）

1. 不改 ranking / recall 语义：不动 `candidate_k`（`lancedb_embedded.py:362`）、`_fused_similarity`（`:71-84`）、`hits.sort`（`:376`）、assembler 任何档位。B-12b 的 oracle 是机器证据。
2. 不改 retention / decay 语义：`Reinforcer` 的回弹数学、`DecaySweeper` 的 λ 与 `min_apply_delta`、`pin` 判定一律不动——本批**连强化写的提交时机都不动**。
3. 不改 schema：不加列、不加迁移版本、不改 `_schema()`（`:498-581`）。因此**不允许**用「加一个 `_compacted_at` 列」记账；维护状态一律内存态（重启丢 = 最多多压一次）。
4. 不新增依赖：不引入 pylance、不引入 ANN 索引库、不改 `lancedb` 版本（`pyproject.toml:18` 钉 0.36.0）。
5. **不改 `VectorStore` 端口，也不新增 `Capability` 成员**：`tests/contract/method_mapping.py:1-7` 的覆盖检查会在「端口方法没有契约测试」时硬失败，而 `tests/contract/*` 是 denylist；`Capability` 是「frozen exact list」（`ports.py:789-806`）。维护面是驱动能力，靠鸭子探测（§10.6）。
6. **不动 `daemon/memory.py`**：B-2/B-1 的修法全部落在 `app.py`（teardown 顺序 + 第 5 步的 `DaemonExecutor` + `wait_for` + 吞超时继续）与驱动（`_write_guard()`）里。`_flush_reinforcement` 的 15 s、`join` 的 10 s 与 `retriever.close()` 的 2 s 保持原样——它们变成**跨线程的内部有界等待**，而不再是**事件循环上的阻塞**，也不再是**进程退出的阻塞**。
7. 不默认清理的例外：清理只在维护方法内、按 §6.2 参数执行；**不**做任何独立的、绕过维护面的删除。
8. 不动冻结面：`GOLDEN_HOME`、`450/451/452/460`、470 增补、`docs/zh/eval/realcorpus-recall/*` 的字节一律不动；不压 eval home（§10.3-R2 兜底）。
9. 不做二阶选项：ANN 索引（`…profile.md:79-80`：11.0 ms 但只召回 34/80）是召回质量变更，需要现有质量闸，不属本批。
10. 不改 `_profile_chunk_count`（TTL 缓存会让 coverage 报一个陈旧总数）。
11. **不做跨进程压实，也不在本批修「两个守护进程同时写」**：CLI 只做端点客户端；本批只保证「不持有租约的进程不删任何版本或文件」（§10.5）。
12. **不为了「让 bar 变绿」而改 bar 的 pass 条件**：§11.4 的降级只改 claim 的标签，不改片的收口状态。

## 15. Owner 决策点（v3 收敛为 8 个：OD-1..OD-8）

> 未裁决项按「不启用」处理（fail-closed）。本席意见单列，不构成默认。

- **OD-1（工程 start）**：设计 QA CLOSABLE + 冻结后，是否授权本批 engineering start？**本文件不授权。**
- **OD-2（出厂默认开还是关）**：v3 已按 fail-closed 取 `enabled=false`（§10.1）。owner 若要改默认开，必须同时接受「daemon 会在用户不知情时做秒级（稳态）/数十秒（首次）的磁盘写」与「清理会让旧版本号失效（读路径多一次重试）」。**改默认是一个 owner 决定，不是一个实现细节。**
  - A：默认关（现取）；B：默认开（稳态）+ 首次迁移仍需 verb。
- **OD-3（首次迁移策略——I-7 要的那个显式决定）**：三次实测的锁持有成本是 **30.20 s（4,000 片合成表，单次）** 与 **61.9 s（真实语料，单次）**（`report.md:127`、`…profile.md:73`）；两者不可互换。
  - **A `auto`（v2 的实际行为）**：硬顶自动压。代价：用户在**不知情**的情况下等 20-62 s（锁持有），且期间写路径排队（G1-G4 只保护 teardown，不保护日常 ingest 延迟）。收益：零操作。
  - **B `verb`（v3 默认）**：首迁移只 WARN + 状态可见，等 `maintain --compact`。代价：存量胖表在被调用之前一直是 732 ms 的读延迟（实测，`…profile.md:18`）。收益：数十秒的停机由人选择时机。
  - **C `idle-gated auto`**：只有在 `quiet_s` 内既无 drain 也无 recall 时自动压。代价：**「闲置」判据本身未验证**（需要一个真的闲置窗口才能测），且可能在一个短暂停顿里被误触发 ⇒ 与 A 同样的停顿风险，只是概率低。
  - 本席偏好：**B**。理由：本批的唯一硬指标是「不要在生产里制造不可预期的数十秒停顿」；B 是唯一把停顿交到人手里的选项，而它的代价（首次迁移前仍慢）是**现状**，不是回归。
- **OD-4（保留策略：只留最新 vs 保留 K 天）**：默认 B（`timedelta(0)`，实测会回收）vs 选项 D（`timedelta(days=K)`，本机不可验证）。本席偏好 B。
- **OD-5（第二个守护进程：容忍还是拒绝）**：v3 取「容忍 + 无维护权」（§10.5-3，零产品行为变更）；v4 把它精确成「**只要 A 持着租约**就没有维护权，A 退出后一个 tick 内自动接管」（I-7）。更强的一侧是「`up` 在租约被占时报错退出」——那是 `up` 语义变更，需要 owner 明确点头。
- **OD-6（跨 session 合批是否另立设计）**：§5.2 的唯一写侧杠杆。本批不做；是否另开一轮设计由 owner 决定。
- **OD-7（teardown 预算余量）**：v3 的预算表是 **11.0 s**，与 watchdog 击杀线重合（§8.3）。要把余量拿回来，只能压缩既有档（例如 `DREAM_STOP_TIMEOUT_S` 5 → 3）。**本批不擅改冻结常量**；若 B-6 的墙钟逼近 11 s，这就是必须裁的一项。
- **OD-8（是否提供 `--reclaim` 这个破坏性 verb）**：`delete_unverified=True` 带引擎级「可能损坏 dataset」警告。A：提供（显式、持租约、状态可见）；B：不提供（未验证残留永久占盘，§9.3）。本席偏好 A。

## 16. v2 判词的逐条闭合（22 条，可对账）

> **读法（v4）**：§16.1-16.3 是 **v3 对 v2 判词的裁决记录**，其中三处已被 v4 取代——第 5 步的 `to_thread`（→ §8.3 的 `DaemonExecutor` + 吞超时）、`snapshot_read` 重试里的 `checkout_latest()`（→ §6.4 的 `_latest_version_fresh`）、租约的「永久无维护权」（→ §10.5 的按周期重试）。实现以正文（§6-§12）为准，**不以 §16 的 v3 记录为准**；v4 的 15 条见 §16.4。
### 16.1 BLOCKER（3）

| 判词 | claim（照 v2 直写会得到什么） | 证据（file:line / 探针行） | v3 的最小调整（落点） |
|---|---|---|---|
| **B-1** | 「`snapshot_read` 不受清理影响」⇒ 实现出一个**没有重试**的两步 pin，而 `maintain()` 的 commit + prune 恰好删掉被 pin 的版本 ⇒ recall 线拿到 `ValueError`，paged 读（p50 447 ms、max 8,990 ms）还可能中途丢数据文件；recall 路径无 handler | `lancedb_embedded.py:433-435`（两步无锁）；`retrieve/readview.py:130-131`（纯 passthrough）；`retrieve/assemble.py:485-492`（无 try/except）；`report.md:239`（p50/max）、`:249-251`（竞态前提）、`:252-254`（`ValueError` 实测） | §6.4 重写契约（「一次读可能跨一个维护周期」）+ W2.8 重试一次（`checkout_latest()` 后才重试，第二次失败**抛出**）+ **B-1b**（确定性形状 + 真实并发形状，含「并发 commit + prune」）+ 变异「去掉重试」。**不再引用 `report.md:244-254` 当作「已测安全」**，只引它的机制与前提 |
| **B-2** | teardown 在 `memory.close()` 就超预算：同步调用阻塞事件循环，`_flush_reinforcement(15)` + `join(10)` 烧 25 s，而强化线程正在无超时取写锁；在飞 `optimize()`（20-62 s）让 `/healthz` 停摆并被 watchdog 击杀 | `app.py:1264`（循环上调用）、`:141-152`（10 s 预算）、`:1249-1299`（顺序）；`memory.py:802-810`、`:1005-1015`、`:990-997`；`lancedb_embedded.py:317-318,345-346`（两处无超时取锁）；`report.md:127`（30.20 s） | §8.2 新增 **G4**（`_write_guard()` 覆盖 `upsert_chunk(s)`/`update_weights`/`update_chunk_state`/`delete`/`purge`/`mark`，窗口外逐字不变）+ §8.3 第 5 步 `to_thread` + `wait_for(MEMORY_CLOSE_TIMEOUT_S=1.0)` + 预算表重算到 11 s（并存 OD-7）+ **B-6** 增加④变异「从 `update_weights` 去掉闸门」、(a) 整段墙钟 ≤ 11 s、(b) memory close < 1.5 s、①排队中的强化项 |
| **B-3** | 「守护进程是唯一写者」⇒ 实现出「无租约的 `maintain()`」，而同一 home 上可以有第二个守护进程、`doctor` 与 `up` 的预构建也建 store ⇒ 回收权落在不受控的进程手里 | `daemon_state.py:41-48`（ready 后释放）；`cli.py:404,415`（acquire → ready 时 release）、`:355`（`up` 预构建）、`:717`（`doctor` 构建）；`lancedb_embedded.py:134-139`（**进程内**单锁）；v2 §6.3(b) 表格自身列了跨进程读者 | §10.5 新增**守护进程租约**（`CONFIG_DIR/daemon.lease`，OS 排他锁，持有整个生命周期，teardown 第 9 步释放；`maintain()` 不持即 `refused_lease`；第二个守护进程照常服务但永久无维护权）+ 兜底（做不出租约就把 retention 降到不能删版本文件，即退回选项 A）+ **B-5c** + 变异「删 `guard_lease()`」 |

### 16.2 IMPORTANT（9）

| 判词 | claim | 证据 | v3 的最小调整（落点） |
|---|---|---|---|
| **I-1** | B-12「top-200 逐项相等」把**同一 build 自己跟自己比** ⇒ 排名类变异（`candidate_k` 改小、`sort` 取反）会同时改两边，永远不翻红；且「压实中性」被当成「排名保持」 | `…profile.md:62,68`；v2 B-12 的 pass 条件 | 拆成 **B-12a**（延迟）/ **B-12b**（两种布局等价 **且** 与**独立穷举 oracle** 等价——oracle 自算 `_fused_similarity` 与排序，不经过 `search`）/ **§11.2**（跨 build 排名保持 = NOT-EXECUTED，需要批前捕获件）。明写「compaction neutrality ≠ ranking preservation」 |
| **I-2** | B-6/B-7 要求 monkeypatch，却把 substrate 定成 spawn 出来的真 daemon ⇒ 两条核心 bar 不可执行 | v2 §11 的 substrate 列；仓库既有的进程内先例 `tests/test_daemon.py:41-57,2056` | §11.5：B-6/B-7 移到 **S-app**（`TestClient` + 真实 store + temp home）；端到端只保留 **B-6b**（`/healthz` 在压实期间应答）与 **B-5c②**（两个真进程抢租约） |
| **I-3** | 「强化写永远无法推迟压实」与自身实测的 0.01 片/commit 矛盾 | `report.md:75`（压缩后 +1/100）、`:279-281` | §7.3 改写：非零贡献 + 最多推迟一个 `quiet_s` + 硬顶兜底的必要性；**B-7 增加第⑤步：一次强化引起的 +1 会推后 `last_grow_at` 但硬顶仍触发**；对应变异「任一写事件刷新 `last_grow_at`」 |
| **I-4** | `tick_s ≤ hard × 0.074` 否掉自己的验收场景（阈值 8 要求 tick ≤ 0.59 s，默认 5.0），且「方向保守」说反 | `report.md:76`；v2 §7.6、slices §5/§7 | §7.6：`load_config` 只查**范围**（0 < tick ≤ 60）；boot 期**计算并记录** `per_tick_growth_bound`、超硬顶时 WARN；`0.074` 标「探针机器」并在目标机器上重测（B-12c）。slices 的阈值 8 场景改为脚本化参数（min=8 / quiet=0.2 / tick=0.1，overshoot ≈ 1.4 片） |
| **I-5** | B-11 空转（post-commit kill 后 `num_fragments == 1`、行数不变都是**已测**事实，与本设计代码无关）、它的变异翻不红、`already_compact` 又恰好挡住它要求的那次 `maintain()`；残留文件被误分类成孤儿，`orphan_bytes` 公式把版本文件也算进去 | `report.md:134-153`、`:145`（每版可开）；v2 W2.3（`num_fragments <= 1` ⇒ 返回）；v2 §9.3 公式 | §9.3：分类改为**版本拥有的陈旧文件 vs 未验证残留**；`orphan_bytes` → `retained/live/history_bytes`（不报孤儿数）；`already_compact` 改为「压无可压 **且** `version_files <= 3`」；**B-11 重写**（断言 `version_files ≈ 4,003` → 一次 `maintain()` 不返回 `already_compact` → `version_files <= 3`）+ 变异「改回 v2 守卫」 |
| **I-6** | R2（`MNEMOSEED_LOCAL_PROTECTED_HOMES`）**没有生产者**（全仓无读无写），且 allowlist 里没有文件能写它 ⇒ 死信 | 全仓 grep：只有 v2 两处文档提及 | §10.2 注入点 #8 + §10.3：生产者 = `isolation.daemon_env`（`isolation.py:53-56`，**+1 行**，进 allowlist）；消费者 = `guard_path()`；**B-5b** 用真实生产者 boot S0 work copy（`enabled=true`）并断言 `refused_protected_home` + 变异「删掉 R2」/「删掉生产者那一行」 |
| **I-7** | 首次迁移政策三处互相矛盾（§13「显式 verb 或硬顶」、§7.4「硬顶是唯一自动路径」、§10.1「默认全关」），并静默替 owner 做了决定 | v2 §7.4/§10.1/§13；`report.md:127`、`…profile.md:73` | §7.4 新增键 `maintenance.first_migration = "verb"|"auto"`（默认 `verb`，fail-closed）；§15-**OD-3** 给出三个选项与**实测的锁持有成本**（30.20 s / 61.9 s）；**B-7⑥** 断言「`verb` 下首迁移只 WARN 不压」+ 变异「默认改 auto」 |
| **I-8** | R1 默认拒掉每一个合成 bar（`tmp_path` 不在进程 home 下），而 v2 的 bar 全用 `tmp_path` 建表 | `tests/test_lancedb_embedded.py:43-44`（无 home 钉扎）；`conftest.py:41-44`（只 patch `CONFIG_DIR`）；`tests/test_daemon.py:56-57,2056`（既有钉法） | §11.0 规则 2：每个合成 bar **既设置** `MNEMOSEED_LOCAL_HOME=<tmp>` **又断言**它生效；W2.5 要求 `guard_path()` **调用时**解析 home（env → 模块属性 `config.CONFIG_DIR`）；**通则变异 M-env** 证明这条规则是承重的 |
| **I-9** | 永久 `refused_path` 是静默跑步机（只记 debug、状态面看不出） | `report.md` 无；v2 §10.3「只记一条 debug」 | §10.6：boot 一条 WARN（同因不刷）+ `/maintenance/status.last_result` + `doctor` 一行 + `pruned_pin_retries` 计数；**B-5d** + 两个变异（只记 debug / 每 tick 刷） |

### 16.3 NIT（10）

| # | 判词 | v3 落点 |
|---|---|---|
| **NIT-1** | 六处引用「§5.4」，而主设计没有这一节 | **新增 §5.4**（删除/延后的写侧项总表）；§0.1/§0.2/§11.2/§16 的引用全部指向真实存在的节号 |
| **NIT-2** | 「清理 / 删除的作用域划分」被标成 UNVERIFIED，其实安装版 docstring 已经写死 | §6.1 第 6/7 行（`table.py:1786-1800` 原文 + 「默认 7 天」）；§6.2 只把**幅度**留作 B-9 |
| **NIT-3** | 「超过 2 s 后车道把排水记成 abandoned」把 `failed` 与 `abandoned` 说糊了，而 B-6 正是靠这个区别判闸门是否生效 | §8.3 末段：`stop()` 是**整队** deadline，到点仍 pending 的才是 `abandoned`（`app.py:706-718`），deadline 内抛异常的记 `failed`（`:731-735`） |
| **NIT-4** | 「强化重写的旧文件被清理回收」与「只有孤儿才被 `delete_unverified` 回收」两句打架 | §4.3 最后一条 + §9.3 分类：被重写替换的旧 data 文件是**版本拥有的**，随版本回收；`delete_unverified` 只管不属于任何版本的残留 |
| **NIT-5** | 版本增量集合 `{2,3}` 与写死的 `== 2` 并存，给越界留了免罚窗口 | §6.2：断言 `Δ == 2`，其它值 WARN + 状态行（不失败）；`Δ == 3` 的来源标 `[未验证]` |
| **NIT-6** | W6.4 的「`GOLDEN_HOME` 未出现任何写（若存在，只做存在性检查）」是空话（它不存在） | slices W6.4 重写：把断言拆成「①`GOLDEN_HOME` 常量在本机的解析结果记入报告（存在/不存在都要记录）；②本批**没有任何代码路径**会写它：R1/R2 的静态单测 + `daemon_env` 标记 + 默认关；③`~/.mnemoseed-local` 的 mtime 前后比对」。不许把「不存在所以没写」当证据 |
| **NIT-7** | 证据表三处单位滑点 | §2.1：ingest 字节/commit（13 KB → 26.4 KB）、强化字节单位（per commit vs per recall）、teardown 预算（引用的 9 s vs 代码的 10 s）；另修正 `…profile.md:122` 的「40 次」误引（在 `:104,132`） |
| **NIT-8** | `acquire(timeout=)` 形式的取锁没有 `try/finally`，异常即泄漏锁 | §6.2 伪代码里的 `try/finally` + slices W2.3/W2.9 写死；B-10 的变异（去掉锁）之外再要求「`optimize` 抛异常后 `self._write_lock.locked() == False`」的断言（并入 B-3 的 `prune` 测试） |
| **NIT-9** | 「store 不支持维护 → 501」但没定义能力探测，且加 `Capability` 成员会撞冻结列表 | §10.6：鸭子探测 `callable(getattr(vector, "maintain", None))`；**不加** `Capability` 成员（`ports.py:789-806`） |
| **NIT-10** | B-10 的诚实降级条款与 slices 的「bar 不红不许收口」直接冲突 | §11.4：降级只改 **claim 标签**，不改片的收口状态（UNKNOWN ⇒ 片仍 `UNCLOSABLE` 并呈报 owner）；slices §0-5 同步 |


### 16.4 v3 → v4 的 15 条（delta 复审的逐条闭合）

| 判词 | claim（照 v3 直写会得到什么） | 证据（file:line / 探针行） | v4 的最小调整（落点） |
|---|---|---|---|
| **B-1** | `await asyncio.wait_for(asyncio.to_thread(memory.close), 1.0)` 无 try，并以「线程是 daemon 线程」为由宣称「超时 ≠ 失败」 | `asyncio/runners.py::Runner.close` → `loop.shutdown_default_executor(THREAD_JOIN_TIMEOUT=300)`（本机 3.14.7）；`uvicorn 0.52.3 Server.run → asyncio.run`；`asyncio.to_thread` = 默认执行器；`memory.py:802-821,1005-1015`（内部上界 ≈27 s） | §8.3：换 `DaemonExecutor`（`util/daemon_executor.py`）+ `try/except` **吞掉并继续**（与 `app.py:1257-1262` 的 `decay.close` 同构）+ `MEMORY_CLOSE_TIMEOUT_S=1.0` 与 `TEARDOWN_WRITE_LOCK_TIMEOUT_S=0.5` 的派生关系；B-6 加变异「让 `TimeoutError` 逃出去 → (f) 失败」 |
| **B-2** | 「排他标记 + 租约 ⇒ 一个读窗口内至多一次 prune ⇒ 重试必然成功」；第二次失败的召回面结局未声明 | `report.md:239`（p50 447 ms / max 8,990 ms）、`:241`；slices W3.3（硬顶不过 cooldown）、W1.3（`quiet_s`/`cooldown_s`/`hard_fragments` 可写）；`lancedb_embedded.py:433-435`；`readview.py:130-131`（passthrough）；`assemble.py:485-492`（无 handler）；`memory.py:3196-3208`（端点无 handler） | §6.4：数值界 `MIN_CYCLE_SPACING_S = 20.0 = 2 × 8.99 + 2.02`（§12）+ 新鲜的 latest 读（`_latest_version_fresh`）+ 第二次失败 → `SnapshotPinLost` → **503** + `snapshot_pin_lost`；§7.5 把「不重叠」与「相距够远」拆成两条不变式；B-1c 新 bar + B-12d 的间隔下限断言 |
| **I-1** | G4 的 oracle 是「`memory.close` 段 < 1.5 s」，而该段被 `wait_for(1.0)` 封顶 ⇒ 恒真，`B-6-k4` 翻不红 | v3 §11 B-6(b)、§12 | §11.0 通则 4；B-6 的 (b′) = 「reinforcement write failed; dropped」这条 WARN 的**时刻** ≤ `begin_teardown + 0.5 + 0.5 s`；`memory_close_deferred == 0` 作副证 |
| **I-2** | 「整段预算 11 s」把进程退出藏起来：默认执行器 join 可达 ≈27 s，且 `off` 在 15 s 就超时 | `asyncio/runners.py`；`cli.py:422,531`（`_OFF_POLL_TIMEOUT_S=15.0`） | §8.3 预算表新增「进程退出 +0 s」行 + 诚实段；B-6b 用 `off` 的**输出与墙钟**当 oracle（`to_thread` 变异 ⇒ RED） |
| **I-3** | `except ValueError:` 会把任何 `ValueError` 当「版本已删」；分页中途丢文件未必是 `ValueError` | `lancedb_embedded.py:435-442`；`table.py:1787-1789` | §6.4：窄化为消息含 `no longer exists`；分页保护写成四段论证（同一句柄/引擎按版本保留/间隔下限/异常不吞）+ STOP 条件（B-1b② 观测到非 `ValueError` 形态 ⇒ 回设计） |
| **I-4** | 重试里 `self._table.checkout_latest()` 在无锁的读者线程上改共享句柄 | `lancedb_embedded.py:433-443`；写锁由 commit 持有（`:139,222`） | §6.4 W2.8：改用 `_latest_version_fresh()`（一次只读 `open_table`），读者线程永不改 `self._table`；B-1b② 断言句柄版本不变 |
| **I-5** | `mark_consolidated` 进了闸门清单，但 safe-clear 接缝未分析 | `dream/snapshot.py:327-341,363-379`；`dream/trigger.py:355-359`；`app.py:857` | §8.2 末段：给出完整后果链（WARN 吞掉 → `MERGE_DONE` 已先写 ⇒ 不重试 → 行留在 `consolidated=false` → 下一轮重算，有界），结论是**保留在闸门里** |
| **I-6** | M5 的 `maintain()` 恒返回 `refused_lease`（没有合法的租约注入路径）⇒ 测量测到的是「什么都没做」 | `daemon_state.py:41-48`（现状无租约）；v3 slices W5 无租约步骤 | slices W5.1/W5.8：M5 自钉 `MNEMOSEED_LOCAL_HOME=<work root>`（并断言），显式 `acquire_daemon_lease(home=work_root)` + 登记 + 释放；任一次 `last_result` 是 `refused_*` ⇒ 中止该次测量（不许把拒绝当测量结果） |
| **I-7** | 租约只在 lifespan 启动时取一次 ⇒ 瞬时竞争（旧进程还在退出）变成整段 boot 都没有维护权 | `daemon_state.py:72-95`（OS 锁随进程释放）；§10.5-3 v3 原文「永久」 | §10.5：`lease_state` + 每个维护周期**非阻塞重试** + `lease_refusals` 计数；纪律 3 的「永久」改为「只要另一个进程持着」；兜底表把「设计期兜底」与「运行期拒绝」拆成两行 |
| **N-10** | `_write_guard()` 只写 `acquire(timeout=…)`，没写检查返回值 | `threading.Lock.acquire` 返回 bool | §8.2 实现形态：`if not acquired: raise StoreBusyDuringTeardown`；`__exit__` 只在成功时 `release()` |
| **N-11** | B-1b② 写「先测得至少一次 `ValueError` 是可能的」= 允许发生 | v3 §11 B-1b | §11 B-1b 拆成①强制形状（确定性、`pruned_pin_retries ≥ 1`）/②句柄不变/③自然并发（补充证据）+ §11.0 通则 5 |
| **N-12** | `begin_teardown()` 的实例身份没写 | `memory.py:718`（`RecallVectorView` 透传）、`app.py:1025`（`WritingPipeline(store=stores.vector)`） | §8.2 末段 + B-6(f)/变异⑥：断言 `app.state.memory._recall_view._inner is app.state.stores.vector` |
| **N-13** | `memory.reinforce` 会吞掉 G4 的拒绝（返回 ok） | `memory.py:2757-2761` | §8.2 末段：写明「不会变成错误码，只会变成一条 WARN」，并把它指定为 B-6(b′) 的信号 |
| **N-14** | 「即时 `off` 后 `up` 继承 `refused_lease`」的理由挂在 watchdog 的 11 s 上 | `cli.py:420-423,531`（`_OFF_POLL_TIMEOUT_S = 15.0`，探测超时 1.0） | §8.3 诚实段：上界是 `_OFF_POLL_TIMEOUT_S`；watchdog 只管 `/healthz` |
| **N-15** | 兜底写成「租约失败 ⇒ 只压不清」，把「设计期做不出租约」与「运行期拒绝」混为一谈 | v3 §10.5 兜底 | §10.5：拆成两行；运行期拒绝 = **零维护**（不压也不清） |

## 17. 证据、时效、置信度

**证据（file:line，全部在 HEAD 上本日复核）**

- 探针：`eval/2026-12-01T21-27-28Z-compact-probes.md`（= `.mnemoseeding/works/compact-probes-20261202/report.md`）`:14,41-50,52-67,66-67,71-77,80-93,99-104,116-133,134-153,155-164,179-218,222-242,244-254,266-275,289-302,305-321`。
- 症状与收益：`eval/2026-12-01T18-55-42Z-retriever-body-profile.md:18,21,62,68,71,73,74,75,76,77,79,80,99,104,122,132`。
- **引擎面（安装版只读，v3 新增引用）**：`site-packages/lancedb/table.py:1766-1810`（`optimize` 签名与 docstring：`cleanup_older_than` 默认 7 天、只留最新、`delete_unverified` 只管未验证残留 + 引擎级警告）、`:6072-6110`（`TableStatistics`/`FragmentStatistics` 注解）、`:1971,2374`（`checkout_latest`）。
- driver：`lancedb_embedded.py:132-139`（uri/db/**进程内**单锁）、`:153-163`（单写 merge）、`:169-179`（merge 携带计数）、`:209-238`（`upsert_chunks`，`:222` 取锁）、`:263-318`（`update_weights`，`:317-318` 取锁）、`:320-346`（`update_chunk_state`，`:345-346` 取锁）、`:354-377`（`search`，`:362` candidate_k、`:376` sort）、`:433-443`（`snapshot_read` 两步 pin）、`:498-581`（`_schema` 29 列）、`:596-613`（`_ensure_table` 开一次）、`:626-696`（`_to_row`；`:685-688` 计数写死）、`:698-747`（`_to_stamp` 不携带计数）。
- 读路径：`retrieve/readview.py:130-131`（passthrough）、`retrieve/assemble.py:485-492`（无 handler 的调用点）、`dream/snapshot.py:235`（dream 侧调用）。
- 写序与耐久：`daemon/ingest_recovery.py:34-40,41-77,82-88`；`ingest_queue.py:1-7`；`capture/stamper.py:354-366,368-392`。
- 生命周期与 teardown：`daemon/app.py:141-152`（10 s 预算与两个 stop 常量）、`:649-720`（`DrainLane` + `stop()` 的 failed/abandoned 语义）、`:1130-1244`（boot）、`:1244-1299`（teardown 顺序；`:1264` 的 `memory.close()`）、`:1368`（auth 中间件）；`daemon/memory.py:789-792`（reinforce 线程）、`:802-810`（`close()` 的 flush+join）、`:990-997`（`record_hits` 的 try/except）、`:1005-1015`（`_flush_reinforcement` 15 s）；`decay/sweeper.py:148-166,235`（扫描的异常吞并）。
- 单写者面：`daemon_state.py:20,41-48,53`（coordination lock 与其「ready 后释放」）、`:72-95`（`msvcrt`/`flock` 原语）；`cli.py:329-388`（`_up_locked` + `ready_callback`）、`:355`（`build_stores`）、`:390-417`（`cmd_up`）、`:560-592`（`on`）、`:717`（`doctor` 的 `build_stores`）。
- 配置面：`config.py:26-35`（`live_home_dir()` / `CONFIG_DIR`）、`:297-314`（`DecayConfig` 形态）、`:810-847`（`[decay]` 校验口径）、`:944-1090`（`default_config_toml`）。
- eval/home 注入点与生产者：`eval/bridge_sweep.py:105-123`；`eval/bridge_harness.py:144-…`；`eval/rescue_harness.py:40-…`；`eval/harness.py:322`；`eval/realcorpus_recall/isolation.py:53-56`（**`daemon_env` = R2 的生产者**）、`:109-122`（`pin_home_in_config`）、`:125-132`（`resolve_home_from_env`）；`eval/realcorpus_recall/cli.py:157-188`（home/pristine/work 流）、`corpus.py:39-72`（`copy_corpus` 不写磁盘清单）；`rest_client.py:202-…`。
- 端口与契约冻结面：`storage/ports.py:789-806`（`Capability` frozen exact list）、`tests/contract/method_mapping.py:1-32`（覆盖硬失败）。
- 测试先例：`tests/test_daemon.py:41-57`（进程内 lifespan + `CONFIG_DIR` patch）、`:2056`（`MNEMOSEED_LOCAL_HOME` setenv）、`tests/conftest.py:41-44`、`tests/test_lancedb_embedded.py:43-44,111-113,649-663`。
- 冻结面：`.mnemoseeding/works/design-addenda-20261202/470-golden-corpus-oracle-addendum-v1.md:338,341,393,401,433`；`docs/zh/design/460-kernel-recall-remediation-v1.md`、`-slices-v1.md`。
- 可靠性纪律：`docs/zh/design/07-durability-and-reliability.md:46,63-67,92-96`。
- **v4 新增的证据面（本机只读复核，2026-12-02）**：`asyncio/runners.py::Runner.close` 与 `asyncio/base_events.py::shutdown_default_executor`（`THREAD_JOIN_TIMEOUT = 300`）、`asyncio.to_thread` → 默认执行器；`uvicorn 0.52.3` 的 `Server.run` → `asyncio.run`；`util/daemon_executor.py:1-11,59-65,87-118`（daemon 线程 + 有界 `close`）；`retrieve/hybrid.py:76,178-188`（`RETRIEVER_CLOSE_TIMEOUT_S` 与 `close`，在 `memory.close()` 内被调用）；`daemon/memory.py:2757-2761`（`reinforce` 吞异常返回 ok）；`dream/snapshot.py:327-341,363-379` 与 `dream/trigger.py:352-359`（safe-clear 接缝与 `MERGE_DONE` 先写）；`cli.py:420-423,531`（`_OFF_POLL_TIMEOUT_S = 15.0`、`_OFF_PROBE_TIMEOUT_S = 1.0`、`off` 的轮询）；`daemon_state.py:72-95`（OS 锁原语，进程退出即释放）。

**时效**：源码、安装版 docstring 与探针 access **2026-12-02**（当日）；探针数字产生于 **2026-12-01**（≤ 90 天，直接采用）；引擎面是本机安装版的只读 introspect/docstring（`0.36.0`），不是上游文档——比联网文档更可靠，也会随升级失效（升级须重测 B-2/B-3/B-4/B-12）。**未使用任何联网第三方数字。**

**置信度**
- **高**：碎片来源（三种 regime 的实测一致性）、压实的收益与排名中性（同 build 两布局逐字节相同）、写入序红线（源码写死）、单锁纪律（driver 只有一把**进程内**锁）、`+2 版本`与清理语义（实测 + docstring）、teardown 顺序与常量（源码）、`snapshot_read` 的两步 pin 与 recall 路径无 handler（源码逐行）。
- **中**：稳态维护代价的上界（由 202 版本样本推出 256 片/深度 2 的上界）、`timedelta(0)` 单独是否回收 data 字节（B-9 将定）、触发常数（32/256/15 待 M5）、`already_compact` 的 `version_files` 阈值（3，B-11 校准）。
- **低**：10x-100x 的首次迁移代价、pre-commit kill 窗口、`delete_unverified` 在跨进程读下的实际风险面、第二个守护进程的存在频率（租约的现场必要性）。

## 18. 建议（下一步谁做什么）

1. main 把本文 + slices 交**独立设计 QA**（跨族）取 CLOSABLE；未 CLOSABLE 前不冻结。**本次 v4 的重点验收项是 B-1（第 5 步的线程与超时传播）、B-2（`MIN_CYCLE_SPACING_S` + 503 结局）、I-1/I-2（G4 的 oracle 与进程退出账）**，其余 11 条是收尾。
2. 冻结 ≠ 派工。工程须 owner 另行 start（OD-1）。
3. **顺序**：先跑 **B-9**（决定 B-2(ii) 是否能作断言）与 **B-11 的版本文件基线**（校准 `version_files <= 3`）；再落 P1 + M1 的 `_write_guard()`/`guard_path()`/`guard_lease()`/`guard_spacing()`/`snapshot_read` 重试（含 `_latest_version_fresh()` 与 `SnapshotPinLost`）；**B-1b、B-1c、B-6、B-6b、B-12d 必须在 M2 收口前绿**（它们分别钉住宿主契约、召回面结局、teardown 预算、进程退出账与间隔下限）。
4. **OD-3 必须在 M2 的 W3.7 落地前定**（`first_migration` 的默认值跟随它）。
5. M5 在 M1 之后立刻跑，回填 §12 的 5 个 `[未验证]`（min/hard/quiet/cooldown/稳态墙钟）与 `FRAGMENT_INTERVAL_S` 的本机值。
6. 任何一片收口都必须 `pwsh -File scripts/gate.ps1`；本批不新增 `ErrorSignalType` 成员、不新增迁移版本、不加 `Capability` 成员。

*完。本文为 PROPOSAL（DESIGN ONLY / 无门权 / 未经 v4 设计 QA / 未获 owner 批准），只写设计文本：未改产品源码/测试/配置、未改任何既有设计文档与冻结面、未写 `~/.mnemoseed-local`、未绑端口、未运行 daemon、未建临时表、未 commit/push、未写 `eval/corpus-baseline-home`（只读源码、只读安装版 docstring）。*
