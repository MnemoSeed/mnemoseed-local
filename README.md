# MnemoSeed Local

**Give your coding agents memory that carries across sessions.**

MnemoSeed Local is the free, open-source community edition of
[MnemoSeed](https://mnemoseed.tech), released under the [MIT license](LICENSE).
It gives developers a way to try MnemoSeed's memory workflow today: capture
what happened in a coding session, recall relevant context when work resumes,
and inspect stored memory in the web console.

### What you can use today

- **Resume work with context.** Connected coding agents can capture sessions
  and recall relevant decisions, preferences, and past work in later sessions.
  You can also explicitly save or pin information and inspect where a recalled
  item came from.
- **Connect the tools you use.** Start with OpenCode, Claude Code, ZCode, or
  Codex CLI. Claude Desktop can use memory tools through MCP without
  automatic hook capture. See the [host table](#supported-hosts) for setup
  and compatibility.
- **Choose whether to consolidate memory.** Capture and recall do not need a
  chat-model provider. The optional dream pass extracts structured facts
  after you configure a model.

This edition runs on one machine for one user, with no MnemoSeed account
required. MnemoSeed's broader goal is to carry useful agent memory across
sessions, tools, and environments. A separate hosted MnemoSeed service is
planned; this repository does not include that service or multi-device sync.
Follow [mnemoseed.tech](https://mnemoseed.tech) for the product direction.

[Complete guide](docs/guide.md) · [中文文档](docs/zh/README.md) ·
[Report an issue](https://github.com/MnemoSeed/mnemoseed-local/issues)

## Install

The current install route is a source checkout. The package is not yet published
on PyPI, so the package-index installers are currently unavailable.

Prepare [Git](https://git-scm.com/downloads),
[uv](https://docs.astral.sh/uv/getting-started/installation/), and Python 3.14 or
newer (uv can provision Python). Then run:

```sh
git clone https://github.com/MnemoSeed/mnemoseed-local.git
cd mnemoseed-local
uv tool install --python 3.14 --force --with zstandard .
mnemoseed-local init --mode capture-recall
mnemoseed-local doctor
```

For a local path, the working form for the optional Codex reader extra is
`uv tool install --with zstandard .`; the `[codex]` extra cannot be requested
with `uv tool install --from <path> "mnemoseed-local[codex]"`, which uv rejects.
Without that extra, `host install --host codex_cli` refuses and `host status`
reports `not-installed (missing extra)`.

Capture uses a local embedding model whose assets may need an initial download;
resolve readiness failures reported by `doctor`.

Start `mnemoseed-local up` in a separate terminal, then follow the
[host setup and verification steps](docs/guide.md#host-setup). Installation alone
does not connect your coding agent or configure startup at login.

This setup keeps automatic dream off. Capture and recall work out of the box;
nothing installs, waits for, or pulls Ollama by default. Dreaming stays off
until you bind a model through the console provider catalog — an
OpenAI-compatible preset (OpenAI, Anthropic, Google Gemini, DeepSeek, Moonshot
Kimi, xAI Grok, OpenRouter, NVIDIA NIM), a custom endpoint, or a locally
detected Ollama. See [dream model setup](docs/guide.md#dream-model-setup).
The installers offer `--install-ollama` / `-InstallOllama` for the bundled
Ollama convenience; hardware requirements depend on the bound model.

## Supported hosts

| Host | Setup |
| --- | --- |
| OpenCode 2.x | [Plugin setup](docs/guide.md#opencode); OpenCode 1.x is not supported |
| Claude Code | [Hook setup](docs/guide.md#claude-code) |
| ZCode | [Host setup](docs/guide.md#zcode) |
| Codex CLI | [Host setup and trust review](docs/guide.md#codex-cli) |
| Claude Desktop | [MCP entry and paste-ready instructions](docs/guide.md#surfaces-without-a-capture-hook) |

Connect only the hosts you choose with the [host commands](docs/guide.md#host-setup).
Host coverage varies by platform. Codex Desktop app-server mode is unverified.

## Import historical sessions

Backfill sessions that predate hook capture with
`mnemoseed-local import --host codex_cli`,
`mnemoseed-local import --host claude_code`,
`mnemoseed-local import --host opencode`, or
`mnemoseed-local import --host zcode` (options: `--source`, `--profile`,
`--limit`, `--dry-run`, `--json`, `--yes`). Progress goes to stderr and the
reconciled report to stdout; `--dry-run` counts turns without sending anything.

The importer resumes from `~/.mnemoseed-local/import-ledger-<host>.json`. A
rollout is recorded only after its settle succeeds, so an interrupted run is
safe to repeat and picks up after the last settled ordinal.

Historical turns are stored **verbatim**: Codex records can contain plaintext
secrets and injected host scaffolding, and import performs no redaction.
Import does not add score-pool credit and therefore does not trigger dreams;
run `mnemoseed-local dream once` yourself if you want consolidation.
See the [import guide](docs/guide.md#import-historical-sessions).

## Storage migration

`mnemoseed-local migrate` rebuilds the chunk table without the five score
columns it no longer needs: their current values already live in `scores.db`.
It is a maintenance verb and a one-way one.

1. `mnemoseed-local off` — the migration refuses to run while the service is on,
   and holds the start/stop transition lock for the whole rebuild. It exits 0
   once the service is off, including a home that carries no daemon record at
   all: the disabled marker is what the next step needs, so "nothing is
   recorded as running here" is the state reached, not a failed switch. A
   record that does exist — a process that reads as gone, a record that cannot
   be parsed, one that does not answer the handshake — still exits non-zero,
   because nothing has ruled that daemon out.
2. `mnemoseed-local migrate --dry-run` — rows, target paths, and the disk the
   rebuild needs (a worst case of about three times the dataset).
3. `mnemoseed-local migrate` — copies the dataset and `scores.db` into
   `migration-snapshot/` beside them, verifies that every vector row has a score
   row, rebuilds the table in one transaction, and stamps the dataset with a new
   identity. If a snapshot already exists it refuses rather than overwrite it:
   pass `--replace-snapshot` to state that intent.

The daemon serves one read path: the exact scan, which ranks against
`scores.db`. It keeps those weights in process and re-reads them from `scores.db`
at most once a second, so a write another process makes is visible within one
second. A dataset that still carries the score columns must be migrated before
the daemon starts, because a boot cannot rank a half-copied store — and
`mnemoseed-local migrate` is what finishes that copy and then removes the
columns. Fresh homes need nothing: `[recall] path` defaults to `split`, and the
direct scan that read its decay floor from a column no longer exists.
`scores.db` is intentionally left newer than the `migration-snapshot/` copy: it
is the current state, the snapshot is the bytes at the moment of the rebuild.

To roll back by hand: stop the daemon, delete `chunks.lance`, and copy
`migration-snapshot/chunks.lance` back into its place.

## Storage maintenance

Ingest leaves the chunk table as many small fragments plus the tombstones of
deleted rows, and every scan pays for that shape. `mnemoseed-local maintain`
reports and rewrites it. Two permissions share the one verb:

- `mnemoseed-local maintain --status` prints the shape you would rewrite —
  fragments, retained versions, live bytes, tombstones, the last compaction and
  the last prune — and records it for `/healthz` (the `maintenance` block). It
  is a read: no daemon, no lock, and a home that has never written a chunk
  simply reports that there is no dataset. The tombstone count is the one number
  the automatic tick does not read (it costs a scan per deletion file), so it is
  carried from the last `--status` or the last real rewrite, and the snapshot
  records when it was counted. It is published with its scope: `live_deleted_rows`
  counts the deletion files whose fragment the served version still serves rows
  from, and `deleted_rows_all_files` counts every deletion file the directory
  holds — a rewrite orphans the files it came from without removing them, so the
  second is larger on any home that has ever been compacted without pruning, and
  both are printed when they differ.
- `mnemoseed-local maintain --compact` merges the fragments in place and keeps
  every version. It is **non-destructive**: a reader pinned to an older version
  still opens it, so the version depth a home accumulated stays. Its log names
  both sides of every pair it prints: the figures on the left are the dataset as
  found, the ones on the right are the same dataset after the rewrite, each read
  by the run itself.
- `mnemoseed-local maintain --prune` merges the fragments and reclaims the
  versions behind the latest one. It is **destructive**, so it shows the
  estimate first — the depth it holds and how many versions it could reclaim —
  and records `versions_before`, `versions_after`, `reclaimed_versions` and
  `pruned_at` afterwards, in `--status` and in the `/healthz` block. The latest
  version and every live row are never removed: a reader whose pinned version is
  reclaimed re-pins to the version the store serves now, and one that cannot
  re-pin answers `503` with `recall_snapshot_unavailable` instead of an empty
  result.

Both rewrites take the same gate: run `mnemoseed-local off` first. The verb
refuses while the memory service is on, while the daemon still answers
`/healthz`, and whenever it cannot rule a daemon out — including an endpoint
record it cannot read. It holds the start/stop transition lock for the whole
run, and the daemon clears that record only after its stores have closed, so a
record that is gone means the writer is gone too.

Automatic maintenance is **gated on the version budget**. A real home arrives
deeper than it (more than 256 retained versions), so a first run is the attended
verb's: until the depth is inside the budget the daemon does not rewrite
anything, it reports `maintenance_due_manual` in the `/healthz` block and in
`maintain --status`, and it keeps the shape it was given. A `--prune` is what
brings such a home inside the budget.

Once the depth is inside the budget, the daemon maintains the shape on its own:
a 60 s tick reads the cached shape and rewrites when the dataset is fragmented
(64 or more live fragments) and at most once every 15 minutes. Each cycle prunes
as it compacts, so the depth it spent is reclaimed and the gate stays reachable
— and the ~20 s floor between cycles is longer than a recall read window, so a
cycle never lands inside a read that is already open. The rewrite runs on a
thread the loop owns — never on boot, never on a request — and the tick never
waits for the writer. A dataset that grows past 2 GiB live is a manual, attended
run again, on the same line.

## Documentation and support

- [Complete guide](docs/guide.md): setup, memory behavior, configuration, and troubleshooting.
- [Uninstall and data removal options](docs/guide.md#uninstall).
- [Memory Atlas verification](features/atlas.md).
- [Chinese documentation](docs/zh/README.md).
- [Report an issue](https://github.com/MnemoSeed/mnemoseed-local/issues).
- [Contact](mailto:hello@mnemoseed.tech) · [Website](https://mnemoseed.tech).

## What it does NOT do yet

Memory is stored in plaintext; there is no encryption-at-rest guarantee.
Dreaming runs only after you bind a model: a locally detected Ollama or a
remote provider endpoint can be configured, and a remote endpoint receives
the data sent to it. Experience learning remains unfinished and off; dream
currently produces structured facts, not lessons learned from mistakes. Login
autostart, when registered, does not recover the daemon after a crash. See the
[daemon lifecycle](docs/guide.md#daemon-lifecycle) for platform details.

For recent work on recall quality and latency, and for the distinction between
implemented behavior and design proposals, see the [current status](docs/guide.md#status).

## Sponsor MnemoSeed

Help support continued development through [GitHub Sponsors](https://github.com/sponsors/MnemoSeed).

## License

[MIT](LICENSE).

<details>
<summary>Technical reference and previous README links</summary>

## Status

See the [current capabilities and limits](docs/guide.md#status).

## Feature verification

See [feature verification](docs/guide.md#feature-verification).

### Claude Code

See [Claude Code setup](docs/guide.md#claude-code).

## Uninstall

See [adapter removal, data retention, and package removal](docs/guide.md#uninstall).

## MCP gateway

See [MCP tools and connection details](docs/guide.md#mcp-gateway).

## Agent skill

See the [optional agent skill](docs/guide.md#agent-skill).

## Daemon credential

See the [credential boundary and threat model](docs/guide.md#daemon-credential).

## Daemon lifecycle

See [startup, shutdown, and recovery](docs/guide.md#daemon-lifecycle).

## Development

See the [development checks](docs/guide.md#development).

## Evaluation (maintainers)

See the [evaluation harness](docs/guide.md#evaluation-maintainers).

</details>
