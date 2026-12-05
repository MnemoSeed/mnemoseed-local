# 设计 472-fragment-compaction-slices v4 — 分片 / 依赖 / allowlist / stop 规则 / 验收闸

> **supersede（2026-12-05，issue #481 S4）：碎片常量的推导归 #481。** 本文件的分片结构、变异表与验收闸仍按原文有效；但碎片触发条件与 `hard_fragments` / `cooldown_s` 的推导改由 `481-storage-kernel-v2.md` §3.6 负责（`FRAGMENT_INTERVAL_S` 删除，重推导不得低于 `MIN_CYCLE_SPACING_S`）。主设计的 supersede 横幅见 `472-fragment-compaction-v1.md` 顶部。

> 状态：**PROPOSAL / DESIGN ONLY / 无门权**。配套主设计：`472-fragment-compaction-v1.md`（v4，裁决 SHIP-WITH-ADJUSTMENTS + v3→v4 的 15 条见其 §0.3/§16.4）。
> 声明：本席 solution-architect（只读席位）；源码、安装版 docstring 与探针 access 2026-12-02。
> **修订：v3, 2026-12-02。** 相对 v2 的切片结构，五处实质改动：①**M1 增加三件事**——`snapshot_read` 重试（B-1）、`_write_guard()` 统一取锁闸门（B-2 的 G3/G4）、租约校验与 `version_files` 判据（B-3/I-5）；②**M2 的 teardown 改为「出循环 + deadline」**并把首迁移交给 `first_migration` 键（B-2/I-7）；③**allowlist 新增 `eval/realcorpus_recall/isolation.py`（+1 行 R2 生产者）**（I-6）；④**B-6/B-7 的 substrate 从真 daemon 改为进程内 `TestClient`**，端到端只留 B-6b/B-5b-ii（I-2）；⑤**每个合成 bar 必须钉住并断言 `MNEMOSEED_LOCAL_HOME`**，并新增通则变异 M-env（I-8）。文件名保持 v1（overwrite in place）。
> **修订：v4, 2026-12-02（配套主设计 v4；delta 复审 2 BLOCKER / 7 IMPORTANT / 6 NIT，逐条见主设计 §16.4）。** 相对 v3 的切片，六处实质改动：①**M1 新增 `guard_spacing()` 与 `_latest_version_fresh()`**，`_write_guard()` 必须检查 `acquire()` 的返回值（B-2/N-10）；②**M2 第 5 步改为专用 `DaemonExecutor` + 吞超时继续**（B-1：`to_thread` 的 worker 不是 daemon 线程，且超时会逃出 lifespan）；③**租约改为按周期重试、显式收 `home` 参数**（I-7/I-6）；④**M5 增加合法的租约路径**（自钉 `MNEMOSEED_LOCAL_HOME` + `acquire_daemon_lease`），否则它测到的全是 `refused_lease`；⑤**不许把被 deadline 封顶的段当 oracle**（§0-8）；⑥变异表 30 → **41**（40 个 bar 变异 + M-env），并补记 v3 漏数的 B-6b。

## 0. 授权边界（硬）

1. **本批是 PROPOSAL**：独立设计 QA CLOSABLE + 冻结 + owner 显式 start 之前，**不得**派工、不得改产品源码/配置/测试、不得 git 写操作、不得绑 7788/4096、不得写 `~/.mnemoseed-local`、不得改冻结的 450/451/452/460 与 470 增补。
2. **`eval/corpus-baseline-home` 只读，且「只读」= 连打开都不做**：LanceDB 打开数据集会写 `_versions/latest_version_hint.json`，所以任何测量/测试都必须先 `robocopy` 到 `%TEMP%\opencode\472-<id>\` 再打开。
3. **`eval/` 的写权限**：只允许**新建** `eval/<utc>-fragment-maintenance.{md,json}`（M5 的交付物，owner 跑）；**禁止**在 `eval/corpus-baseline-home/` 下新建、修改、删除任何文件。带外（非 owner）运行一律写 `%TEMP%`，并把临时路径写进 issue 评论。
4. **唯一 oracle**：主设计 §11 的 B-1..B-12d（每条带变异）+ `pwsh -File scripts/gate.ps1`。**禁止**用「压完感觉更快」「doctor 更绿」当验收。
5. **fail-closed + 优先级**（主设计 §11.4，NIT-10）：任何 bar 未跑、跑不出、或变异不变红 ⇒ 该片**不许收口**，标签必须是 UNKNOWN，不许写 PASS。**把 bar 标成 UNKNOWN 不解除片的收口禁令**：片保持 `UNCLOSABLE`，并把该风险作为 owner 可见项呈报。降级只改 claim 的标签（例如「并发写安全 = 未观测到问题」），不改「片能否收口」。
6. **测试隔离的硬规则**（v3 新增，I-8）：每一个合成 bar **必须**同时做两件事——`monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", str(tmp_path))` **和** `assert store.process_home() == tmp_path.resolve()`（M1-W2.5 必须把 home 解析暴露成 `process_home()`，供 bar 与状态面共用同一条解析）。没有这两行的合成 bar 会被 R1 判 `refused_path`（`tests/test_lancedb_embedded.py:43-44` 就是这种不钉 home 的写法），**那不是被测代码的错，是 bar 的错**；通则变异 **M-env** 证明这条规则承重。
7. **拒绝必须可见**（v3 新增，I-9）：任何 bar 断言 `refused_*` 时，必须同时断言状态面 `last_result` 与 boot 期 WARN 条数；只断言返回值不算通过。
8. **不许把被 deadline 封顶的段当 oracle**（v4 新增，主设计 §11.0 通则 4）：任何被 `wait_for(T)` 包住的段，「时长 < T」的断言**恒真**。要测 G4 就测「强化写放弃的**时刻**」，要测 B-1 就测「进程退出的**墙钟**」——两者都没有被任何 deadline 覆盖。
9. **强制发生，不许「允许发生」**（v4 新增，主设计 §11.0 通则 5）：竞态/重试类 bar 必须用确定性形状逼它发生（事件同步、monkeypatch 一个已被 prune 的版本号）；自然并发只作补充证据。

## 1. 切片总表

| 片 | 目标 / 根因 | 依赖 | 文件 allowlist（只准动这些） | 验收闸 | 工程 start |
|---|---|---|---|---|---|
| **P1** | 配置面：`[maintenance]` 有正式归属（默认关 + `tick_s` + `first_migration` + **范围**校验） | 无 | `src/mnemoseed_local/config.py`、`src/mnemoseed_local/configwrite/service.py`、新 `tests/test_config_maintenance.py` | 默认解析成功且 `enabled == False`、`first_migration == "verb"`；非法值 boot 失败；`tick_s` **不做**与 `0.074` 的比较（I-4） | 需（本批不授权） |
| **M1** | driver 维护面：`fragments()` / `version_files()` / `maintain()`（压+清、同句柄、`checkout_latest`）、**`guard_path()`（R1/R2）**、**`guard_lease()`**、**`guard_spacing()`**、**`_write_guard()`（G3/G4）**、**`snapshot_read` 重试（含 `_latest_version_fresh` / `SnapshotPinLost`）**、`already_compact`（含 `version_files`） | 无（`guard_lease` 只依赖 `daemon_state` 的**读**接口，不新增文件写入） | `src/mnemoseed_local/storage/drivers/lancedb_embedded.py`、新 `tests/test_lancedb_embedded_maintenance.py` | B-1、**B-1b**、**B-1c**、B-2、B-3、B-4、B-5、**B-5b-i**、**B-5c-i**、**B-5d-i**、B-8、B-10、**B-11** 全绿且变异全红 | 需 |
| **M2** | 守护进程维护循环 + 端点 + teardown（不阻塞事件循环、stop 先于排水、**`memory.close` 出循环（专用 `DaemonExecutor`）+ deadline + 吞超时继续**、租约登记、循环与 verb 共享排他标记、首迁移跟随 `first_migration`） | P1、M1 | 新 `src/mnemoseed_local/daemon/maintenance.py`、`src/mnemoseed_local/daemon/app.py`、`src/mnemoseed_local/daemon_state.py`（**只新增租约的取得/登记/释放**） | **B-6**、B-7、**B-12d** 绿且变异红；teardown 整段 ≤ 11 s；boot 不补压 | 需 |
| **M4** | 显式 verb：`maintain [--status\|--compact\|--reclaim]`（端点客户端，不直接开表） | M2 | `src/mnemoseed_local/cli.py`、新 `tests/test_cli_maintain.py` | daemon 关闭时明确报错；`--status` 只读且打印 `last_result`；`--reclaim` 走端点且要求确认 | 需（OD-8 未决前不启动） |
| **M5** | 测量片：碎片-延迟曲线 + before/after + **独立 oracle 的排名中性** + **B-9（清理隔离）** + 本机 `FRAGMENT_INTERVAL_S` | M1 | 新 `src/mnemoseed_local/eval/fragment_maintenance.py`、新 `tests/test_eval_fragment_maintenance.py`、`eval/` **新**报告 | B-12a、**B-12b**、B-12c 绿；B-9 出数（无判定）；**W5.8 的租约路径生效（`refused_*` 出现即作废测量）** | 需 |
| **M6** | 集成片：真 daemon（spare port + temp home）端到端 + 冻结面隔离 + **R2 生产者的落地与验证** | M2、M4 | 新 `tests/test_maintenance_integration.py`、`eval/` 另一 slug、**`src/mnemoseed_local/eval/realcorpus_recall/isolation.py`（+1 行）** | **B-6b**、**B-5b-ii**、B-5c-ii 绿；隔离清单 + `pwsh -File scripts/gate.ps1`；A9 标 NOT-EXECUTED | 需 |

