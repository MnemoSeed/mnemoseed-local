# Evidence/instrument hygiene — design v2 (issues #471, #473)

Status: FROZEN. v2 returned CLOSABLE (confidence high); v2.1 applies its three
non-blocking corrections (IMPORTANT-9 fifth `daemon.log` literal, IMPORTANT-10 one
wrong oracle cell, NIT-5 promote `_COORDINATION_NAME`, and the `recall_coverage`
comment/evidence for IMPORTANT-6).
Scope: two slices only. S3 of #473 (one embedder identity) is explicitly out of this batch.

## Problem

Two instruments in the evidence path do not describe what they actually do.

1. **#471** — `tests/test_prd409_gaps.py:36-37` returns early when `node` is absent.
   pytest counts a bare `return` as a pass, so a probe named as evidence is reported
   as satisfied while never running.
2. **#473** — `corpus_latency_profile._clean_boot_artifacts` defaults to six names
   including `secrets` and `eval`, both declared directory artifacts, so the default
   call removes a credential directory (`src/mnemoseed_local/secrets/store.py:35,95`;
   mode 0700 is applied on POSIX only, `:124-130`, Windows relies on the profile ACL)
   and the product's accumulated eval reports (`src/mnemoseed_local/eval/report.py:93`
   returns `CONFIG_DIR / "eval"`, created by `write_report` at `:292`). It also names
   `daemon.err.log` and `daemon.out.log`, which nothing in the repository writes.
   Two source call sites use the default (`corpus_latency_profile.py:373`,
   `latency_drilldown.py:470`); `recall_coverage.py:918` passes an explicit safe list;
   two test call sites use the default (`tests/test_eval_recall_coverage.py:977,992`).
   The destructive default exists because `corpus_baseline._require_manifest_root`
   demands an exact entry set and rejects a daemon-booted copy.

## What "fixed" means

A daemon-booted corpus copy is *validated in place*, never "cleaned into validity":
the manifest check accepts the entries a boot produces, and no instrument deletes a
directory it did not itself create.

## S1 — #471: skip, not pass

`test_windows_pid_zero_probe_distinguishes_live_from_dead` skips with a named reason
when `node` is absent:

```python
if shutil.which("node") is None:
    pytest.skip("node toolchain unavailable on this machine")
```

Rationale for `skip` over `fail`: `node` is not a product dependency
(`docs/zh/prd/PRD-409-kernel-robustness.md:46-53,126` imposes none); it is the host
tool the S1 probe needs. Three sibling modules take this exact branch with this exact
message (`test_hook_ts_behavior.py:76`, `test_b1_provider_failure_isolation.py:232`,
`test_b2_standing_rule_hook.py:93`); a fourth (`test_hook_watermark_shards.py:89-90`)
uses a shorter variant that also requires `npx`. No `needs_node` marker is introduced:
a marker used by one module and not by its three siblings would create the same
"two notions of one guard" defect this batch is removing.
`tests/test_macos_install_paths.py:31` uses a marker because `sh` has no in-test siblings.

AC-S1: on a host without `node` the test is reported as skipped with that reason; on a
host with `node` it executes the probe and asserts live/dead/`ESRCH`.
Oracle: the test body is unchanged. A skip cannot be observed in-process, so S1's proof
is the gate output showing the test as skipped under a `PATH` without `node` (captured
in the PR) plus the unchanged green run with `node`.

## S2 — #473: one name source, a file-only cleaner, and a boot-tolerant manifest check

### S2.1 One definition of "transient boot file"

There is no importable product constant for `daemon.log` today: `daemon/app.py` uses the
literal at `:1057`, `:1080`, `:1092`, `:1093` and `:1106` (five sites), and defines
`_DAEMON_LOG_ARCHIVE_NAME` at `:127` (used again at `:1061`). A sixth writer opens the
same literal: the fire path's forensic dump in `daemon/watchdog.py:492` builds its path
as `CONFIG_DIR / "daemon.log"`. Importing `mnemoseed_local.daemon.app` is not acceptable
from an instrument — it builds the FastAPI app at import (`:1529`).

The product change (small, part of this slice):