**已删除的片**：v2 已删的 **M3（强化写时间合并）**（§8），v3 不恢复。

## 2. 每片 work units

### P1 · 配置面

- **W1.1** `Config` 新增 `MaintenanceConfig(enabled: bool = False, tick_s: float = 5.0, min_fragments: int = 32, hard_fragments: int = 256, quiet_s: float = 15.0, reclaim_data: bool = False, first_migration: Literal["verb","auto"] = "verb", first_migration_fragments: int = 256)`，与 `DecayConfig` 同构的 frozen dataclass + `load_config` 解析，口径照 `config.py:810-847`。
- **W1.2** **范围校验（I-4 的修法）**：`0 < tick_s <= 60.0`、`min_fragments >= 1`、`hard_fragments >= min_fragments`、`quiet_s >= 0`、`first_migration ∈ {"verb","auto"}`，越界 → `ConfigError("maintenance.<key>", …)`。**禁止**在 `load_config` 里做 `tick_s <= hard_fragments * 0.074` 这类跨机器不等式（它会否掉 slices §7 自己的脚本场景，也不该把一台机器的实测当定律）。
- **W1.3** `configwrite` 注册可写键：`maintenance.enabled`、`tick_s`、`min_fragments`、`hard_fragments`、`quiet_s`、`reclaim_data`、`first_migration`（形态照 `configwrite/service.py:683-689`）。**不注册 `keep_versions`**（引擎无法兑现）。
- **W1.4** 热生效：维护循环每 tick 重读 `self._config`（`decay/sweeper.py:89-113` 的同构做法）。
- **W1.5** `default_config_toml()` 只加**注释行**（`# [maintenance]` / `# enabled = false` / `# tick_s = 5.0` / `# first_migration = "verb"` …），不写活键 ⇒ 「缺席 = 关」。
- **W1.6** 配置参考文档只**追加**新段（不改既有行字节）。
- **W1.7** boot 期日志（不是校验，§7.6）：`per_tick_growth_bound = tick_s / FRAGMENT_INTERVAL_S` 打 INFO 一行；`> hard_fragments` 时再 WARN 一行。`FRAGMENT_INTERVAL_S` 常量标注「探针机器实测 0.074，目标机器需重测（B-12c）」。
- 验收：`uv run pytest -q tests/test_config_maintenance.py` 绿；默认配置 `maintenance.enabled is False`、`first_migration == "verb"`；非法值 boot 期 `ConfigError`；**`tick_s = 5.0 + hard_fragments = 8` 必须被接受**（否则脚本场景与默认配置互斥）。
- **禁止**：不得在此片引入任何运行时行为（只解析与暴露）；不得改 `DecayConfig`。

### M1 · driver 维护面

- **W2.1** `fragments() -> MaintenanceStats`：读 `self._table.stats()`，**用字典访问**（0.36 运行期返回 dict；属性访问会 `AttributeError` 而 mypy 不报），键缺失/类型不符 → `MaintenanceUnavailable`；带 `version`、`total_bytes`、`num_fragments`。**不取写锁**。
- **W2.2** `version_files() -> int`（**v3 新增**，I-5）：`len(os.scandir(os.path.join(self._uri, "_versions")))`——一次目录列表，不进 manifest、不调引擎。成本上限由 B-8 的第二条断言钉住（p50 < 30 ms）。
- **W2.3** `maintain(*, stop: threading.Event | None = None, reason: str = "loop") -> MaintenanceResult`：
  1. `guard_stop()` → `stopped`；
  2. `guard_path()`（W2.5）→ `refused_path` / `refused_protected_home`；
  3. `guard_lease()`（W2.6）→ `refused_lease`；
  4. `guard_nothing_to_do()`（W2.4）→ `already_compact`；
  5. `self._write_lock.acquire(timeout=MAINT_LOCK_ACQUIRE_TIMEOUT_S)`（轮询 stop）→ 超时 `busy`；
  6. **`try:`** `stop` 再查一次 → `stopped`；`t0 = self._table.version`；`self._table.optimize(cleanup_older_than=<retention>, delete_unverified=<reclaim>)`；`self._table.checkout_latest()`；`after = self.fragments()`；**`finally: self._write_lock.release()`**（NIT-8）；
  7. `after.version - t0 != 2` ⇒ WARN `version_budget_exceeded`（**不失败**）；
  8. 更新内存状态：`last_result`、`last_cycle_at`、`last_fragments`、`last_history_bytes`。