- `src/mnemoseed_local/daemon_state.py` gains `DAEMON_LOG_NAME = "daemon.log"` and
  `DAEMON_LOG_ARCHIVE_NAME = "daemon.log.1"`. That module already owns
  `_COORDINATION_NAME = "daemon.coordination.lock"` (`:20`) and the names of the
  entries the daemon keeps in `CONFIG_DIR`, and it imports only `os`, `time`,
  `contextlib`, `pathlib`, `typing` — no app, no console enumeration, no side effects.
- `daemon_state._COORDINATION_NAME` is promoted to `COORDINATION_NAME` (one call site
  to update, `daemon_state.py:53`), so the three names instruments consume are public.
- `daemon/app.py` imports both log constants and replaces all five literals and its
  private archive constant.
- `daemon/watchdog.py:492` is the sixth writer: it imports `daemon_state` at module
  level and derives the forensic dump path from `DAEMON_LOG_NAME`, so the dump follows
  the same name.
- Instruments derive their default set from `daemon_state`:
  `(DAEMON_LOG_NAME, DAEMON_LOG_ARCHIVE_NAME, COORDINATION_NAME)`.
  `recall_coverage.py:164` builds its own two-name tuple from the same constants — it
  cleans only the two log files and never the coordination file — and its stale comment
  at `:162-163` ("only files the daemon writes there") is corrected to say exactly that.
- `daemon.err.log` and `daemon.out.log` are dropped: no writer exists (verified across
  `src/`, `tests/`, `scripts/`, `docs/`).

### S2.2 The cleaner may only remove named files

- Default `names` = the three transient files above, derived **at call time**
  (`names: Sequence[str] | None = None`; the body resolves the default), so the tuple
  is not frozen into a default argument at import.
- Default `directories` = empty. A directory is never removed unless a caller
  explicitly names it *and* declares it a directory; the existing guards
  (direct-child, declared-directory) stay exactly as they are.
- Consequence: the default call can no longer delete `secrets/` or `eval/`.
  `recall_coverage`'s explicit list keeps working unchanged.

### S2.3 The manifest check accepts a booted copy

`corpus_baseline._require_manifest_root` (`:413-424`) classifies three sets instead of
demanding equality:

- `expected` = `_EXPECTED_HOME_ENTRIES` (defined once at `bridge_sweep.py:70` at `4d5638f`,
  `:72` after this batch) — must all be present;
- `tolerated` = `{"config.toml", "endpoint.json", "secrets", "eval"} ∪ transient files`
  — written by a boot, may be present, never required. `endpoint.json` is a real case:
  `endpoint.py:22,71` defines it, `daemon/app.py:1231` writes it at boot, and `:1245`
  removes it only on a graceful teardown, so a copy taken after a crashed boot carries
  it;
- anything else is `unexpected` and still fails loudly.

Only the classification is shared with `bridge_sweep._require_manifest_root` (`:92-101` at
`4d5638f`; after this batch the shared `_require_manifest_entries` sits at `:101-109`),
whose entry logic is identical at `:96-97`; `corpus_baseline` additionally requires a
staged `models/bge-m3` cache (`:423-424`), which stays local to that function. The shared
helper therefore covers classification only, not the whole rule, and both call it.

### S2.4 Call sites

`corpus_latency_profile:373` and `latency_drilldown:470` keep calling the cleaner but
now remove only transient files; validation follows in place. No instrument is left with
a reason to delete `secrets/`, `eval/` or `endpoint.json`.

## Acceptance criteria

- AC-1: `_clean_boot_artifacts(home)` on a home containing `secrets/` (with a file
  inside), `eval/` (with a report), `daemon.log`, `config.toml` removes exactly
  `["daemon.log"]` and leaves both directories byte-identical.
- AC-2: `_require_manifest_root` passes on a **full booted corpus copy** — the five
  `_EXPECTED_HOME_ENTRIES` present, `models/bge-m3` staged, plus `config.toml`,
  `endpoint.json`, `secrets/`, `eval/`, `daemon.log` — and still raises on a foreign
  entry such as `notes.txt`.