- **W2.4** `guard_nothing_to_do()`：`num_fragments <= 1 and version_files <= ALREADY_COMPACT_VERSION_FILES (3)`。**禁止**只看 `num_fragments`（那会让「被杀的压实留下的 4,003 个版本」永远不被回收，见 I-5）。阈值 3 由 B-11 校准。
- **W2.5** **路径拒绝（B-3/I-6/I-8）**：`dataset = Path(self._uri).resolve()`；`home = Path(os.environ.get("MNEMOSEED_LOCAL_HOME") or config.CONFIG_DIR).resolve()`——**调用时解析**，`config.CONFIG_DIR` 取**模块属性**而不是 import 时绑定名（否则 `tests/test_daemon.py:56-57` 那类 patch 失效，所有合成 bar 会被误判 `refused_path`，I-8）。把这段解析暴露为 `process_home()`（同一函数供 bar、状态面与 `doctor` 用，避免三处各写一遍解析）。`dataset.is_relative_to(home)` 为假 → `refused_path`；`home` 命中 env `MNEMOSEED_LOCAL_PROTECTED_HOMES`（逗号分隔，两侧都 `resolve()`）→ `refused_protected_home`。判据一律 `resolve()` + `is_relative_to`，不做字符串前缀比较。
- **W2.6** **租约校验（B-3/I-7）**：`guard_lease()` 调 `daemon_state.lease_owned_by_this_process(process_home())`（M2 的 W3.8 提供；M1 只依赖**读**接口，且 `raising=False` 地容忍该函数尚未落地）。失败 → `refused_lease`。M1 的单元测试用 `daemon_state.register_lease(tmp_home, handle)` 注入（**不新增 `*_for_tests` 专用入口**：测试用的登记与生产用的是同一条路径，否则「测试绿、生产拒」的缝就又开了），或 `monkeypatch.setattr(daemon_state, "lease_owned_by_this_process", lambda home: True)`。**判据必须是锁本身，不是 lease 文件里的 pid**（`TerminateProcess` 后 pid 文件会留下假阳性）。
- **W2.7** **`_write_guard()`（G3/G4，B-2 的修法本体）**：一个内部上下文管理器——窗口外 `self._write_lock.acquire()`（阻塞、`timeout=None`，**语义逐字不变**），`begin_teardown()` 之后改为 `acquire(timeout=TEARDOWN_WRITE_LOCK_TIMEOUT_S)`（`0.5`，派生见主设计 §12），超时抛 `StoreBusyDuringTeardown`。**`acquire()` 的返回值必须被检查**（N-10）：`if not acquired: raise StoreBusyDuringTeardown`，且 `__exit__` 只在**取得成功的那一次** `release()`——`with self._lock:` 的形态拿不到 bool，所以 `__enter__/__exit__` 必须手写。用 `with self._write_guard():` **替换全部** `with self._write_lock:`（`upsert_chunk` `:153`、`upsert_chunks` `:222`、`delete_chunk` `:241`、`mark_consolidated` `:249`、`purge_range` `:258`、`update_weights` `:317`、`update_chunk_state` `:345`，共 7 处）。DRY：一条路径，不在每个方法里复写 `if`。**`maintain()` 不用它**（它有自己的 `MAINT_LOCK_ACQUIRE_TIMEOUT_S` + stop 轮询）。**`begin_teardown()` 必须置在 `stores.vector` 这一个实例上**（`app.state.memory._recall_view._inner` 是 `memory.py:718` 的透传，`WritingPipeline(store=stores.vector)` 在 `app.py:1025`）——N-12 的身份断言见 B-6(f)。
- **W2.8** **`snapshot_read` 重试（B-1/B-2/I-3/I-4）**：见主设计 §6.4 的伪代码，一字不差：①第一次尝试 pin `self._table.version`（**只读属性，热路径一个字节不变**）；②只有消息含 `no longer exists` 的 `ValueError` 才算「版本被清」，其它 `ValueError` 原样抛（I-3：v3 的 `except ValueError:` 过宽）；③重试的 pin 来自 `_latest_version_fresh()`（`self._db.open_table(self.table_name).version`，**不碰共享句柄**——I-4：v3 的 `checkout_latest()` 在无锁的读者线程上改 `self._table`，与写锁内的 commit 争同一个 `Table` 对象）；④第二次失败 `snapshot_pin_lost += 1` 后抛 `SnapshotPinLost`（typed，**不返回空集**）；⑤`count_rows` 与**全部**分页都在 `_pinned_scan` 里（mid-scan 的 `ValueError` 同样触发整段重试）。**`_latest_version_fresh()` 只在重试路径调用**：热路径成本不变，重试路径成本 `[未验证]`（修复：B-1b① 记录该路径 p50）。
- **W2.9** 失败分类（typed，不吞成 `None`）：`not_supported` / `busy`（`EACCES/EPERM/EBUSY`，有界退避 3 次）/ `no_space`（`ENOSPC`）/ `refused_path` / `refused_protected_home` / `refused_lease` / **`too_soon`（距上次 prune < `effective_spacing`，一并返回 `retry_after_s`）** / `stopped` / `already_compact` / `error`。**`maintain()` 的这些全是返回值，永不异常逃逸**；`maintain()` 内部**任何**异常路径都必须经过 `finally` 放锁（NIT-8：`prune` 测试要断言 `optimize` 抛错后 `self._write_lock.locked() is False`）。**唯一的 typed 异常在只读面**：`snapshot_read` 第二次失败抛 `SnapshotPinLost`，由 `app.py` 的 exception handler 映射成 `503 recall_snapshot_unavailable`（主设计 §6.4）——召回面不许出现「200 + 空集」。
- **W2.10** 拒绝的可见性（I-9）：`last_result` 与 `pruned_pin_retries` 在 store 上可读（`maintenance_state()`）；boot/WARN 的刷屏纪律由 M2 的循环负责（同因不重复）。
- **W2.11** 测试 `tests/test_lancedb_embedded_maintenance.py`：B-1、B-1b、B-2、B-3、B-4、B-5、B-5b-i、B-5c-i、B-5d-i、B-8、B-10、B-11 + 全部变异；**每个用例都先钉 `MNEMOSEED_LOCAL_HOME` 并断言**（§0-6）。
- **W2.12** docstring 只写「这段代码做什么」（仓规：不写 issue/PR/QA/人名/事故史）。
- **禁止**：不改 `search`/`list_chunks` 实现；不改 `_write_lock` 的类型与获取顺序（唯一例外是 W2.7 的窗口内形态）；不动 `_schema()`；不引入第二句柄；**不改 `daemon/memory.py`**。
- 验收：13 条 bar 绿（B-1、B-1b、**B-1c**、B-2、B-3、B-4、B-5、B-5b-i、B-5c-i、B-5d-i、B-8、B-10、B-11）+ 对应变异全红；`uv run mypy src` 干净（但**记住** mypy 对 `stats()` 的形态无能为力，如实写进 W2.1 的测试）。

### M2 · 守护进程维护循环 + 端点 + teardown

- **W3.1** 新模块 `daemon/maintenance.py`：`MaintenanceLoop`（形如 `IdleFlushSweeper`，`idle_flush.py:46-148`），`run_forever()` 每 `tick_s` 一次「读判据 + 决策」；`run_once()` 供测试单步；`request_stop()` / `close(timeout)`。
- **W3.2** 判据与状态（主设计 §7.3）：`last_grow_at` := 观察到 `num_fragments` **最后一次增加**的 tick 时间（**只由计数增加推进**，不区分来源）。**禁止**用「任一写事件的时间戳」当静默窗（v1 的自激 bug）。**同时把「强化引起的 +1 也会推后 `last_grow_at`」写进注释与 B-7⑤ 的脚本**（I-3）。
- **W3.3** 决策：`fragments >= hard_fragments` 且（**首迁移放行**：`fragments > first_migration_fragments` 时要求 `first_migration == "auto"`，否则只 WARN + 状态行 `first_migration_pending`）→ 压；否则 `fragments >= min_fragments` 且 `now - last_grow_at >= quiet_s` 且过 cooldown → 压；否则 no-op。**首迁移的判定只在这一处**，别在别处再写一遍（I-7 的三处矛盾就是这么来的）。
- **W3.4** 日志与计数：压实前 INFO（`before` / `bytes` / `mode(soft|hard|manual)`），后 INFO（`after` / `elapsed_ms` / `result` / `versions_after` / `pruned_pin_retries`）；observability 计数同构（`observability.py:94-144`）。**拒绝的 WARN 每次 boot 一条**（`refused_path` / `refused_protected_home` / `refused_lease`），同因不重复刷（I-9）。
- **W3.5** 端点：`GET /maintenance/status`、`POST /maintenance/compact`、`POST /maintenance/reclaim`，挂自己的 `APIRouter`（不要塞进 `memory.py`）；`app.py` 只加 `include_router`（`:1354-1358`）与 lifespan 的 task；全局 `auth_middleware` 自动覆盖（`:1368`）。状态体字段见主设计 §10.6。语义：进行中 → `409 already_running`；不支持（鸭子探测失败）→ `501`；`reclaim` 需 `?confirm=true` **且**持租约。
- **W3.6** **循环与 verb 共享的排他标记 + 间隔下限**：①一个 `threading.Lock` 的 `acquire(blocking=False)` 语义——拿不到就立刻 `409`/`busy`，**不排队**（两次 prune **不重叠**）；②两条 prune **相距够远**由 `maintain()` 里的 `guard_spacing()` 保证：`now - last_maintain_started_at >= max(cooldown_s, MIN_CYCLE_SPACING_S)`（`MIN_CYCLE_SPACING_S = 20.0` 是**代码常量**，`cooldown_s` 只能抬高），否则 `too_soon`。**两者是不同的不变式**（主设计 §7.5）：①是锁的正确性，②是主设计 §6.4 数值论证的**唯一**前提；v3 只写了 ① 并把它当成了 ②。两者都必须在 `maintain()` 内部（单一实现点，循环与 verb 自动继承），由 **B-12d** 同时钉住。
- **W3.7** **teardown 顺序（写死；B-2 的修法含预算）**：
  ```
  1. maintenance.request_stop()
  2. stores.vector.begin_teardown()            # G3/G4 从这一刻生效
  3. 取消并 await decay/scheduler/idle_flush 任务
  4. await decay.close(2.0)
  5. await _close_memory_bounded(app.state.memory)          # 专用 DaemonExecutor + deadline；超时记账后**继续**
  6. await dream_worker.stop()
  7. lane: submit 全部 session → await lane.stop()
  8. await stores.close()
  9. daemon_state.release_lease()
  ```
  第 5 步必须与主设计 §8.3 一致：**`DaemonExecutor(max_workers=1)` + `asyncio.wrap_future` + `wait_for(MEMORY_CLOSE_TIMEOUT_S=1.0)` + `except Exception` 记账后继续**。**不许用 `asyncio.to_thread`**（B-1）：它的 worker 是 loop 默认执行器的**非 daemon** 线程，`asyncio.run`（`uvicorn 0.52.3 Server.run` 走的就是它）收尾时会 `shutdown_default_executor(THREAD_JOIN_TIMEOUT=300)` 并 join 它 ⇒ 进程在 lifespan 之后还活 ≈27 s（`memory.close` 的内部上界：15 s flush + 10 s join + 2 s retriever），而 `off` 的轮询上界只有 `_OFF_POLL_TIMEOUT_S = 15.0 s`（`cli.py:422,531`）。**超时不是失败**，但这份「不是失败」来自 daemon 线程（`util/daemon_executor.py:59-65`），**不是**来自「`to_thread` 是 daemon」这个假前提；而且第 5 步的异常**绝不许**逃出 lifespan（否则第 6-9 步不执行：排水不 flush、`stores.close()` 不跑、租约不释放 ⇒ 立即可见的 `up` 继承 `refused_lease`）。`MEMORY_CLOSE_TIMEOUT_S` 与 `TEARDOWN_WRITE_LOCK_TIMEOUT_S` 的派生关系见主设计 §12。**不等待维护线程**（daemon 线程，随进程亡）。
- **W3.8** **租约（B-3/I-7/I-6）**：`daemon_state` 新增 `acquire_daemon_lease(home)`（非阻塞，`msvcrt.locking`/`fcntl.flock`，与 coordination lock 同一套原语）、`register_lease(home, handle)`、`lease_owned_by_this_process(home)`、`release_lease(home)`。**全部显式收 `home`**，文件是 `process_home()/daemon.lease`（调用时从 `MNEMOSEED_LOCAL_HOME` 解析，缺省回落模块属性 `config.CONFIG_DIR`）——**不许用 import 期绑定的 `CONFIG_DIR`**：M5 在 import 之后才钉 home，用旧值会把租约写进已安装的 home（破红线）。登记表**按 resolve 后的 home 键控**（一个进程同时开两个数据集时，A 的租约不替 B 开闸）。lifespan 启动时取得并登记；拿不到 ⇒ WARN + 状态面 `lease_state=refused`，**守护进程照常服务**；**此后每个维护周期非阻塞重试一次**（I-7：不重试就把「旧进程还在退出」的瞬时竞争变成整段 boot 无维护权）。**不延长 coordination lock**（它的语义是 on/off 转换窗口）。lease 文件内容（pid/started_at）只供日志与 `--status`。
- **W3.9** boot：**绝不补压**；只读一次 `fragments()` + `version_files()` 并 INFO 一行；打 `per_tick_growth_bound` 日志（P1-W1.7 的值）。
- **W3.10** 测试 `tests/test_daemon_maintenance.py`：**进程内** `TestClient(app)` + 真实 store + temp home（先例 `tests/test_daemon.py:41-57`）；B-6、B-7、B-12d + 变异。
- **禁止**：不得改 `daemon/memory.py`；不得在 boot 序列插任何压实调用；不得新增除 P1 之外的配置键。
- 验收：B-6、B-7、B-12d 绿 + 变异红；B-6 的整段墙钟 ≤ 11 s；`/healthz` 在压实期间仍应答（由 M6 的 B-6b 端到端补证）。

### M4 · 显式 verb

- **W4.1** `mnemoseed-local maintain [--status | --compact | --reclaim] [--json]`，走 `DaemonClient`（形态照 `cli.py:912-921`）。
- **W4.2** daemon 不可达 → 明确文案「cannot reach the daemon (start it with 'mnemoseed-local up')」，**不**退回「自己开表压」（跨进程抢写 + R1/租约会拒）。
- **W4.3** `--status` 只读并打印 `last_result` / `fragments` / `history_bytes` / `pruned_pin_retries`；`--compact` 触发；`--reclaim` 触发并打印引擎级警告 + 需要 `--yes`。
- **W4.4** `refused_lease` / `refused_path` / `refused_protected_home` 在 CLI 侧要有**不同**的文案（一个是被挡住，一个是被别的进程占着），别都印「failed」。
- 验收：`tests/test_cli_maintain.py`：daemon 关闭 → 非零退出 + 指定文案；`--status` 不产生写；三个 flag 打到正确路径（假 client）；三种 refused 的文案不同。
- **禁止**：不改其它 verb；不加依赖。

### M5 · 测量片

- **W5.1** 新 `src/mnemoseed_local/eval/fragment_maintenance.py`：`--home`（**只读**）、`--work`（默认 temp 副本）、`--out`、`--passes fragmented,compacted,curve,ranking`；**唯一写落在 `--work` 下的副本**，`--home` 连打开都不做。**启动时必须自己钉 home 并取得租约（I-6）**：见 W5.8。
- **W5.2** pass (a) fragmented（副本原样）；(b) compacted（同一副本先 robocopy 一份再压）。
- **W5.3** **B-12b 的独立 oracle（I-1 的修法）**：在 eval 进程内实现 `exhaustive_topk(dense, sparse, filter, k)`——用 `get_dense()` 取稠密向量、`list_chunks()` 取行、自算 `_fused_similarity`、自行排序；**不经过 `search()`**（否则 `candidate_k`/`hits.sort` 的变异会同时改两边，永远不翻红）。比较对象：同一 compacted 副本上 `search()` 的 top-200 与 oracle 的 top-200 逐项相等；以及 fragmented 布局与 compacted 布局的 `search()` top-200 逐项相等。**报告里必须写明**：这两条证明的是「压实中性 + 与独立实现一致」，**不**证明「跨 build 的排名保持」（后者 NOT-EXECUTED，主设计 §11.2）。
- **W5.4** pass (c) **碎片-代价曲线**：同 21,894 行的 1/10/32/100/256/1000 片表，各测 `count_rows(filter)`、ids-only KNN、`maintain()` 墙钟、`num_small_fragments`；**并跑 100 次单行 commit 计时**，产出**本机**的 `FRAGMENT_INTERVAL_S`（回填主设计 §12 的「目标机器」行）。
- **W5.5** **B-9 的隔离测量**：在 4,000 片合成表上跑 `p3_cleanup.py --cleanup-days 0`（**不带** `--delete-unverified`），记录 Δversions / Δdata 文件 / Δbytes；结论决定 §6.5 的 B 与 C 谁做默认，以及 **B-2(ii) 是否可作断言**。
- **W5.6** 测量口径：n=7 中位 + 2 遍预热 + 20 次收敛序列（`…profile.md:104,122,132`）；报告写明与 `…profile.md` 的可比性（同调用形状）。
- **W5.7** 报告：`eval/<utc>-fragment-maintenance.{md,json}`，含 isolation 段（副本路径、是否碰过 7788、是否写过 installed home、副本版本前后）与 oracle 段（oracle 的实现口径、比较项数、差异计数）。
- **W5.8** **测量进程的租约路径（I-6：没有它，M5 测到的全是 `refused_lease`）**：M5 是一个**独立的单写者进程**（它独占自己 `%TEMP%` 下的副本），所以它必须走与守护进程相同的合法路径，而不是绕过闸门：
  1. `os.environ["MNEMOSEED_LOCAL_HOME"] = str(work_root)`（`work_root` = 副本目录的父目录；**必须在 `build_stores` 之前**设，且必须在 `%TEMP%` 下）；
  2. `assert store.process_home() == work_root.resolve()`（主设计 §11.0 规则 2）；
  3. `handle = daemon_state.acquire_daemon_lease(work_root)`；取不到 ⇒ **中止本次测量并报错**（`refused_lease` 的测量结果没有意义）；
  4. `daemon_state.register_lease(work_root, handle)`；断言 `lease_owned_by_this_process(work_root) is True`；
  5. 结束时 `release_lease(work_root)`（`finally`；进程崩了内核也会释放锁）。
  **验收断言**：M5 每一次 `maintain()` 的 `last_result` 不许是任何 `refused_*`；出现一次即作废本次报告（不许把拒绝写成「维护无收益」）。**禁止**给 `maintain()` 加 `lease=` 这类可传入的租约参数——可传入即可伪造。