- AC-3: the cleaner's default set is derived from `daemon_state` at call time
  (`_clean_boot_artifacts(home)` after patching `daemon_state.DAEMON_LOG_NAME` removes
  the patched name and not the literal), and no default name lacks a product writer.
- AC-4: `tests/test_prd409_gaps.py` cannot report a pass without running the probe
  (skip branch with named reason).

## Test oracles

| test | RED under pre-fix code | RED under this mutation |
|---|---|---|
| default cleaner leaves `secrets/` intact (AC-1) | yes — `secrets` is a declared directory today, so it is removed | default set re-includes a directory |
| default cleaner leaves `eval/` intact (AC-1) | yes — same | same |
| manifest check accepts a booted copy (AC-2) | yes — exact equality raises | tolerated set shrinks back to `config.toml` |
| manifest check still rejects `notes.txt` (AC-2) | no (guard exists) | a checker that tolerates everything |
| default set follows `daemon_state` at call time (AC-3) | yes — literals, no derivation | re-typing a literal instead of importing |
| no default name lacks a product writer (AC-3) | yes — the pre-fix default carries `daemon.err.log`, which has no writer | re-adding `daemon.err.log` by hand |
| cleaner refuses an undeclared directory named `daemon.log` (guard retained) | no (guard exists) | dropping the directory guard |

## Out of scope

**#473 S3 (one embedder identity).** `realcorpus_recall.manifest._embedder_version`
content-hashes the whole `models/` tree (~2 GB for a staged bge-m3 cache), while
instruments hash three artifacts. Unifying them changes the identity string that the
frozen manifest pins record (#460 chain; F-6 re-pin already open with the owner), so it
needs an owner decision on which value is authoritative and whether the pin is re-cut.

Landing rule for this batch: the PR references #473 partially and **must not** say
`Closes #473`; #471 is closed by this PR. #473 closes when S3 is either landed after the
owner decision or split into its own issue.

## Risks

- Tolerating `secrets`/`eval`/`endpoint.json` weakens the "unmodified copy" claim.
  Mitigation: the tolerated set is closed and each entry is justified above; every other
  extra entry still fails. The manifest already tolerates `config.toml` for the same
  reason. Store integrity lives in `chunks.lance`/`meta.db`/`graph.db`/`isolated.db`/
  `models`, none of which the tolerated entries touch.
- Sharing the classifier loosens the *sweep* instrument: at `4d5638f` its manifest check
  refused every entry outside the store set plus `config.toml`, and no test pinned that
  strictness (the first tests over it land in this batch, pinning the closed tolerated set
  and the missing-entry half). The loosened rule is new behaviour, recorded here rather
  than assumed.
- `daemon/app.py` is a large module; the edit is constant substitution only, and the
  existing rotation tests (`tests/test_daemon_watchdog.py:763-887`) use literals and stay
  green.
- Tests asserting the old exact entry set must be updated in the same slice; grep for
  `_BOOT_ARTIFACTS`, `_require_manifest_root`, `_EXPECTED_HOME_ENTRIES`.

## 增量注记（delta note）

> 状态：本设计保持冻结（frozen）；以下为后续增量说明，不改写上文。

- 共享的 legacy eval home 清单守卫（`bridge_sweep._require_manifest_entries`，由 corpus/sweep/coverage 及经 corpus_baseline 调用同一守卫的 `corpus_latency_profile`、`latency_drilldown` 使用）现在按目录类型容忍迁移后 home 根目录保留的真实 `migration-snapshot/`（名称取自产品常量 `storage.migrate.SNAPSHOT_DIR_NAME`）：仅当它是目录时接受；同名普通文件与 `migration-snapshot.bak`、`migration-snapshot-wal`、`migration-snapshot.tmp` 等近似名仍判为 `unexpected`。
- 同一守卫容忍 `scores.db` 以及 `meta.db`、`graph.db`、`isolated.db`、`scores.db` 的 SQLite sidecar 文件（`-wal`、`-shm`、`-journal`）；容忍集合保持封闭。
- 上文行号钉死为 `4d5638f` 或本批时的历史坐标；后续变更以当前源码与测试为准。