- 验收：B-12a、B-12b、B-12c 绿 + 3 个变异红；B-9 出数（无判定）；**W5.8 的 5 步全部被断言到**（`refused_*` 出现即作废本次测量）。
- **禁止**：不得写 `eval/corpus-baseline-home`（连打开都不许）；不得把评测代码 import 进运行时路径。

### M6 · 集成片

- **W6.1** temp home（spare port）上喂 N 条 ingest + M 次 recall，断言 recall 响应字段与本批基线一致（不改 ranking ⇒ 同输入同输出）。
- **W6.2** 维护开着跑一整段：`num_fragments` 收敛、`/healthz` 在压实期间仍应答（**B-6b**：100 ms 采样、无 5xx/超时）、`/memory/recall` 在压实期间仍 200。
- **W6.3** 互斥：并发两次 `POST /maintenance/compact` → 一个 200 一个 409。
- **W6.4** **R2 生产者的落地与端到端拒绝（I-6）**：`eval/realcorpus_recall/isolation.py:53-56` 的 `daemon_env()` **+1 行** `env["MNEMOSEED_LOCAL_PROTECTED_HOMES"] = str(home)`；`B-5b-ii` 用**真实生产者**起一个 S0 形状的 work home（`enabled=true`）并断言 `refused_protected_home` + `Δversion == 0` + `data`/`_versions` 文件数不变。
- **W6.5** 租约的跨进程半边（**B-5c-ii**）：daemon A 在 home 上起、daemon B 在同一 home 的 spare port 上起 ⇒ B 的 `/maintenance/status.last_result == "refused_lease"`、B 的 `POST /maintenance/compact` 被拒；A 仍能压实成功。**v4 追加（I-7 的 oracle）**：把 A 正常 `off`（并等到进程真的消失），断言 B 在 **≤ 2 个维护周期**内 `lease_state` 变 `held`，且其下一次 `maintain()` 真的做了（`last_result="done"`、`Δversion == 2`）——这条断言把「一次性取租约」的永久性打成 RED。
- **W6.6** 隔离断言（**NIT-6 的修法，不许写成空话**）：
  1. `GOLDEN_HOME` 在本机的解析结果**记入报告**（存在/不存在都要记）；
  2. 本批**没有代码路径**会写它：静态单测断言 `guard_path()` 对 GOLDEN_HOME 形状的路径返回 `refused_path`，且 `daemon_env` 会给它写 protected 标记；默认关也覆盖；
  3. `~/.mnemoseed-local` 的 mtime 前后比对；未绑 7788/4096。
- **W6.7** `pwsh -File scripts/gate.ps1` 全绿；**A9 标 NOT-EXECUTED**（`GOLDEN_HOME` 未创建，主设计 §11.2），不许写「S0 未变」。
- 验收：W6.1-W6.7；A9 不是验收项。
- **禁止**：本片不改 `src/` **除 `isolation.py` 的那一行**；集成测试用 marker 隔离（默认 `pytest -q` 不跑），或用 TestClient + 真实 store。

## 3. 依赖 / 并行性 / 文件面冲突检查

```
P1 ─┐
    ├─> M2 ─> M4 ─┐
M1 ─┘            ├─> M6
M1 ─────────────> M5
```

| 批次 | 可并行片 | 文件面互斥证明 |
|---|---|---|
| 1 | **P1 ∥ M1 ∥ M5 的 B-9 预跑** | P1 = {`config.py`, `configwrite/service.py`, 新 `tests/test_config_maintenance.py`}；M1 = {`lancedb_embedded.py`, 新 `tests/test_lancedb_embedded_maintenance.py`}；B-9 预跑**只写 `%TEMP%`**、不改任何文件。两两不交 |
| 2 | **M2 ∥ M5** | M2 = {新 `daemon/maintenance.py`, `daemon/app.py`, `daemon_state.py`, 新 `tests/test_daemon_maintenance.py`}；M5 = {新 `eval/fragment_maintenance.py`, 新测试, `eval/` 新报告}。**不交叠** |
| 3 | **M4 ∥ M6** | M4 = {`cli.py`}；M6 = {新 `tests/test_maintenance_integration.py`, `eval/` 另一 slug, `eval/realcorpus_recall/isolation.py`（+1 行）}。不交叠 |

- **测试 oracle 碰撞**：6 个新测试文件互不相同，且都不改既有测试 ⇒ 无「同一断言两种期望」。
- **M3 删除后消失的冲突**：v1 里 M2 需要「写路径的 `last_write_at`」而被迫碰 `memory.py`（与 M3 冲突）。v2/v3 的静默窗由**计数变化**推出 ⇒ `memory.py` 从全部 allowlist 移除。
- **M1 内部顺序（真依赖，不并行）**：`_write_guard()`（W2.7）必须先落，因为它同时服务 B-6 与 B-10；`snapshot_read` 重试（W2.8）与 `guard_path`（W2.5）互不依赖，可在同一 session 内任意顺序。
- **共享只读依赖（非写冲突）**：M5/M6 都读 `eval/corpus-baseline-home`（**只做 robocopy，不打开**）；M6 读 M2 的端点常量、M5 读 M1 的 `maintain()` 签名 ⇒ 依赖已落地，不是并行写。
- **`daemon_state.py` 的冲突面**：M2 是**唯一**写者（新增 4 个函数）；M1 只 `import` 它的读接口（`lease_owned_by_this_process`）⇒ 若并行，M1 的测试必须在 import 时容忍该函数缺失（用 `monkeypatch.setattr(daemon_state, "lease_owned_by_this_process", …, raising=False)`）。**建议批次 1 的 M1 测试用 raising=False**，把 M2 的函数当可选依赖。

## 4. allowlist / denylist

**allowlist（总）**：`src/mnemoseed_local/config.py`、`src/mnemoseed_local/configwrite/service.py`、`src/mnemoseed_local/storage/drivers/lancedb_embedded.py`、`src/mnemoseed_local/daemon/maintenance.py`（新）、`src/mnemoseed_local/daemon/app.py`、`src/mnemoseed_local/daemon_state.py`（只新增租约的 4 个函数）、`src/mnemoseed_local/cli.py`、`src/mnemoseed_local/eval/fragment_maintenance.py`（新）、**`src/mnemoseed_local/eval/realcorpus_recall/isolation.py`（仅 `daemon_env` 的 +1 行）**、6 个新测试文件、`eval/` **新**报告、`docs/zh` 的**新增**配置参考段。

**denylist（硬）**：
- **不改 `daemon/memory.py`**（B-2 的修法落在 `app.py` 与驱动里）。
- 不改 `decay/reinforce.py`、`decay/sweeper.py`、`capture/*`、`retrieve/*`（含 `readview.py`/`assemble.py`）、`storage/ports.py`、`schema/*`。
- 不改 `tests/contract/*`（不动端口、不加 `Capability` 成员）。
- 不改 `eval/realcorpus_recall/` 的**其它任何文件**（只准 `isolation.py` 的 `daemon_env` 一行）。
- 不改冻结面：`docs/zh/design/450-*`、`451-*`、`452-*`、`460-*`、`470-*`、`.mnemoseeding/works/design-addenda-20261202/*`、`docs/zh/eval/realcorpus-recall/*` 的字节。
- 不写 `~/.mnemoseed-local`、不写 `eval/corpus-baseline-home`（**连打开都不行**）、不写 `GOLDEN_HOME`、不绑 7788/4096。
- 不新增依赖、不改 `pyproject.toml` 的 `lancedb` 版本、不引入 pylance。
- 不新增迁移版本、不新增 schema 列、不新增 `ErrorSignalType` 成员、不新增 `Capability` 成员。
- 不 commit 到 main（issue → branch → PR → merge）。

## 5. stop 规则（**真的会停**）

| 片 | STOP 条件 | 为什么停 |
|---|---|---|
| P1 | 新键无法在不改既有字节的前提下热生效（需要重启） | 配置面选错位置 ⇒ 回设计 |
| P1 | 为了让 `tick_s` 通过校验而必须引入跨机器常数（`0.074`） | 说明校验被写成「一台机器的定律」⇒ 回设计（主设计 §7.6 已把它降为日志） |
| P1 | `tick_s = 5.0 + hard_fragments = 8` 被校验拒绝 | 默认配置与脚本场景互斥 ⇒ 校验写错了（这是 v2 的 I-4，必须在 boot 期就能 boot） |
| M1 | **B-1b 红**（重试后仍抛 `ValueError`，或读返回的集合不再单一版本一致） | 读者契约不成立 ⇒ 停，先修 `snapshot_read`/排他，再谈清理 |
| M1 | **B-2 红**（压 + 清之后 `_versions` 仍每 cycle 增长） | 清理参数无法在 0.36 表达回收 ⇒ 回设计（OD-4/OD-8 重裁） |
| M1 | **B-4 红**（派生摘要显示压缩改动了行内容） | 引擎「不改行」的假设不成立 ⇒ 停，回设计 |
| M1 | **B-5 红**（外部数据集仍被压） | 路径拒绝失效 ⇒ 停（这是冻结面防线，不许降级为「小心点」） |
| M1 | **B-11 红**（重开后再一次 `maintain()` 不回收版本文件） | 「事后可重试」不成立 ⇒ 回设计（此时才需 marker/journal） |
| M1 | **租约做不出来**（`msvcrt`/`flock` 在该环境不可用） | 按主设计 §10.5 的**设计期兜底**：**把 retention 降到 `timedelta(days=3650)`（只压不清，选项 A）**，并把「磁盘不回收」如实呈报 owner；**不许**在无租约的情况下上 `timedelta(0)`。**注意（N-15）**：这是「原语做不出来」，与**运行期**的 `refused_lease`（= 零维护，不压也不清）是两件事 |
| M1 | B-10 的变异**不变红**且已尝试 3 次 | 按主设计 §11.4 降级**标签**为 UNKNOWN，把「并发写安全」列为 UNKNOWN 风险呈报 owner；**片仍 UNCLOSABLE**（不许仍称「有测试覆盖」，也不许收口） |
| M2 | **B-6 红**（lifespan 墙钟 > 11 s，或出现 `abandoned`，或 **(b′) 的 G4 时刻**不满足，或 (f) 第 6-9 步没有全部执行） | teardown 顺序/闸门失效 ⇒ 停，先修顺序再谈维护；若 G1-G4 都在而仍超预算 ⇒ 走 OD-7（压缩既有档）。**注意**：`memory.close` 段 < 1.5 s 这个断言是**恒真**的（被 `wait_for` 封顶），它不是 B-6 的判据（I-1） |
| M2 | **B-6b 红**（`off` 打印「still running」，或 `off` 墙钟 > `_OFF_POLL_TIMEOUT_S`，或 `off` 之后进程仍活 > 2 s） | 说明第 5 步又回到了「让进程 join worker」的形态（B-1）⇒ 停，先修第 5 步 |
| M1/M2 | **`READ_WINDOW_MAX_S` 在目标机器上实测 > 10 s**（B-12c 顺带产出），或 B-12d 的相邻 `done` 间隔 < `MIN_CYCLE_SPACING_S` | §6.4 的数值界在该机器上不成立 ⇒ 停：抬高 `MIN_CYCLE_SPACING_S = 2 × 实测 max + 2`，并重裁 `cooldown_s`/`hard_fragments` 的自洽（主设计 §7.6） |
| M1 | **B-1b② 观测到「读中途文件消失」的非 `ValueError` 形态**（任何类型） | 分页路径的保护假设不成立（主设计 §6.4 第 ③ 段）⇒ 停，回设计；**不许**用「加宽 except」绕过去 |
| M2 | **B-12d 红**（同一窗口内发生两次 prune） | 主设计 §6.4 的重试论证失去结构前提 ⇒ 停，先修排他 |
| M2 | 维护 tick 让 `/healthz` 的 p95 超 100 ms | 压实跑到事件循环上 ⇒ 停，改线程形态 |
| M2 | **B-7 的脚本序列未按 min/hard 触发**（v2 的「阈值 = 8 时线性增长」已改写，见 §7） | 触发机制无效 ⇒ 停，回设计 |
| M4 | 需要新增一个以上的 CLI verb 或改既有 verb 输出格式 | 公共面扩张超授权 ⇒ 停（OD 重裁） |
| M5 | 副本上 before 与 `…profile.md` 差 > 20 %（同调用形状） | 副本/环境不可比 ⇒ 停，先修测量 |
| M5 | 曲线显示「1 片与 1,000 片几乎一样慢」 | 碎片不是主因 ⇒ 停，回 #472 的证据面 |
| M5 | B-9 显示 `timedelta(0)` 单独回收 0 字节 | 默认策略 B 的 data 侧不成立 ⇒ 回设计（要么默认 C，要么接受 data 字节只由 `--reclaim` 回收）；**B-2(ii) 同时降级为记录** |
| M5 | 独立 oracle 与 `search()` 在同一副本、同一布局上就不一致 | 说明 oracle 口径错（或 `search` 有非确定性）⇒ 停，先修 oracle，**不许**把差异解释成噪声 |
| 任一片 | 出现任何对 `eval/corpus-baseline-home`（含打开）或 `~/.mnemoseed-local` 的写 | 隔离破防 ⇒ 停该批，报事故 |

## 6. 验收变异清单（41 个 = 40 个 bar 变异 + 1 个通则变异，每条对应主设计 §11 的 bar，全部要求「变了就红」）

| # | 变异 | 落在哪个 bar | 期望 |
|---|---|---|---|
| 1 | **B-1-k1**：传感器写成 `stats().fragment_stats.num_fragments`（0.36 运行期是 dict） | B-1 | `AttributeError` → RED |
| 2 | **B-1-k2**：`version_files()` 改用读 manifest 逐个计数 | B-1 / B-8 | p50 超 30 ms → RED |
| 3 | **B-1b-k1**：去掉 `snapshot_read` 的**重试**（回到 v2 的两步无锁） | B-1b | 确定性形状里 A 抛 `ValueError` → RED |
| 4 | **B-2-k1**：`maintain()` 退回 `optimize()` 默认参数 | B-2 | `_versions` 每 cycle +2 → RED |
| 5 | **B-3-k1**：`cleanup_older_than=timedelta(days=3650)` | B-3 | 版本数不降 → RED |
| 6 | **B-3-k2**：去掉 `checkout_latest()` | B-3 | `fragments().version` 停在旧值 → RED（**v2 的原写法会被 v3 的重试掩盖**，所以断言必须落在句柄版本上） |
| 7 | **B-4-k1**：用「删全表 + `_to_stamp→_to_row` 重插」实现维护 | B-4 | 计数列归零 → RED |
| 8 | **B-4-k2**：手列 15 列当摘要 + 往返里清空 `ingested_at` | B-4 | 手列版绿、派生版 RED（证明派生有必要） |
| 9 | **B-5-k1**：删掉 R1 路径拒绝 | B-5 | 外部数据集被压出 2 个新版本 → RED |
| 10 | **B-5b-k1**：删掉 R2 检查 | B-5b-i | 受保护 home 被压 → RED |
| 11 | **B-5b-k2**：删掉 `daemon_env` 的那一行（`PROTECTED_HOMES`） | B-5b-ii | 端到端 bar 的前置断言「env 含该键」失败 → RED（**这条证明生产者存在**） |
| 12 | **B-5c-k1**：删掉 `guard_lease()` | B-5c | 不持租约的调用也压 → RED |
| 13 | **B-5d-k1**：`refused_path` 只记 debug，不写 `last_result` | B-5d | 状态面 `last_result is None` → RED |
| 14 | **B-5d-k2**：拒绝的 WARN 改成每 tick 一条 | B-5d | WARN 计数 > 1 → RED |
| 15 | **B-6-k1**：置 stop 标志放到 `lane.stop()` 之后（v1 顺序） | B-6 | `abandoned ≥ 1` 且超 11 s → RED |
| 16 | **B-6-k2**：`maintain()` 用阻塞 `with self._write_lock:`（无 timeout） | B-6 | G2 不生效 → RED |
| 17 | **B-6-k3**：去掉 G3（排水侧有界 acquire） | B-6 | 排水被 wedged 成 `abandoned` → RED |
| 18 | **B-6-k4**：**去掉 G4**（`update_weights` 回到无超时取锁） | B-6 | (b′) 的 WARN 只在 20 s 后（或不来），且 (b) `memory_close_deferred ≥ 1` → RED（**B-2 的核心变异**；注意**不是**断言「`memory.close` 段 < 1.5 s」——那个断言被 `wait_for` 封顶、恒真，I-1） |
| 19 | **B-7-k1**：判据 `>=` 改 `>` | B-7 | `count == min` 那次压了 → RED |
| 20 | **B-7-k2**：让任一写**事件**（而非计数增加）刷新 `last_grow_at` | B-7 | ⑤ 里静默窗永远不满、硬顶前不触发 → RED |
| 21 | **B-7-k3**：`first_migration` 默认改 `auto` | B-7 | ⑥ 首迁移被自动压 → RED |
| 22 | **B-8-k1**：判据实现成 `search().limit(1)` 全扫 | B-8 | p50 > 50 ms → RED |
| 23 | **B-10-k1**：从 `maintain()` 去掉写锁 | B-10 | 行丢失 / `os error 5` → RED（不重现则按主设计 §11.4 降级**标签**，片仍 UNCLOSABLE） |
| 24 | **B-11-k1**：`already_compact` 改回 v2 的 `num_fragments <= 1` | B-11 | `maintain()` 直接返回 → `version_files` 停在 ≈4,003 → RED |
| 25 | **B-12a-k1**：before pass 放在压实之后 | B-12a | before ≈ after → 「≥500 ms」RED |
| 26 | **B-12b-k1**：`candidate_k` 改小（`top_k*4` → `top_k`） | B-12b | 与独立 oracle 不等 → RED |
| 27 | **B-12b-k2**：`hits.sort` 的 `reverse` 取反（`lancedb_embedded.py:376`） | B-12b | 与独立 oracle 不等 → RED |
| 28 | **B-12b-k3**：把 oracle 换成「再调一次 `search()`」 | B-12b | 变异 26/27 立刻**不再翻红** ⇒ 该 bar 自己变 RED（证明 oracle 必须独立，I-1） |
| 29 | **B-12d-k1**：循环与 verb 各用各的标记（去掉共享排他） | B-12d | 同一窗口内两次 prune → RED |
| 30 | **M-env**（通则）：从任一 S-syn bar 删掉 `setenv` 与那行 `assert` | 全部 S-syn bar | `refused_path` → RED（证明 §0-6 是承重规则，I-8） |
| 31 | **B-1b-k2**：重试里改用 `self._table.checkout_latest()`（v3 形态） | B-1b | ② 的句柄版本跳变 → RED（I-4 的 oracle） |
| 32 | **B-1c-k1**：第二次失败直接 re-raise 引擎的 `ValueError`（无 handler） | B-1c | 端点 **500** → RED |
| 33 | **B-1c-k2**：第二次失败 `return []` | B-1c | 端点 200 + 空集 → RED（静默数据错误） |
| 34 | **B-6-k5**：让第 5 步的 `TimeoutError` 逃出去（回到 v3 的无 try 形态） | B-6 | (f) 失败：`stores` 未关、租约未释放、`lane.stop()` 未执行 ⇒ `abandoned ≥ 1` → RED |
| 35 | **B-6-k6**：`begin_teardown()` 调在包装层/另一个实例上 | B-6 | 身份断言失败 → RED（N-12） |
| 36 | **B-6b-k2**：第 5 步换回 `asyncio.to_thread` | B-6b | 进程在 lifespan 后仍活 ≈27 s ⇒ `off` 打印「still running」→ RED |
| 37 | **B-6b-k3**：真实 daemon 里让第 5 步超时逃逸 | B-6b | `off` 报「still running」，且下一次 `on` 的 `lease_state==refused` → RED |
| 38 | **B-12d-k2**：间隔下限退回「只看 `cooldown_s`」（v3 形态） | B-12d | 最小配置下两条 prune 相距 < 20 s → RED |
| 39 | **B-12d-k3**：让 verb 绕过间隔下限 | B-12d | verb 的第二次 prune 落在 20 s 内 → RED |
| 40 | **B-5c-k2**：租约只在 lifespan 启动时取一次（不做周期重试） | B-5c-ii | A `off` 之后 B 在 2 个周期内仍 `refused` → RED（I-7） |

**已删除的变异（v2 有、v3 无）**：B-11-k1 的原版「`maintain()` 在返回前就内存记 done」（描述的是一条不存在的代码路径，永远翻不红）、A2-k1/k2/k3（M3 整片删除）、A9-k1（S0 不可执行）、A5-k3 的 1e-3 扰动（可能不重排）。**v4 删除的断言（不是变异）**：B-6 的「`memory.close` 段 < 1.5 s」（被 `wait_for` 封顶 ⇒ 恒真，换 (b′)）。

**统计（可对账）**：v3 的 18 个中，**14 个原样保留**、**1 个删除**（B-11-k1 原版）、**1 个替换**（B-3-k2 改为句柄版本断言）、**2 个修复**（B-12-k2/k3 需要独立 oracle 才有翻红能力）；另外 **13 个全新**（B-1-k2、B-1b-k1、B-5b-k1/k2、B-5c-k1、B-5d-k1/k2、B-6-k4、B-7-k3、B-11-k1 新版、B-12b-k3、B-12d-k1、M-env）= 30。**v4 的账**：v3 那张表里 **漏数了 B-6b 的那 1 个**（B-6b 有 1 个变异但没进表）⇒ v3 的真实基数是 **30 个 bar 变异**；v4 新增 **10 个**（31-40）⇒ **40 个 bar 变异 + 1 个通则变异 = 41**。任何一个不变红 ⇒ 该片不许收口，标签必须是 UNKNOWN（主设计 §11.4）。

## 7. 数字迁移表（本批**不许**宣称的与**允许**宣称的）

| 指标 | 改前 | 改后期望 | 状态 |
|---|---|---|---|
| route-shaped `search`（真实副本，压实后） | 732.5 ms（MEASURED） | ≤ 150 ms（实测 103.6） | 已测对照；B-12a 复核 |
| `_profile_chunk_count` | 677.2 ms（MEASURED） | ≤ 100 ms（实测 51.1） | 已测对照；B-12a 复核 |
| ranking（**同 build、两布局**） | top-200 逐字节相同（MEASURED） | 仍相同 | B-12b 复核 |
| ranking（**跨 build**） | 无捕获件 | **NOT-EXECUTED** | 不许用同 build 自比冒充（I-1） |
| 每 drain 的碎片增量 | **1.00**（MEASURED，三种 regime） | 不变（本批不改写路径） | B-1 |
| 每 recall 的强化碎片增量 | 0.00-0.02（MEASURED） | 不变；**非零**，最多少推迟一个 `quiet_s` | 引用 + B-7⑤（I-3） |
| 每次 `maintain()` 的版本成本 | **+2**（MEASURED） | +2；其它值 WARN | B-2/B-3（I-5/NIT-5） |
| 连跑 5 cycle 后的 `_versions` 文件数 | 默认参数：线性增长（MEASURED） | **不增长** | B-2(i)（无条件断言） |
| 连跑 5 cycle 后的 `data` 文件数 | 默认参数：+1/cycle（MEASURED） | `timedelta(0)` 单独：待 B-9；`+delete_unverified`：−4,000（MEASURED） | B-2(ii)（**条件于 B-9**） |
| 稳态 `maintain()` 墙钟 | `[未验证]`（上界 0.61 s，INFERRED） | `[未验证]` | M5 曲线 |
| **首次迁移墙钟** | 30.20 s（4,000 片合成表，单次）/ 61.9 s（真实语料，单次） | 同上（不承诺改善） | §15-OD-3 的决策输入 |
| **脚本化触发场景（v3 改写，替换 v2 的「阈值=8」）** | — | `min=8, quiet=0.2 s, tick=0.1 s`，脚本计数序列；`per_tick_growth_bound = 0.1/0.074 ≈ 1.4 片`，与 8 的自洽的（不是 v2 那种「要求 tick ≤ 0.59 s」的互斥） | B-7（I-4） |
| teardown 整段墙钟 | `[未验证]`（lifespan 预算 11 s，与 watchdog 击杀线重合） | **lifespan ≤ 11.0 s**（B-6）；**进程退出 ≈ +0 s**（B-6b）；G4 的判据是 **(b′) 的 WARN 时刻**，不是「`memory.close` 段 < 1.5 s」（后者被 `wait_for` 封顶、恒真） | B-6/B-6b（B-1、I-1、I-2） |
| 相邻两次 prune 的最小间隔 | 无约束（v3：硬顶路径不过 cooldown，5 s tick 可连压） | **≥ `MIN_CYCLE_SPACING_S = 20.0 s`**（`effective_spacing = max(cooldown_s, 20)`），与触发路径无关 | B-12d②（B-2） |
| 第二次 pin 失败的召回面 | 未定义（v3 留成 500 的通用体） | **`503 recall_snapshot_unavailable`** + `snapshot_pin_lost += 1`；数据不丢、下一轮正常 | B-1c（B-2） |
| 第二个守护进程的维护权 | v3：「永久」失去 | **只要 A 持着租约**就没有；A 退出后 B 在 ≤ 2 个周期内接管 | B-5c-ii（I-7） |
| `pruned_pin_retries` / `snapshot_pin_lost` | — | `pruned_pin_retries > 0` 是**正常**（证明竞态真实存在且被重试吸收）；`snapshot_pin_lost == 0` 是**契约**（> 0 说明 `READ_WINDOW_MAX_S` 被低估，必须抬高 `MIN_CYCLE_SPACING_S`） | B-1b / B-1c |
| 10x/100x 首次迁移代价 | `[未验证]` | **本批不许给数字** | 需更大副本，成本单列 |
| S0 B1/B2/B3 | 基线 | **NOT-EXECUTED**（`GOLDEN_HOME` 未创建） | 不许写「未变」 |

## 8. 被删除 / 被延后的片（理由与数字，便于对账）

| v1/v2 项 | 处置 | 理由（带实测） |
|---|---|---|
| **M3 强化写时间合并** + A2/A6 两条 bar | **删除** | ①强化 100 commits 净 **−1** 片（`report.md:58`），压缩后 100 commits **+1** 片（`:75`）⇒ 合并省 0 碎片；②强化真正贵的延迟已被**压实**治好（2.24 s → 0.10 s/recall）；③真正贵的字节（336 MB/1,000 事件）由**清理**随版本回收（主设计 §4.3/§9.3）；④实现它必须在 allowlist 外复制 `decay/reinforce.py:105-149` 的回弹数学 |
| 跨 session 合批（唯一剩下的写侧杠杆） | **延后为独立设计** | 需要把 `capture.drain` 的「计算—落盘—推进」拆开（`stamper.py:368-392`、`ingest_recovery.py:41-77`），改变耐久性证明的结构；见主设计 §5.2 与 OD-6 |
| A9（S0 oracle 重跑） | **NOT-EXECUTED** | `GOLDEN_HOME` 未创建（470 增补 §7），本批无权限创建；替代为 `scripts/gate.ps1` + 契约测试 |
| A3 的 pre-commit kill 窗口 | **UNKNOWN** | 4,000 片表上 commit < 0.5 s，四次 kill 全在 commit 之后（`report.md:308-312`）；需要 ≥200k 行表另开测量 |
| 跨 build 的排名保持 | **NOT-EXECUTED** | 需要批前 build 的捕获件；同 build 自比无信息（I-1） |
| v2 的「阈值=8 时碎片仍线性增长」stop 规则 | **改写** | 它与 v2 自己的 `tick_s` 不等式互斥（I-4）；改为「B-7 的脚本序列未按 min/hard 触发」 |
| 配置参考文档的「仅新增行」纪律（P1-W1.6） | 保留 | 与既有配置文档写法一致 |

## 9. 证据 / 置信度

- 证据（file:line）：主设计 §17 全表；本文件另加 `daemon/idle_flush.py:46-148`（循环模板）、`decay/sweeper.py:89-113,148-166,235`（配置热读 + `run_forever` 模板 + 写异常吞并）、`daemon/app.py:141-152,649-720,1244-1299,1354-1368`（停止预算 / `DrainLane` 的 failed 与 abandoned 语义 / teardown / router+middleware）、`daemon/memory.py:789-810,990-997,1005-1015`（强化线程、`close()`、`_flush_reinforcement`）、`daemon_state.py:41-48,53,72-95`（coordination lock 的释放时机与锁原语）、`cli.py:329-388,390-417,717`（`up` 的 ready_callback / `doctor` 的 build_stores）、`daemon/observability.py:94-144`（计数模板）、`cli.py:912-921`（CLI→端点模板）、`configwrite/service.py:683-689`（键注册模板）、`config.py:26-35,810-847,944-1090`、`storage/ports.py:789-806`（`Capability` frozen list）、`tests/contract/method_mapping.py:1-32`（覆盖硬失败）、`tests/test_daemon.py:41-57,2056`（进程内 lifespan 与 env 先例）、`tests/test_lancedb_embedded.py:43-44`（不钉 home 的写法 = I-8 的现场）、`eval/realcorpus_recall/isolation.py:53-56,109-122,125-132`（`daemon_env` = R2 生产者、`pin_home_in_config`、`resolve_home_from_env`）、`site-packages/lancedb/table.py:1766-1810,6072-6110`（`optimize` docstring / 注解）。
- **v4 新增（本机只读复核，2026-12-02）**：`asyncio/runners.py::Runner.close` 与 `asyncio/base_events.py::shutdown_default_executor`（`THREAD_JOIN_TIMEOUT = 300`）；`uvicorn 0.52.3 Server.run → asyncio.run`；`util/daemon_executor.py:1-11,59-65,87-118`；`retrieve/hybrid.py:76,178-188`；`daemon/memory.py:2757-2761`（`reinforce` 吞异常返回 ok）；`dream/snapshot.py:327-341,363-379`；`dream/trigger.py:352-359`；`cli.py:420-423,531`（`_OFF_POLL_TIMEOUT_S = 15.0`）；`daemon_state.py:72-95`（OS 锁随进程释放）。
- `[未验证]`：`min_fragments`/`hard_fragments`/`quiet_s`/`cooldown_s`/`first_migration_fragments` 的取值、稳态墙钟、`timedelta(0)` 单独是否回收 data 字节、`already_compact` 的 `version_files` 阈值、磁盘峰值倍数、pre-commit kill 窗口、10x-100x 首次迁移代价、`FRAGMENT_INTERVAL_S` 在目标机器上的值。
- 置信度：**高**（文件面互斥、写序红线、锁纪律、teardown 顺序与常量、碎片来源、`snapshot_read` 的两步 pin 与无 handler 的调用点）；**中**（依赖顺序、稳态代价上界、`reclaim_data` 的默认值、`version_files` 阈值）；**低**（一切标 `[未验证]` 的数字）。

*完。本文为 PROPOSAL（DESIGN ONLY / 无门权），只写设计文本：未改产品源码/测试/配置、未改既有与冻结文档、未写 `~/.mnemoseed-local`、未绑端口、未运行 daemon、未建临时表、未 commit/push、未写 `eval/corpus-baseline-home`。*
