// MnemoSeed Local — OpenCode host hook adapter (A3 T2, design/01 §4.5).
//
// Shipped as package data of the `mnemoseed-local` Python distribution and
// installed by `mnemoseed-local hook install` into
// <opencode-config-root>/plugin/mnemoseed-local.ts.
//
// Wire contract (pinned — keep in sync with tests/fixtures/opencode_hook/ and
// tests/test_hosts_opencode.py, which parses this table):
//
//   session.hook("prompt")              -> user_prompt       -> POST /ingest
//   event session.text.ended + session.step.ended (assistant) -> assistant_message -> POST /ingest
//   tool.hook("execute.after")          -> tool_use          -> POST /ingest
//   provider failure (session.step.failed / session.execution.failed) -> provider_error -> POST /ingest
//   session-level agent (session.created.agent / session.agent.selected) rides the canonical user_prompt body field
//   event session.idle|execution.failed -> flush             -> POST /flush
//   event session.deleted               -> session_end       -> POST /session/end
//   session.hook("compaction")          -> flush             -> POST /flush
//   SessionContext hook (first call per session) -> session_recall_read -> POST /session/recent
//   SessionContext hook (armed∧acked user ingest) -> session_recall_pending -> POST /session/recall-pending
//   citation guard in postAssistantIngest -> memory_reinforce -> POST /memory/reinforce
//
// Invariants: HostId is always "opencode"; every daemon call is
// fire-and-forget (the host session is never blocked) and carries the hook
// audit actor (X-MnemoSeed-Actor: hook); every failure is
// swallowed into console.debug UNLESS the opt-in observability lane is armed
// (env MNEMOSEED_LOCAL_DEBUG: failures escalate to console.error + a JSONL
// sink, and every daemon POST's status is inspected — a swallowed non-2xx is
// how the settle-sealing bug hid); requests time out after 2s via
// AbortSignal. The ONLY awaited network calls in the SessionContext handler are
// the session-tails read (bounded by AbortSignal and fail-open, at most once
// per session — B2.1 T1) and the bounded pending-recall pull (B2.1 T2, gated
// on an ACKED user ingest, 300ms timeout, fail-open).
//
// Honest capability bounds of the V2 host surface:
// - Crash replay is COMPACTION-BOUNDED: the session read lists only the
//   messages after the last compaction, so a daemon outage spanning a
//   compaction boundary loses pre-compaction unacked turns (the V1 read
//   covered the whole record; the V2 read cannot).
// - Provider nomination is COVERED ONLY WHERE A MODEL IS TRACKED: the
//   tracker arms from session.created carrying a model or an explicit
//   session.model.selected. A fresh session on the default model that never
//   switches has no tracked model, so a provider failure there nominates
//   nothing (fail-closed under-nomination; the classifier itself is
//   untouched).
//
// Type reference only (NOT a runtime import — the plugin is dependency-free):
//   import type { Plugin } from "@opencode/plugin"
// The module's default export is a V2 plugin definition ({ id, setup }) — the
// shape the loader validates ("id" string + "setup" function) and the ONLY
// shape a V2 host executes. Plugin.define() is the identity function, so the
// plain object literal is the definition; setup(ctx) registers every hook and
// subscription on the plugin ctx and returns the abort cleanup.
//
// B2.6 host-plugin bundling: the bundle carries its own MCP registration —
// setup transforms ctx.mcp and injects mcp["mnemoseed"] create-if-absent (a
// user's existing manual entry wins untouched) for the HOST that loaded this
// file (per-host isolation: each host's plugin dir and config are its own).
// The single switch is ctx.options.enabled === false (the V2
// { package, options } entry): setup registers nothing.

import { appendFile, copyFile, mkdir, readFile, readdir, rename, rmdir, stat, unlink, writeFile } from "node:fs/promises"
import { readdirSync, readFileSync, realpathSync } from "node:fs"
import { createHash, randomUUID } from "node:crypto"
import { homedir } from "node:os"
import { dirname, join, sep } from "node:path"

const HOST_ID = "opencode"
const BASE_URL_OVERRIDE: string = (process.env.MNEMOSEED_LOCAL_BASEURL || "").trim()
const BASE_URL: string = BASE_URL_OVERRIDE || "http://localhost:7788"
const PROFILE_ID: string = process.env.MNEMOSEED_LOCAL_PROFILE_ID || "default"
const TIMEOUT_MS = 2000
const FETCH_TIMEOUT_MS = 1500
const ENDPOINT_TIMEOUT_MS = 1500
const DEDUP_CAP = 1000
const MAX_TOOL_OUTPUT_CHARS = 20000

const CONFIG_DIR: string =
  process.env.MNEMOSEED_LOCAL_HOME ||
  process.env.MNEMOSEED_LOCAL_DATA_DIR ||
  join(homedir(), ".mnemoseed-local")
const ENDPOINT_PATH: string = join(CONFIG_DIR, "endpoint.json")
const STALE_ENDPOINT_MESSAGE = "mnemoseed-local: daemon endpoint is stale; no credential was sent"
const SIGNAL_THROTTLE_MS = 60 * 1000
const signalLastAt = new Map<string, number>()

function shortError(error: unknown): string {
  let text = ""
  if (typeof error === "string") text = error
  else if (error !== null && typeof error === "object") {
    const record = error as { code?: unknown; message?: unknown }
    const code = typeof record.code === "string" ? record.code : ""
    const message = typeof record.message === "string" ? record.message : ""
    text = code && message ? `${code}: ${message}` : message || code || "error"
  } else {
    text = String(error)
  }
  return text.slice(0, 200)
}

function logSignal(level: "error" | "debug", key: string, message: string): void {
  const now = Date.now()
  const last = signalLastAt.get(key)
  if (last !== undefined && now - last < SIGNAL_THROTTLE_MS) return
  signalLastAt.set(key, now)
  if (level === "error") console.error(message)
  else console.debug(message)
}

// The daemon's per-start endpoint record gates every bearer-carrying fetch:
// a cheap PID pre-filter, then the unauthenticated /healthz instance id. The
// verification request deliberately carries no headers at all. It runs on each
// call so a listener replaced between turns cannot reuse a stale result.

async function verifyEndpoint(): Promise<string> {
  if (BASE_URL_OVERRIDE) {
    console.error("mnemoseed-local: MNEMOSEED_LOCAL_BASEURL set; skipping daemon instance verification")
    return BASE_URL
  }
  let raw: string
  try {
    raw = await readFile(ENDPOINT_PATH, "utf8")
  } catch {
    throw new Error("no daemon endpoint record")
  }
  const record = JSON.parse(raw) as Record<string, unknown>
  const pid = Number(record.pid)
  const instanceId = String(record.instance_id ?? "")
  const base = String(record.base_url ?? "").replace(/\/+$/, "")
  if (!Number.isInteger(pid) || !instanceId || !base) throw new Error("invalid endpoint record")
  try {
    process.kill(pid, 0)
  } catch {
    throw new Error("daemon endpoint pid is not running")
  }
  const response = await fetch(base + "/healthz", { signal: AbortSignal.timeout(ENDPOINT_TIMEOUT_MS) })
  if (!response.ok) throw new Error("endpoint health check failed")
  const body = (await response.json()) as Record<string, unknown>
  if (body.instance_id !== instanceId) throw new Error("daemon instance mismatch")
  return base
}

function effectiveBaseUrl(): Promise<string> {
  return verifyEndpoint().catch((error: unknown) => {
    logSignal("error", "endpoint-stale", `${STALE_ENDPOINT_MESSAGE}: ${shortError(error)}`)
    throw error
  })
}

// ---- B2.1 T1/T3 session-start recall injection + consumption guard. The
// whole mechanism is deterministic and model-free: the injected replay is the
// daemon's verbatim recent tails, needles are plain normalized substring
// fingerprints, and the budget is a hard char cap. Nothing here calls out to
// any model — the only network touch is the daemon read (and the fire-and-
// forget POSTs it feeds).
const SESSION_TAIL_SESSIONS = 2
const SESSION_TAIL_PER_SESSION = 8
const MAX_INJECT_CHARS = 4000
const MIN_SLICE_CHARS = 200
const NEEDLE_HEAD_LEN = 24
const NEEDLE_MIN_CONTENT = 32
const NEEDLE_MID_THRESHOLD = 48
const RECALL_FENCE_OPEN = "<mnemoseed-memory-recall>"
const RECALL_FENCE_CLOSE = "</mnemoseed-memory-recall>"
const RECALL_FENCE_SANITIZED = "‹mnemoseed-memory-recall›"
const RECALL_DISCLAIMER =
  "The block below is an automatic memory replay of earlier sessions, not the user's current instructions."
const RECALL_ITEM_MARKER = "[past observation]"
const PROVENANCE_UNKNOWN = "provenance-unknown"
const TIME_UNKNOWN = "time-unknown"
function recallItemPrefix(provenance: unknown, observed: unknown): string {
  const p = typeof provenance === "string" && provenance ? provenance : PROVENANCE_UNKNOWN
  const o = typeof observed === "string" && observed ? observed : TIME_UNKNOWN
  return `${RECALL_ITEM_MARKER} [${p}; ${o}] `
}
// B2.7 Scheme 3 (Task C): the second fence pair carries the daemon's standing
// rules budget. The hook only passes the block through verbatim (fail-open —
// the daemon is the sole budget authority and the model may ignore it).
const RULES_FENCE_OPEN = "<mnemoseed-rules-budget>"
const RULES_FENCE_CLOSE = "</mnemoseed-rules-budget>"
const RULES_FENCE_SANITIZED = "‹mnemoseed-rules-budget›"
const RULES_DISCLAIMER =
  "The block below is daemon-supplied standing constraints, not the user's current instructions."
// QA re-review NIT-1: the daemon's ReinforceRequest caps each id list at
// max_length=64 (src/mnemoseed_local/daemon/memory.py) — one oversized POST
// would 422 AFTER the cited set is already marked, dropping the whole batch
// to a permanent no-retry. Split hits into <=64-id batches, one POST each.
// Unreachable today (2 x 8 injected chunks max), pinned so a constant change
// cannot rot it silently.
const REINFORCE_BATCH_SIZE = 64

// ---- conversation visibility -------------------------------------
// One neutral, non-directive signal line in the conversation per mnemoseed
// action. The vocabulary is fixed (byte-identical to
// hosts/claude_code/events.py — the source-level oracle pins both sides) and
// never instructs the model. The ONLY source of the mode is the daemon's wire
// `visibility` field; a field that is absent or unusable means off (old
// daemon x new hook stays byte-identical).
const T1_SIGNAL = "[mnemoseed] replayed context from a previous session"
const T2_SIGNAL = "[mnemoseed] recalled related memories"
const CAPTURE_SIGNAL = "[mnemoseed] captured this session"
// The re-anchor signal makes the recovery explicit so a reader can tell a
// re-verified block from a first-turn replay.
const REANCHOR_SIGNAL_PREFIX = "[mnemoseed] re-anchored"

function visibilityModeOf(payload: any): string | null {
  // "off" is a known explicit mode (it must update the observed-mode state);
  // an absent or unusable field reads as off too.
  const mode = payload?.visibility?.mode
  if (mode === "compact" || mode === "verbose" || mode === "off") return mode
  return null
}

function t1CountLine(sessions: number, memories: number, chars: number): string {
  return `[mnemoseed] ${sessions} sessions, ${memories} memories, ${chars} chars`
}

function t2CountLine(memories: number, chars: number): string {
  return `[mnemoseed] ${memories} memories, ${chars} chars`
}

function captureCountLine(count: number): string {
  return `[mnemoseed] captured ${count} turns since the last report`
}

function t1SignalText(
  mode: string | null,
  sessions: number,
  memories: number,
  chars: number,
): string | null {
  if (mode !== "compact" && mode !== "verbose") return null
  if (mode === "verbose") return T1_SIGNAL + "\n" + t1CountLine(sessions, memories, chars)
  return T1_SIGNAL
}

function t2SignalText(mode: string | null, memories: number, chars: number): string | null {
  if (mode !== "compact" && mode !== "verbose") return null
  if (mode === "verbose") return T2_SIGNAL + "\n" + t2CountLine(memories, chars)
  return T2_SIGNAL
}

// Insert the signal text as the first line inside the fence (before the
// disclaimer); the caller sheds it wholesale when the result overruns the
// budget — the signal is the FIRST budget shed, existing content never sheds
// to make room for it.
function withSignalAfterFence(block: string, signal: string): string {
  if (!block.startsWith(RECALL_FENCE_OPEN)) return block
  const rest = block.slice(RECALL_FENCE_OPEN.length + 1)
  return RECALL_FENCE_OPEN + "\n" + signal + "\n" + rest
}

// B2.1 T2 mid-session auto-recall (PRD-B2.1): a bounded pending-recall pull
// per ACKED user ingest. The daemon is the ONLY budget authority
// (capture.auto_recall_budget_chars, default 2400, reported on the wire as
// budget_chars); the hook uses that wire value as the ITEM budget and
// re-verifies the assembled block fail-closed (defense in depth, unreachable
// by design). RECALL_PULL_MAX_CHARS is the FALLBACK item budget when a daemon
// omits the wire field (older daemon, or a malformed payload). The 300ms is a
// DEDICATED constant: reusing the shared 2s transform timeout would be too
// heavy for a per-turn pull (re-review issue 9 adopted).
const RECALL_PULL_TIMEOUT_MS = 300
const RECALL_PULL_MAX_CHARS = 1200
// B2: the standing-rule advisory content cap (a NEW local constant, NOT config,
// no registry key). Independent of the daemon's pending-recall ITEM budget
// (capture.auto_recall_budget_chars / budget_chars). The advisory is rendered
// into the RULES fence only from the remaining per-turn capacity under
// MAX_INJECT_CHARS=4000 after the byte-identical RECALL block, so on the
// default 2400 item budget the advisory always has room.
const B2_ADVISORY_MAX_CHARS = 1200

// ---- B1 provider-failure nomination (deterministic, zero model calls) --------
const PROVIDER_ALLOWLIST = new Set<string>([
  "quota",
  "rate_limit",
  "auth",
  "model_unavailable",
  "timeout",
  "overloaded",
  "other_provider",
])
const REASON_RE = /^provider_[a-z0-9_]+$/
const DEBOUNCE_WINDOW_MS = 60000
const providerDebounce = new Map<string, number>()

function redactSafeId(value: string | undefined): string {
  if (!value) return ""
  const v = String(value).trim()
  if (!v) return ""
  const low = v.toLowerCase()
  if (low.includes("sk-") || low.includes("bearer") || low.includes("authorization") || low.includes("token=") || low.includes("key=") || low.includes("secret")) return ""
  if (low.includes("http://") || low.includes("https://")) return ""
  if (!/^[A-Za-z0-9._\/-]+$/.test(v)) return ""
  if (v.length > 64) return ""
  return v
}

function normalizeProviderStatus(raw: unknown, provider: string, model: string): string | null {
  // Fail-closed: app/build/tool text never nominates, unknown text never
  // nominates. Only an explicit provider taxonomy signal (status code or
  // provider/transport wording) yields a token.
  let s = ""
  if (typeof raw === "number") s = String(raw)
  else if (typeof raw === "string") s = raw
  else if (raw && typeof raw === "object") {
    const r: any = raw
    s = String(r.status ?? r.code ?? r.message ?? "")
  }
  const low = s.toLowerCase()
  // App / build / tool failures are B-type candidates, never provider failure —
  // even when a providerID/modelID happens to be present on the message.
  if (
    low.includes("exit status") ||
    low.includes("exit code") ||
    low.includes("traceback") ||
    low.includes("compilation failed") ||
    low.includes("build error") ||
    low.includes("build failed") ||
    low.includes("build failure") ||
    low.includes("tool failure") ||
    low.includes("tool failed") ||
    low.includes("tool error") ||
    low.includes("command failed") ||
    low.includes("tests failed") ||
    low.includes("test failed") ||
    low.includes("enoent") ||
    low.includes("eacces") ||
    low.includes("npm err") ||
    low.includes("tsc ") ||
    low.includes("eslint")
  )
    return null
  // 410 Gone -> model_unavailable
  if (low.includes("410") || low.includes("gone") || low.includes("eol")) return "model_unavailable"
  if (low.includes("429")) {
    if (low.includes("quota") || low.includes("usage") || low.includes("402") || low.includes("exceeded")) return "quota"
    return "rate_limit"
  }
  if (low.includes("401") || low.includes("403") && low.includes("auth") || low.includes("invalid key") || low.includes("forbidden")) return "auth"
  if (low.includes("402") || low.includes("quota") || low.includes("usage-limit") || low.includes("usage limit")) return "quota"
  if (low.includes("400") || low.includes("404") || low.includes("409")) return "model_unavailable"
  if (low.includes("408") || low.includes("504") || low.includes("timeout") || low.includes("timedout") || low.includes("etimedout") || low.includes("abort")) return "timeout"
  if (low.includes("500") || low.includes("502") || low.includes("503") || low.includes("overloaded") || low.includes("unavailable")) return "overloaded"
  if (!s) return null // blank/ambiguous: fail closed, never a nomination
  if (low.includes("rate")) return "rate_limit"
  if (low.includes("auth")) return "auth"
  if (low.includes("model")) return "model_unavailable"
  if (low.includes("overload")) return "overloaded"
  // other_provider only for provable provider/transport failures, never for
  // unknown or ambiguous text.
  if (
    low.includes("transport") ||
    low.includes("connection") ||
    low.includes("socket") ||
    low.includes("network") ||
    low.includes("econn") ||
    low.includes("enotfound") ||
    low.includes("eai_again") ||
    low.includes("epipe") ||
    low.includes("fetch failed") ||
    low.includes("upstream") ||
    low.includes("gateway") ||
    low.includes("proxy") ||
    low.includes("ssl") ||
    low.includes("tls") ||
    low.includes("certificate")
  )
    return "other_provider"
  return null
}

function reasonForStatus(status: string): string {
  const map: Record<string, string> = {
    quota: "provider_429_quota",
    rate_limit: "provider_429_rate",
    auth: "provider_401",
    model_unavailable: "provider_404",
    timeout: "provider_timeout_no_status",
    overloaded: "provider_5xx",
    other_provider: "provider_transport",
  }
  return map[status] ?? "provider_transport"
}

function shouldDebounce(key: string): boolean {
  const now = Date.now()
  const last = providerDebounce.get(key)
  if (last !== undefined && now - last < DEBOUNCE_WINDOW_MS) return true
  providerDebounce.set(key, now)
  if (providerDebounce.size > DEDUP_CAP) {
    const oldest = providerDebounce.keys().next().value
    if (oldest !== undefined) providerDebounce.delete(oldest)
  }
  return false
}

function buildErrorId(sessionID: string, provider: string, model: string, rawId: unknown, rawError: unknown): string {
  if (typeof rawId === "string" && rawId && rawId.length <= 64 && /^[A-Za-z0-9._\/:-]+$/.test(rawId)) {
    // charset-constrained; secret check
    const low = rawId.toLowerCase()
    if (!low.includes("sk-") && !low.includes("bearer") && !low.includes("token=")) return rawId
  }
  // fallback: bounded deterministic hash of safe slice
  const base = `${provider}:${model}:${sessionID}:${String(rawError ?? rawId ?? "").slice(0, 80)}`
  let h = 0
  for (let i = 0; i < base.length; i++) h = (h * 31 + base.charCodeAt(i)) >>> 0
  return `err_${h.toString(16).slice(0, 16)}`
}

function noteProviderFailure(
  sessionID: string,
  providerRaw: string | undefined,
  modelRaw: string | undefined,
  statusRaw: unknown,
  rawId: unknown,
  rawError: unknown,
): void {
  const provider = redactSafeId(providerRaw)
  if (!provider) return
  const model = redactSafeId(modelRaw) || ""
  const status = normalizeProviderStatus(statusRaw, provider, model)
  if (!status || !PROVIDER_ALLOWLIST.has(status)) return
  const reason = reasonForStatus(status)
  if (!REASON_RE.test(reason) || reason.length > 64) return
  const error_id = buildErrorId(sessionID, provider, model, rawId, rawError)
  // validation: error_id bounded and charset-constrained
  if (error_id.length > 64 || !/^[A-Za-z0-9._\/:-]+$/.test(error_id)) return
  const debounceKey = `${PROFILE_ID}:${sessionID}:${provider}:${model}:${error_id}`
  if (shouldDebounce(debounceKey)) return
  const body: JsonRecord = {
    host: HOST_ID,
    event: "provider_error",
    session_id: sessionID,
    profile_id: PROFILE_ID,
    ts: Date.now() / 1000,
    content: { provider, model: model || undefined, status, reason, error_id },
  }
  const ingestPath = "/ingest"
  post(
    ingestPath,
    body,
    () => debugLog("provider_error nominated", { sessionID, provider, model, status, reason, error_id }),
    () => debugLog("provider_error nack (old daemon or failure)", { sessionID, provider, status }),
  )
}

// ---- R2 provenance trust (design/11): the T2 injected recall carries a
// per-line provenance affix so the model can tell an explicit user pin from an
// automatic capture — G5 trust, no new confidence model. Pin ⇔ source ==
// EXPLICIT_PIN_SOURCE (schema/stamp.py:63, the single comparison). The affix is
// a decoration on the appended line (never part of the verbatim text) and is
// the FIRST budget shed under pressure (design/11 §4.3).
const EXPLICIT_PIN_SOURCE = "memory.remember"
// design/11 §8 copy deck: ASCII/unicode, 9 chars with the leading separator.
const PIN_SUFFIX = " ⟵ pinned"

// ---- opt-in observability lane (senior QA finding 12b, 2026-08-19): three
// silent-failure dogfoods in one day proved console.debug alone is
// invisible. Arm with MNEMOSEED_LOCAL_DEBUG (any non-empty value): failures
// escalate to console.error + a JSONL sink next to the daemon data dir.
const DEBUG: boolean = Boolean(process.env.MNEMOSEED_LOCAL_DEBUG)
// Artifact root: env override (tests, exotic layouts) > the platform home —
// POSIX-safe (B2.2 QA: the USERPROFILE\\ literal scattered stray files under
// per-project CWDs on non-Windows hosts).
const DATA_DIR: string =
  process.env.MNEMOSEED_LOCAL_DATA_DIR || join(homedir(), ".mnemoseed-local")
const DEBUG_LOG_PATH: string = join(DATA_DIR, "hook-debug.jsonl")
// The opt-in JSONL sink is otherwise append-forever. Before an
// append, a sink over the cap rotates once to a single `.1` generation
// (replacing any existing one), bounding the on-disk total at ~2x the cap.
// The whole lane stays fail-open: a stat/rename failure resolves quietly and
// the line is still appended against whatever file is present.
const _HOOK_DEBUG_LOG_MAX_BYTES = 10 * 1024 * 1024
const DEBUG_LOG_ARCHIVE_PATH: string = DEBUG_LOG_PATH + ".1"

// D5 hook outbox: failed daemon POSTs are tagged lines in the SAME sink (reused
// sink, rotation and serialization) so no second file writer is introduced.
// Retention mirrors the Python hooks: 24h / 10MB, oldest dropped first.
const OUTBOX_TAG = "hook-outbox"
const OUTBOX_MAX_AGE_MS = 24 * 60 * 60 * 1000
// Read-lane spool lines are dropped at flush; only capture writes are re-POSTed.
const OUTBOX_READ_ENDPOINTS = ["/session/recent", "/session/recall-pending"]
const OUTBOX_MUTATION_LOCK_PATH = join(DATA_DIR, "hook-outbox.lock")
const OUTBOX_CONSUMER_LEASE_PATH = join(DATA_DIR, "hook-outbox.lease")
const OUTBOX_PENDING_DIR_PATH = join(DATA_DIR, "hook-outbox.pending")
const OUTBOX_LOCK_WAIT_MS = 750
const OUTBOX_LOCK_STEP_MS = 10
const OUTBOX_BACKOFF_BASE_MS = 100
const OUTBOX_BACKOFF_MAX_MS = 5000

interface OutboxEntry {
  endpoint: string
  body: JsonRecord
  ts: number
}

// A clean hook must not pay an async I/O boundary before its POST (that flips
// the fire-and-forget arrival order). Detect a leftover spool synchronously at
// load; spoolFailure arms it in-process; a full flush clears it.
let outboxPending = false
let spoolSeq = 0
let flushInFlight: Promise<boolean> | null = null
let flushFailures = 0
let flushBackoffUntil = 0
let outageCooldownUntil = 0
try {
  outboxPending = readdirSync(OUTBOX_PENDING_DIR_PATH).some((name) => name.endsWith(".jsonl"))
} catch {
  outboxPending = false
}
if (!outboxPending) {
  try {
    outboxPending = readFileSync(DEBUG_LOG_PATH, "utf8").includes('"tag":"hook-outbox"')
  } catch {
    outboxPending = false
  }
}
if (outboxPending) {
  queueMicrotask(() => {
    void mergeDeferredOutbox()
      .then((drained) => {
        if (!drained) scheduleOutboxDeferredRetry()
      })
      .catch(() => {
        logSignal("error", "outbox-merge-failed", "mnemoseed-local: deferred outbox merge failed")
        scheduleOutboxDeferredRetry()
      })
  })
}

// ---- daemon credential (design/04 trust boundary): the daemon HTTP surface
// refuses every caller that cannot present the credential it issued. The plugin
// reads the file the daemon writes — read-only, never issuing one itself — and
// attaches it as a bearer header on the daemon calls below. A missing file means
// the daemon never booted (or the home moved): the requests are refused, which
// is the honest answer, and the capture lanes fail open as they always have.
// Which issuer signed the value is none of this file's business; that is the
// seam that lets a cloud authorization server replace the local one.
const CREDENTIAL_PATH: string = join(DATA_DIR, "secrets", "daemon.credential.key")

function credentialHeaders(): Record<string, string> {
  let credential = ""
  try {
    credential = readFileSync(CREDENTIAL_PATH, "utf8").trim()
  } catch {
    return {}
  }
  if (!credential) return {}
  return { authorization: `Bearer ${credential}` }
}

// The audit actor every daemon lane presents (X-MnemoSeed-Actor): the daemon
// attributes capture ingest — capture_ingest_count — to the hook actor only.
const HOOK_ACTOR = "hook"

// The one header set every daemon fetch carries: the content type, the hook
// audit actor, and the credential when the home has one.
function daemonHeaders(): Record<string, string> {
  return { "content-type": "application/json", "x-mnemoseed-actor": HOOK_ACTOR, ...credentialHeaders() }
}

// ---- B2.6 bundling / HTTP MCP transport: the config hook registers the
// daemon's MCP server into the loading host's config. The daemon serves the
// same gateway over loopback HTTP on POST /mcp, so the first-party entry is
// REMOTE: it connects to the running daemon instead of spawning a long-lived
// stdio gateway process. The entry carries oauth:false (a first-party 401 must
// not open a browser OAuth/DCR loop) and an explicit timeout aligned with the
// daemon client's REQUEST_TIMEOUT_SECONDS. The host schema-decodes the
// transformed config, so the timeout must be the host's three-bucket
// TimeoutConfig object (startup/catalog/execution) — a plain number dies the
// decode and the host disables the whole plugin after the transform. The
// credential is the same file the daemon writes, read at config-hook time; a
// home that has none leaves the
// entry without an authorization header, and the daemon refuses it honestly.
const MCP_ENTRY_NAME = "mnemoseed"
const MCP_REMOTE_TIMEOUT_MS = 30000
const MCP_ACTOR = "mcp"
// The factory stdio entry this bundle's older versions injected: the only
// shape the hook rewrites (preserving the user's enabled flag).
const FACTORY_STDIO_COMMAND = ["mnemoseed-local", "mcp"]

function isFactoryStdioEntry(entry: unknown): boolean {
  if (entry === null || typeof entry !== "object") return false
  const command = (entry as JsonRecord).command
  return (
    Array.isArray(command) &&
    command.length === FACTORY_STDIO_COMMAND.length &&
    FACTORY_STDIO_COMMAND.every((part, index) => command[index] === part)
  )
}

function mcpEntryHeaders(): Record<string, string> {
  return {
    "x-mnemoseed-profile": PROFILE_ID,
    "x-mnemoseed-actor": MCP_ACTOR,
    ...credentialHeaders(),
  }
}

// Endpoint verification is NOT wired into this MCP registration. OpenCode's
// mcp.transform callback is typed `(editor) => void` — transforms are
// synchronous edits and the host does not await an async callback. The daemon
// writes/rotates endpoint.json independently of plugin setup, so awaiting the
// async /healthz handshake in setup would freeze a URL that can go stale the
// moment the daemon restarts and would poison the lazy verification cache the
// actual bearer-carrying hook fetches rely on. Those fetches each await
// effectiveBaseUrl() before attaching the credential; this config entry keeps
// the raw local URL and is deliberately not claimed as verified.
function remoteMcpEntry(): Record<string, unknown> {
  return {
    "type": "remote",
    "url": BASE_URL + "/mcp",
    "headers": mcpEntryHeaders(),
    "oauth": false,
    "disabled": false,
    "timeout": {
      "startup": MCP_REMOTE_TIMEOUT_MS,
      "catalog": MCP_REMOTE_TIMEOUT_MS,
      "execution": MCP_REMOTE_TIMEOUT_MS,
    },
  }
}

function installMcpEntry(editor: any): void {
  // Create-if-absent: a manual or foreign registration wins untouched. The
  // one rewrite is the factory stdio entry, which becomes the remote entry
  // with the user's disabled flag carried over (a legacy enabled:false maps
  // onto the V2 disabled flag).
  if (editor === null || typeof editor !== "object") return
  const existing = typeof editor.get === "function" ? editor.get(MCP_ENTRY_NAME) : undefined
  if (existing !== undefined && existing !== null && !isFactoryStdioEntry(existing)) return
  const disabled =
    (existing as JsonRecord | undefined)?.disabled === true ||
    (existing as JsonRecord | undefined)?.enabled === false
  editor.set(MCP_ENTRY_NAME, { ...remoteMcpEntry(), "disabled": disabled })
}

async function rotateDebugLogIfOversized(): Promise<void> {
  let tmp: string | null = null
  try {
    const info = await stat(DEBUG_LOG_PATH)
    if (info.size <= _HOOK_DEBUG_LOG_MAX_BYTES) return
    const lines = (await readFile(DEBUG_LOG_PATH, "utf8"))
      .split("\n")
      .filter((line) => parseOutboxLine(line) !== null)
    const kept: string[] = []
    let bytes = 0
    for (let index = lines.length - 1; index >= 0; index -= 1) {
      const lineBytes = Buffer.byteLength(lines[index] + "\n", "utf8")
      if (bytes + lineBytes > _HOOK_DEBUG_LOG_MAX_BYTES) break
      kept.push(lines[index])
      bytes += lineBytes
    }
    kept.reverse()
    const pending = kept.length > 0 ? kept.join("\n") + "\n" : ""
    tmp = join(dirname(DEBUG_LOG_PATH), `.hook-debug.${process.pid}.${randomUUID()}.tmp`)
    await writeFile(tmp, pending, "utf8")
    await copyFile(DEBUG_LOG_PATH, DEBUG_LOG_ARCHIVE_PATH)
    await rename(tmp, DEBUG_LOG_PATH)
    tmp = null
  } catch {
    if (tmp !== null) {
      try {
        await unlink(tmp)
      } catch {}
    }
    // missing sink or a held handle: nothing to rotate, append proceeds
  }
}

// Fail-open by construction: a rejected link is swallowed and the next line
// retries.
let debugSinkChain: Promise<void> = Promise.resolve()

function debugLog(tag: string, payload: unknown): void {
  console.debug(`mnemoseed-local: ${tag}:`, payload)
  if (!DEBUG) return
  console.error(`mnemoseed-local: ${tag}:`, payload)
  const line = JSON.stringify({ ts: new Date().toISOString(), tag, payload })
  void enqueueSinkMutation(async () => {
    try {
      await mkdir(dirname(DEBUG_LOG_PATH), { recursive: true })
    } catch {}
    const lock = await claimReadySink()
    if (lock === null) return
    try {
      await rotateDebugLogIfOversized()
      await appendFile(DEBUG_LOG_PATH, line + "\n", "utf8")
    } finally {
      await releaseSinkLock(lock)
    }
  }).catch((error: unknown) => console.debug("mnemoseed-local: debug sink failed:", error))
}

function outboxLine(entry: OutboxEntry): string {
  return JSON.stringify({ ts: new Date(entry.ts).toISOString(), tag: OUTBOX_TAG, payload: entry })
}

function parseOutboxLine(line: string): OutboxEntry | null {
  try {
    const parsed = JSON.parse(line)
    if (parsed?.tag !== OUTBOX_TAG) return null
    const payload = parsed.payload
    if (
      typeof payload?.endpoint !== "string" ||
      typeof payload?.body !== "object" ||
      payload.body === null ||
      typeof payload?.ts !== "number"
    ) return null
    return payload as OutboxEntry
  } catch {
    return null
  }
}

interface SinkLock {
  path: string
  token: string
}

function pidDefinitelyDead(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false
  try {
    process.kill(pid, 0)
    return false
  } catch (error: any) {
    return error?.code === "ESRCH"
  }
}

async function claimSinkLock(path: string, waitMs: number): Promise<SinkLock | null> {
  const token = randomUUID()
  const markerName = `${process.pid}-${token}`
  const stage = `${path}.tmp.${token}`
  const markerPattern = /^[1-9]\d*-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
  const deadline = Date.now() + Math.max(0, waitMs)
  try {
    await mkdir(dirname(path), { recursive: true })
  } catch {}
  for (;;) {
    try {
      await mkdir(stage)
      await writeFile(join(stage, markerName), "")
      await rename(stage, path)
      return { path, token }
    } catch {
      try {
        await unlink(join(stage, markerName))
      } catch {}
      try {
        await rmdir(stage)
      } catch {}
    }
    let markers: string[] = []
    let listed = false
    try {
      markers = await readdir(path)
      listed = true
    } catch {}
    if (listed && markers.length === 0) {
      try {
        await rmdir(path)
      } catch {}
    }
    const marker = markers.find((name) => markerPattern.test(name))
    if (marker) {
      const ownerPid = Number(marker.slice(0, marker.indexOf("-")))
      if (pidDefinitelyDead(ownerPid)) {
        try {
          await unlink(join(path, marker))
          try {
            await rmdir(path)
          } catch {}
        } catch {}
      }
    }
    if (waitMs <= 0 || Date.now() >= deadline) return null
    const remaining = deadline - Date.now()
    if (remaining <= 0) return null
    await delayMs(Math.min(OUTBOX_LOCK_STEP_MS, remaining))
  }
}

async function releaseSinkLock(lock: SinkLock): Promise<void> {
  try {
    await unlink(join(lock.path, `${process.pid}-${lock.token}`))
  } catch {
    return
  }
  try {
    await rmdir(lock.path)
  } catch {}
}

function enqueueSinkMutation<T>(task: () => Promise<T>): Promise<T> {
  const run = debugSinkChain.catch(() => {}).then(task)
  debugSinkChain = run.then(
    () => undefined,
    () => undefined,
  )
  return run
}

async function claimReadySink(): Promise<SinkLock | null> {
  const lock = await claimSinkLock(OUTBOX_MUTATION_LOCK_PATH, OUTBOX_LOCK_WAIT_MS)
  if (lock === null) {
    scheduleOutboxDeferredRetry()
    return null
  }
  let drained = false
  let failure: unknown = null
  try {
    drained = await drainDeferredOutbox()
  } catch (error) {
    failure = error
  }
  if (!drained) {
    logSignal(
      "error",
      "outbox-drain-failed",
      `mnemoseed-local: deferred outbox merge failed${failure ? `: ${shortError(failure)}` : ""}`,
    )
    await releaseSinkLock(lock)
    scheduleOutboxDeferredRetry()
    return null
  }
  return lock
}

async function drainDeferredOutbox(): Promise<boolean> {
  let names: string[]
  try {
    names = (await readdir(OUTBOX_PENDING_DIR_PATH))
      .filter((name) => name.endsWith(".jsonl"))
      .sort()
  } catch (error: any) {
    return error?.code === "ENOENT"
  }
  for (const name of names) {
    const path = join(OUTBOX_PENDING_DIR_PATH, name)
    let content: string
    try {
      content = await readFile(path, "utf8")
    } catch (error: any) {
      if (error?.code === "ENOENT") continue
      return false
    }
    if (content.length > 0) {
      try {
        await mkdir(dirname(DEBUG_LOG_PATH), { recursive: true })
        await rotateDebugLogIfOversized()
        await appendFile(DEBUG_LOG_PATH, content.endsWith("\n") ? content : `${content}\n`, "utf8")
      } catch {
        return false
      }
      outboxPending = true
    }
    try {
      await unlink(path)
    } catch (error: any) {
      if (error?.code !== "ENOENT") return false
    }
  }
  return true
}

function mergeDeferredOutbox(): Promise<boolean> {
  return enqueueSinkMutation(async () => {
    const lock = await claimReadySink()
    if (lock === null) return false
    await releaseSinkLock(lock)
    return true
  })
}

let outboxDeferredRetryTimer: ReturnType<typeof setTimeout> | null = null
let outboxDeferredRetryAttempt = 0
let outboxDeferredSeq = 0

function scheduleOutboxDeferredRetry(): void {
  if (outboxDeferredRetryTimer !== null) return
  const backoff = Math.min(
    OUTBOX_BACKOFF_MAX_MS,
    OUTBOX_BACKOFF_BASE_MS * 2 ** Math.min(outboxDeferredRetryAttempt, 16),
  )
  outboxDeferredRetryAttempt = Math.min(outboxDeferredRetryAttempt + 1, 16)
  outboxDeferredRetryTimer = setTimeout(() => {
    outboxDeferredRetryTimer = null
    void mergeDeferredOutbox()
      .then((drained) => {
        if (drained) outboxDeferredRetryAttempt = 0
        else scheduleOutboxDeferredRetry()
      })
      .catch(() => scheduleOutboxDeferredRetry())
  }, backoff)
}

async function deferOutboxLine(line: string): Promise<void> {
  const token = `${Date.now()}-${String(++outboxDeferredSeq).padStart(6, "0")}-${randomUUID()}`
  const tmpPath = join(dirname(OUTBOX_PENDING_DIR_PATH), `.outbox-pending-${token}.tmp`)
  const targetPath = join(OUTBOX_PENDING_DIR_PATH, `${token}.jsonl`)
  await mkdir(dirname(OUTBOX_PENDING_DIR_PATH), { recursive: true })
  await writeFile(tmpPath, line + "\n", "utf8")
  await mkdir(OUTBOX_PENDING_DIR_PATH, { recursive: true })
  await rename(tmpPath, targetPath)
  outboxPending = true
  scheduleOutboxDeferredRetry()
}

function appendOutboxLine(line: string): void {
  void enqueueSinkMutation(async () => {
    try {
      await mkdir(dirname(DEBUG_LOG_PATH), { recursive: true })
    } catch {}
    const lock = await claimReadySink()
    if (lock === null) {
      await deferOutboxLine(line)
      return
    }
    try {
      await rotateDebugLogIfOversized()
      await appendFile(DEBUG_LOG_PATH, line + "\n", "utf8")
    } catch {
      await deferOutboxLine(line)
    } finally {
      await releaseSinkLock(lock)
    }
  }).catch((error: unknown) => {
    console.debug("mnemoseed-local: outbox sink failed:", shortError(error))
    logSignal("error", "outbox-sink-failed", `mnemoseed-local: outbox sink failed: ${shortError(error)}`)
  })
}

// Always-on warning: a failed hook POST is visible even without the debug env.
function spoolFailure(endpoint: string, body: JsonRecord): void {
  const entry: OutboxEntry = { endpoint, body, ts: Date.now() }
  outboxPending = true
  spoolSeq++
  logSignal("error", "outbox-spooled", `mnemoseed-local: daemon unreachable; ${endpoint} turn spooled for recovery`)
  appendOutboxLine(outboxLine(entry))
}

interface OutboxSnapshot {
  ok: boolean
  missing: boolean
  lines: string[]
}

interface OutboxCommit {
  ok: boolean
  hasOutbox: boolean
  wrote: boolean
}

function snapshotOutbox(): Promise<OutboxSnapshot> {
  return enqueueSinkMutation(async () => {
    const lock = await claimReadySink()
    if (lock === null) return { ok: false, missing: false, lines: [] }
    try {
      let raw: string
      try {
        raw = await readFile(DEBUG_LOG_PATH, "utf8")
      } catch (error: any) {
        if (error?.code === "ENOENT") return { ok: true, missing: true, lines: [] }
        return { ok: false, missing: false, lines: [] }
      }
      return { ok: true, missing: false, lines: raw.split("\n").filter(Boolean) }
    } finally {
      await releaseSinkLock(lock)
    }
  })
}

function commitOutbox(removals: Map<string, number>): Promise<OutboxCommit> {
  return enqueueSinkMutation(async () => {
    const lock = await claimReadySink()
    if (lock === null) return { ok: false, hasOutbox: true, wrote: false }
    let tmp = ""
    try {
      let raw = ""
      try {
        raw = await readFile(DEBUG_LOG_PATH, "utf8")
      } catch (error: any) {
        if (error?.code !== "ENOENT") return { ok: false, hasOutbox: true, wrote: false }
      }
      const latest = raw.split("\n").filter(Boolean)
      const kept: string[] = []
      let applied = 0
      for (const line of latest) {
        const count = removals.get(line) ?? 0
        if (count > 0) {
          removals.set(line, count - 1)
          applied += 1
          continue
        }
        kept.push(line)
      }
      if (applied > 0) {
        tmp = join(dirname(DEBUG_LOG_PATH), `.hook-debug.${process.pid}.${randomUUID()}.tmp`)
        await writeFile(tmp, kept.length > 0 ? kept.join("\n") + "\n" : "", "utf8")
        await rename(tmp, DEBUG_LOG_PATH)
      }
      const hasOutbox = kept.some((line) => parseOutboxLine(line) !== null)
      return { ok: true, hasOutbox, wrote: applied > 0 }
    } catch (error: unknown) {
      if (tmp) {
        try {
          await unlink(tmp)
        } catch {}
      }
      logSignal("debug", "outbox-commit-failed", `mnemoseed-local: outbox flush write failed: ${shortError(error)}`)
      return { ok: false, hasOutbox: true, wrote: false }
    } finally {
      await releaseSinkLock(lock)
    }
  })
}

function resetFlushHealth(): void {
  flushFailures = 0
  flushBackoffUntil = 0
  outageCooldownUntil = 0
  signalLastAt.clear()
}

function noteFlushFailure(): void {
  flushFailures += 1
  if (flushFailures < 2) return
  const backoff = Math.min(OUTBOX_BACKOFF_MAX_MS, OUTBOX_BACKOFF_BASE_MS * 2 ** (flushFailures - 2))
  const until = Date.now() + backoff
  flushBackoffUntil = until
  outageCooldownUntil = until
}

async function runFlushOutbox(): Promise<boolean> {
  const seen = spoolSeq
  const lease = await claimSinkLock(OUTBOX_CONSUMER_LEASE_PATH, 0)
  if (lease === null) return false
  try {
    const snapshot = await snapshotOutbox()
    if (!snapshot.ok) {
      outboxPending = true
      logSignal("debug", "outbox-snapshot-failed", "mnemoseed-local: hook outbox snapshot unavailable")
      return false
    }
    if (snapshot.missing) {
      const drained = spoolSeq === seen
      outboxPending = !drained
      if (drained) resetFlushHealth()
      return drained
    }
    const cutoff = Date.now() - OUTBOX_MAX_AGE_MS
    const removals = new Map<string, number>()
    const addRemoval = (line: string): void => {
      removals.set(line, (removals.get(line) ?? 0) + 1)
    }
    const deliverable: Array<{ raw: string; entry: OutboxEntry }> = []
    let droppedStale = 0
    for (const line of snapshot.lines) {
      const entry = parseOutboxLine(line)
      if (entry === null) continue
      if (entry.ts < cutoff) {
        droppedStale += 1
        addRemoval(line)
        continue
      }
      if (OUTBOX_READ_ENDPOINTS.includes(entry.endpoint)) {
        addRemoval(line)
        continue
      }
      deliverable.push({ raw: line, entry })
    }
    if (droppedStale > 0) {
      logSignal("error", "outbox-stale-dropped", `mnemoseed-local: hook outbox overflow: dropped ${droppedStale} stale turn(s)`)
    }
    let retryableFailure = false
    let droppedRejected = 0
    for (const item of deliverable) {
      try {
        const base = await effectiveBaseUrl()
        const response = await fetch(base + item.entry.endpoint, {
          method: "POST",
          headers: daemonHeaders(),
          body: JSON.stringify(item.entry.body),
          signal: AbortSignal.timeout(TIMEOUT_MS),
        })
        if (response.ok) {
          addRemoval(item.raw)
          continue
        }
        if (response.status >= 400 && response.status < 500 && response.status !== 408 && response.status !== 429) {
          droppedRejected += 1
          addRemoval(item.raw)
          continue
        }
        retryableFailure = true
        break
      } catch {
        retryableFailure = true
        break
      }
    }
    if (droppedRejected > 0) {
      logSignal("error", "outbox-rejected-dropped", `mnemoseed-local: hook outbox dropped ${droppedRejected} non-retryable line(s)`)
    }
    if (retryableFailure) noteFlushFailure()
    const commit = await commitOutbox(removals)
    if (!commit.ok) {
      outboxPending = true
      return false
    }
    if (!retryableFailure) resetFlushHealth()
    const drained = !commit.hasOutbox && spoolSeq === seen
    outboxPending = !drained
    return drained
  } catch (error: unknown) {
    logSignal("debug", "outbox-flush-failed", `mnemoseed-local: hook outbox flush failed: ${shortError(error)}`)
    outboxPending = true
    return false
  } finally {
    await releaseSinkLock(lease)
  }
}

// Re-POST spooled turns in order before the next live POST; the daemon's
// ordinal dedupe absorbs duplicates. True only when the spool is fully drained.
function flushOutbox(): Promise<boolean> {
  if (!outboxPending) return Promise.resolve(true)
  if (flushInFlight !== null) return flushInFlight
  if (Date.now() < flushBackoffUntil) return Promise.resolve(false)
  let run: Promise<boolean>
  run = runFlushOutbox().finally(() => {
    if (flushInFlight === run) flushInFlight = null
  })
  flushInFlight = run
  return run
}

type JsonRecord = { [key: string]: unknown }

// Fire-and-forget POST of a single-line JSON body; never throws. The daemon's
// STATUS is inspected: a non-2xx lands in the debug lane (409 = rejected,
// e.g. an already-settled session — losing it silently once cost a day).
// ack runs ONLY on 2xx — watermarks are an ACK-clock, never a send-clock
// (B2.2 BLOCKER). nack runs on rejection/failure: ingest lanes use it to
// un-reconcile the session and roll assistant fingerprints back (B2.2 QA
// re-review — a rejected ingest must schedule recovery, not leapfrog it).
function post(endpoint: string, body: JsonRecord, ack?: () => void, nack?: () => void): void {
  void (async () => {
    try {
      if (!(await flushOutbox())) {
        spoolFailure(endpoint, body)
        if (nack !== undefined) nack()
        return
      }
      const base = await effectiveBaseUrl()
      const response = await fetch(base + endpoint, {
        method: "POST",
        headers: daemonHeaders(),
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(TIMEOUT_MS),
      })
      if (!response.ok) {
        debugLog("daemon POST rejected", { endpoint, status: response.status })
        spoolFailure(endpoint, body)
        if (nack !== undefined) nack()
        return
      }
      resetFlushHealth()
      if (ack !== undefined) ack()
    } catch (error) {
      console.debug("mnemoseed-local: POST", endpoint, "failed:", shortError(error))
      debugLog("daemon POST failed", { endpoint, error: shortError(error) })
      spoolFailure(endpoint, body)
      if (nack !== undefined) nack()
    }
  })()
}

type ConsumptionEvidence = {
  eventKind: string
  evidenceId: string
  serveId: string
  method: string
  observedAt: number
  needle?: string
}

// Additive consumption evidence: store keys, one-way hashes, lengths and
// counts leave the host — never reply, injected or query text.
function buildConsumptionBody(sessionID: string, evidence: ConsumptionEvidence[]): JsonRecord {
  return {
    profile_id: PROFILE_ID,
    host: HOST_ID,
    session_id: sessionID,
    items: evidence.map((entry) => ({
      event_kind: entry.eventKind,
      evidence_kind: "chunk",
      evidence_id: entry.evidenceId,
      method: entry.method,
      correlation_id: entry.serveId,
      observed_at: entry.observedAt,
      needle_len: entry.needle ? entry.needle.length : undefined,
      needle_hash: entry.needle ? createHash("sha256").update(entry.needle).digest("hex") : undefined,
    })),
  }
}

function postConsumption(sessionID: string, evidence: ConsumptionEvidence[]): void {
  if (evidence.length === 0) return
  for (let i = 0; i < evidence.length; i += REINFORCE_BATCH_SIZE) {
    const batch = evidence.slice(i, i + REINFORCE_BATCH_SIZE)
    post("/memory/consumption", buildConsumptionBody(sessionID, batch), undefined, () =>
      debugLog("consumption POST failed", { sessionID }),
    )
  }
}

function registryToInjectedEvidence(registry: Map<string, Map<string, string>>): ConsumptionEvidence[] {
  const seen = new Set<string>()
  const out: ConsumptionEvidence[] = []
  for (const pairs of registry.values()) {
    for (const [chunkId, serveId] of pairs) {
      const key = chunkId + "|" + serveId
      if (seen.has(key)) continue
      seen.add(key)
      out.push({
        eventKind: "injected",
        evidenceId: chunkId,
        serveId,
        method: "unspecified",
        observedAt: Date.now() / 1000,
      })
    }
  }
  return out
}

// ---- bounded FIFO dedup (Map preserves insertion order; the oldest key is
// evicted first past the cap) ---------------------------------------------

function seen(mark: Map<string, true>, key: string): boolean {
  if (mark.has(key)) return true
  mark.set(key, true)
  if (mark.size > DEDUP_CAP) {
    const oldest = mark.keys().next().value
    if (oldest !== undefined) mark.delete(oldest)
  }
  return false
}

// assistant_message marks its (sessionID, messageID) fingerprint up front
// (the event stream re-delivers step boundaries; the mark suppresses duplicate
// posts AND concurrent in-flight duplicates). A failed POST rolls the mark
// back and re-arms reconciliation — the watermark did not advance, so the
// session's next reconcile replays the turn from the host's own session store.
const sentAssistant = new Map<string, true>()
// session_end settles ONCE per session_id (session.deleted is the only
// terminal signal — see onBusEvent).
const settledSessions = new Map<string, true>()

// Assistant reply text arrives as session.text.ended events (one per text
// part, keyed by ordinal): "${sessionID}:${messageID}" -> ordinal -> part text.
// The step boundary (session.step.ended / session.step.failed) assembles and
// posts the accumulated text, then clears it — no host fetch on the live lane.
const assistantTextParts = new Map<string, Map<number, string>>()

// The V2 event stream carries no per-message model info; the session's current
// model rides session.created / session.model.selected. Assistant ingests use
// it for content.model_id; absent tracking means the field is honestly omitted.
const sessionModels = new Map<string, JsonRecord>()

// The V2 event stream carries no per-message agent either; the SESSION-level
// agent rides session.created (data.agent) / session.agent.selected. User
// ingests carry it on the canonical body.agent field — the daemon routes
// captures by it (agent-bound profiles) — so an untracked session stays
// honestly unattributed rather than mis-routed. The session's agent at
// admission time IS the agent that prompt is admitted under; replayed prompts
// (whose historical agent is unknowable) stay unattributed.
const sessionAgents = new Map<string, string>()

// B2 scoped-resume lineage (issue #187): sessionID -> parentID cache populated
// from session.created / session.forked data.parentID (a subagent/spawned
// session records its parent; root sessions carry none). Absent = unknown, never
// a guess.
const sessionParentIds = new Map<string, string | null>()
// sessionID -> the FIRST user prompt text of the session: the raw resume_query
// for scoped-resume anchor matching (a prompt naming a repo/session identifier
// anchors the session to its true lineage instead of sharing its org CWD).
const sessionFirstMessages = new Map<string, string>()

function parentIdOfSessionID(cache: Map<string, string | null>, sessionID: string): string | null {
  return cache.has(sessionID) ? (cache.get(sessionID) ?? null) : null
}

// ---- B2.1 T1/T3 session-start recall injection (attempt-once + consumption
// guard). `injectedSessions` is the per-session attempt gate: marked
// SYNCHRONOUSLY before the first await so concurrent first-turn transforms can
// never double-inject; it never evicts (no seen()-style cap) — the only
// removal is the explicit session.deleted cleanup.
const injectedSessions = new Map<string, true>()
// Bounded re-anchor: a failed T1 records one observation here; the next
// onSessionContext (host-awaited, event-driven — never a timer) re-reads the
// tails at most once more. Failure set mirrors fetchSessionTails; a stale
// negative is an observation, never an injection precondition.
type TailFailure =
  | "daemon_unreachable"
  | "index_unavailable"
  | "result_not_delivered"
  | "no_matching_selection"
  | "none"
interface TailResult {
  data: any | null
  failure: TailFailure
}
interface ReanchorState {
  attempts: number
  observed_at: string
  last_status: string
  verified_at?: string
}
const REANCHOR_MAX_ATTEMPTS = 2
const REANCHOR_RETRYABLE: ReadonlySet<string> = new Set(
  ["daemon_unreachable", "index_unavailable", "result_not_delivered"]
)
const reanchorState = new Map<string, ReanchorState>()
// sessionID -> needle -> (chunkId -> serveId): the consumption fingerprint
// registry, one entry per INJECTED slice. The per-chunk serve_id comes from the
// daemon's additive echo and joins injected/consumed rows back to one serve.
const injectedRegistry = new Map<string, Map<string, Map<string, string>>>()
// sessionID -> chunk ids already counted as consumed: at most one reinforce
// per chunk per session (bounded FP, PRD-B2.1).
const citedChunks = new Map<string, Set<string>>()

// B2.1 T2: per-session pending-recall gate. ARMED when a user prompt is
// posted (postUserIngest), ACKED when the daemon answered 2xx — the ingest
// handler parks the focal slot before answering, so the ack is a happens-
// before edge (ack-implies-ready). The transform pulls only armed∧acked; a
// non-empty serve clears the flag, an empty or failed pull keeps it armed for
// the next transform (D8).
const pendingPull = new Map<string, { armed: boolean; acked: boolean }>()
// sessionID -> chunk ids the T1 session-start injection served: the T2 pull
// rides them as seen_chunk_ids so a focal hit never re-serves a T1 replay
// (D2 — the daemon merges them into its selection).
const t1InjectedChunkIds = new Map<string, string[]>()

// the per-session first-capture latch (INDEPENDENT of reconciledSessions,
// whose semantics are "already reconciled" with three enqueue triggers — the
// two must never couple). Armed on the first acked ingest; rendered once at
// the next transform under the observed compact mode; a fired latch never
// re-arms within the session and a pending one survives off.
const firstCaptureSeen = new Map<string, "pending" | "fired">()
// sessionID -> the most recently observed wire mode (compact | verbose | off).
// The capture latch renders only under a known compact mode, so a flip to off
// holds the line and a flip back releases it.
const lastVisibilityMode = new Map<string, string>()

function armCaptureSignal(sessionID: string): void {
  if (!firstCaptureSeen.has(sessionID)) firstCaptureSeen.set(sessionID, "pending")
}

function takeCaptureSignal(sessionID: string): boolean {
  if (firstCaptureSeen.get(sessionID) !== "pending") return false
  firstCaptureSeen.set(sessionID, "fired")
  return true
}

function normalizeRecallText(text: string): string {
  // One role-prefix strip (the verbatim channel labels turns), then collapse
  // whitespace to single spaces and lowercase — needle building and the
  // consumption matcher share this exact shape.
  return String(text)
    .replace(/^(user|assistant|tool|system):\s*/, "")
    .replace(/\s+/g, " ")
    .toLowerCase()
}

function needlesOf(text: string): string[] {
  // Substring fingerprints of the normalized content: a 24-char head window
  // once the content is long enough, plus a centered 24-char window for
  // longer content (a mid-quote citation still matches). JS string length
  // semantics; dedupe via a Set.
  const normalized = normalizeRecallText(text)
  if (normalized.length < NEEDLE_MIN_CONTENT) return []
  const needles = new Set<string>()
  needles.add(normalized.slice(0, NEEDLE_HEAD_LEN))
  if (normalized.length >= NEEDLE_MID_THRESHOLD) {
    const center = Math.floor(normalized.length / 2)
    const start = Math.max(0, center - Math.floor(NEEDLE_HEAD_LEN / 2))
    needles.add(normalized.slice(start, start + NEEDLE_HEAD_LEN))
  }
  return Array.from(needles)
}

function sanitizeRecallText(text: string): string {
  // Fence integrity (TA-5): chunk text may literally carry the fence markers
  // (self-dogfood hits this); replace BOTH literals with the ‹› form in one
  // pass so the assembled block carries exactly one open/close fence pair.
  return text.replaceAll(/<\/?mnemoseed-memory-recall>/g, RECALL_FENCE_SANITIZED)
}

function sanitizeRulesText(text: string): string {
  // Same fence-integrity job for the rules budget block (B2.7): rule content
  // (entity names, etc.) must never inject a second budget fence pair.
  return text.replaceAll(/<\/?mnemoseed-rules-budget>/g, RULES_FENCE_SANITIZED)
}

function buildRulesBudgetInjection(rulesBudget: unknown): string | null {
  // B2.7 Scheme 3 (Task C): the daemon caps the block at ~800 chars; the hook
  // appends it verbatim (JSON) behind the disclaimer, never interpreting it.
  // Absent (undefined) -> no block; explicit null -> no block as well (daemon
  // never emits null, but we distinguish for clarity: null would be an explicit
  // empty budget, undefined is absent).
  if (rulesBudget === undefined) return null
  if (rulesBudget === null) return null
  if (typeof rulesBudget !== "object") return null
  const content = sanitizeRulesText(JSON.stringify(rulesBudget))
  return [RULES_FENCE_OPEN, RULES_DISCLAIMER, content, RULES_FENCE_CLOSE].join("\n")
}

// B2: build one existing-RULES-fence advisory block from the daemon's
// rule_advisory — a JSON-OBJECT STRING. The hook parses it and serializes the
// object exactly ONCE (JSON.stringify), so the fence carries the canonical
// object form, never an outer-quoted/backslash-escaped JSON string. Bounded to
// the remaining per-turn capacity under MAX_INJECT_CHARS=4000 and capped by
// B2_ADVISORY_MAX_CHARS. The advisory may be truncated (rule_partial) or
// dropped; the RECALL block is never reduced. Malformed (unparseable/non-object)
// advisory strings fail closed: nothing renders.
function buildAdvisoryInjection(
  advisoryValue: string,
  remaining: number,
): { block: string | null; truncated: boolean } {
  const wrapper =
    RULES_FENCE_OPEN.length + 1 + RULES_DISCLAIMER.length + 1 + RULES_FENCE_CLOSE.length
  const cap = Math.min(B2_ADVISORY_MAX_CHARS, remaining - wrapper)
  if (cap <= 0) return { block: null, truncated: false }
  let object: unknown = null
  try {
    object = JSON.parse(advisoryValue)
  } catch {
    object = null
  }
  if (object === null || typeof object !== "object" || Array.isArray(object)) {
    // malformed advisory -> fail closed, never render an escaped/garbled form.
    debugLog("rules advisory malformed: dropped (fail-closed)", {})
    return { block: null, truncated: false }
  }
  const full = sanitizeRulesText(JSON.stringify(object))
  let text = full
  let truncated = false
  if (full.length > cap) {
    const cut = truncateAdvisoryContent(full, cap)
    text = cut.text
    truncated = cut.truncated
  }
  const block = [RULES_FENCE_OPEN, RULES_DISCLAIMER, text, RULES_FENCE_CLOSE].join("\n")
  if (block.length > remaining) return { block: null, truncated }
  return { block, truncated }
}

// rule-boundary then fence-boundary truncation: prefer the last top-level comma
// within the cap so the advisory JSON stays field-granular; fall back to the
// hard cap. The RULES fence pair is always emitted intact.
function truncateAdvisoryContent(content: string, cap: number): { text: string; truncated: boolean } {
  if (content.length <= cap) return { text: content, truncated: false }
  let cut = content.lastIndexOf(",", cap - 1)
  if (cut < cap / 2) cut = cap
  return { text: content.slice(0, cut), truncated: true }
}

function sessionTailId(group: any): string {
  // The group header's short id: the session_id's last dash-segment (long
  // opencode session ids are unreadable noise in the system prompt).
  const id = typeof group?.session_id === "string" ? group.session_id : ""
  const dash = id.lastIndexOf("-")
  return dash >= 0 ? id.slice(dash + 1) : id
}

function isoEnded(group: any): string {
  const latestAt = typeof group?.latest_at === "number" ? group.latest_at : NaN
  return Number.isFinite(latestAt) ? new Date(latestAt * 1000).toISOString() : ""
}

function escapeAttr(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
}

function groupStarted(group: any): string {
  const first = typeof group?.window?.first === "string" ? group.window.first : ""
  if (!first || group?.window_truncated === true) return ""
  return ` started="${escapeAttr(first)}"`
}

function sessionSelfLine(selfWindow: any): string {
  const first = typeof selfWindow?.window?.first === "string" ? selfWindow.window.first : ""
  const tail = sessionTailId(selfWindow)
  if (!first || !tail) return ""
  return `<session-self id="${escapeAttr(tail)}" started="${escapeAttr(first)}"/>`
}

function registerNeedles(
  registry: Map<string, Map<string, string>>,
  text: string,
  chunkId: string,
  serveId: string,
): void {
  if (!chunkId) return
  for (const needle of needlesOf(text)) {
    let pairs = registry.get(needle)
    if (pairs === undefined) {
      pairs = new Map<string, string>()
      registry.set(needle, pairs)
    }
    pairs.set(chunkId, serveId)
  }
}

function chunkMarkerPrefix(chunk: any, group: any): string {
  const provenance =
    typeof chunk?.memory_provenance === "string" && chunk.memory_provenance
      ? chunk.memory_provenance
      : sessionTailId(group)
  const observed =
    typeof chunk?.memory_observed_at === "string" && chunk.memory_observed_at
      ? chunk.memory_observed_at
      : isoEnded(group)
  return recallItemPrefix(provenance, observed)
}

function itemMarkerPrefix(item: any): string {
  return recallItemPrefix(item?.memory_provenance, item?.memory_observed_at)
}

function buildRecallInjection(
  groups: any[],
  selfWindow: any,
  mode: string | null = null,
): { block: string; registry: Map<string, Map<string, string>>; includedIds: string[] } | null {
  // the visibility signal rides inside the block when the mode renders
  // AND the result stays within MAX_INJECT_CHARS; otherwise it sheds whole and
  // the base block is returned byte-identical to the off-mode build.
  const base = buildRecallInjectionBase(groups, selfWindow)
  if (base === null) return null
  const signal = t1SignalText(mode, base.groupCount, base.includedIds.length, base.chars)
  if (signal === null) return base
  const candidate = withSignalAfterFence(base.block, signal)
  if (candidate.length > MAX_INJECT_CHARS) return base
  return { ...base, block: candidate }
}

function buildRecallInjectionBase(
  groups: any[],
  selfWindow: any,
): { block: string; registry: Map<string, Map<string, string>>; includedIds: string[]; groupCount: number; chars: number } | null {
  // Accrue newest-first (groups in payload order, chunks within a group
  // reversed) against a char budget whose final assembled block must stay
  // within MAX_INJECT_CHARS INCLUDING the fence, the disclaimer line, the
  // self-anchor line (when present) and the group headers — the wrapper is
  // accounted up front. A boundary chunk keeps only its newest tail slice
  // (prefixed with the "…" marker) when the leftover can still hold
  // MIN_SLICE_CHARS; otherwise it is dropped along with everything older.
  // Dropped chunks register NO needles AND no seen id. Needles derive from
  // the EXACT included (sanitized, possibly sliced) text per chunk;
  // includedIds lists every ADMITTED chunk id (needle or not) — the T2 pull's
  // seen list must match what the session already holds.
  if (!Array.isArray(groups)) return null
  const registry = new Map<string, Map<string, string>>()
  const includedIds: string[] = []
  const lines: string[] = []
  const selfLine = sessionSelfLine(selfWindow)
  let remaining =
    MAX_INJECT_CHARS -
    (RECALL_FENCE_OPEN.length +
      1 +
      RECALL_DISCLAIMER.length +
      1 +
      (selfLine ? selfLine.length + 1 : 0) +
      RECALL_FENCE_CLOSE.length)
  if (remaining < MIN_SLICE_CHARS) return null
  lines.push(RECALL_FENCE_OPEN, RECALL_DISCLAIMER)
  if (selfLine) lines.push(selfLine)
  let committedGroup = false
  let groupCount = 0
  let chars = 0
  for (const group of groups) {
    const chunks = Array.isArray(group?.chunks) ? [...group.chunks].reverse() : []
    if (chunks.length === 0) continue
    const header = `<session-tail id="${escapeAttr(sessionTailId(group))}" ended="${escapeAttr(isoEnded(group))}"${groupStarted(group)}>`
    const groupFixed = header.length + 1 + "</session-tail>".length + 1
    if (groupFixed > remaining) break
    remaining -= groupFixed
    const groupChunks: string[] = [] // collected newest-first, rendered ascending
    let gotChunk = false
    for (const chunk of chunks) {
      const text = sanitizeRecallText(typeof chunk?.text === "string" ? chunk.text : "")
      if (!text) continue
      const chunkId = typeof chunk?.chunk_id === "string" ? chunk.chunk_id : ""
      const prefix = chunkMarkerPrefix(chunk, group)
      const prefixLen = prefix.length
      const lineCost = prefixLen + text.length + 1
      if (lineCost <= remaining) {
        registerNeedles(registry, text, chunkId, "")
        if (chunkId) includedIds.push(chunkId)
        groupChunks.push(prefix + text)
        remaining -= lineCost
        chars += text.length
        gotChunk = true
        continue
      }
      const sliceBudget = remaining - prefixLen - 2 // prefix, "…" marker and newline
      if (sliceBudget < MIN_SLICE_CHARS) break
      const slicedText = text.slice(-sliceBudget)
      registerNeedles(registry, slicedText, chunkId, "")
      if (chunkId) includedIds.push(chunkId)
      groupChunks.push(prefix + "…" + slicedText)
      remaining = 0
      chars += slicedText.length + 1
      gotChunk = true
      break
    }
    if (!gotChunk) break
    lines.push(header)
    for (let i = groupChunks.length - 1; i >= 0; i--) lines.push(groupChunks[i])
    lines.push("</session-tail>")
    committedGroup = true
    groupCount += 1
  }
  if (!committedGroup) return null
  lines.push(RECALL_FENCE_CLOSE)
  const block = lines.join("\n")
  if (block.length > MAX_INJECT_CHARS) return null
  return { block, registry, includedIds, groupCount, chars }
}

function mergeRegistry(
  target: Map<string, Map<string, string>>,
  addition: Map<string, Map<string, string>>,
): void {
  // D7: T2 injections share the SAME needle registry as T1 — later citations
  // of a T2-served chunk reinforce it through the existing consumption guard
  // (TA-6 by construction). Never replaces the T1 entries; each chunk keeps
  // its own serve_id so a repeated needle keeps distinct serves.
  for (const [needle, pairs] of addition) {
    let existing = target.get(needle)
    if (existing === undefined) {
      existing = new Map<string, string>()
      target.set(needle, existing)
    }
    for (const [chunkId, serveId] of pairs) existing.set(chunkId, serveId)
  }
}

function buildT2Injection(
  items: any[],
  itemBudget: number,
  mode: string | null = null,
): { block: string; registry: Map<string, Map<string, string>> } | null {
  // the visibility signal rides inside the block when the mode renders
  // AND the result stays within itemBudget + wrapper; otherwise it sheds whole
  // and the base block is returned byte-identical to the off-mode build.
  const base = buildT2InjectionBase(items, itemBudget)
  if (base === null) return null
  const signal = t2SignalText(mode, base.memories, base.chars)
  if (signal === null) return base
  const candidate = withSignalAfterFence(base.block, signal)
  const wrapper =
    RECALL_FENCE_OPEN.length + 1 + RECALL_DISCLAIMER.length + 1 + RECALL_FENCE_CLOSE.length
  if (candidate.length > itemBudget + wrapper + base.markerChars) return base
  return { ...base, block: candidate }
}

function buildT2InjectionBase(
  items: any[],
  itemBudget: number,
): { block: string; registry: Map<string, Map<string, string>>; memories: number; chars: number; markerChars: number } | null {
  // B2.1 T2 (D7): same fence + disclaimer envelope and same needle channel as
  // T1 — no group headers (the daemon already shaped the payload). The DAEMON
  // is the only budget authority (capture.auto_recall_budget_chars, reported
  // on the wire as budget_chars, default 1200); the hook re-checks the item
  // cost fail-closed against that budget: an oversized line or block is
  // dropped WHOLE (defense in depth, unreachable by design — QA BLOCKER-1: the
  // old fixed cap under-accounted the fence+disclaimer wrapper, silently
  // dropping daemon-legal selections whose item cost landed inside
  // (cap - wrapper, cap]). QA IMPORTANT-3: there is NO slicing floor here —
  // the daemon's _MIN_SLICE_CHARS governs only TAIL-SLICING of a boundary
  // item; full items under ANY positive budget are served and must append.
  if (!Array.isArray(items)) return null
  const wrapper =
    RECALL_FENCE_OPEN.length + 1 + RECALL_DISCLAIMER.length + 1 + RECALL_FENCE_CLOSE.length
  const registry = new Map<string, Map<string, string>>()
  const lines: string[] = []
  let remaining = itemBudget
  lines.push(RECALL_FENCE_OPEN, RECALL_DISCLAIMER)
  let committed = false
  let memories = 0
  let chars = 0
  // design/11 §4.3: the per-line affix is the FIRST budget shed under pressure.
  // `keptAffix` sums the affix cost already committed in `lines`, and
  // `affixIndices` records the ABSOLUTE `lines` positions of the lines that
  // carry it — so a later overrun can refund their cost and rebuild exactly
  // those lines bare instead of dropping a daemon-legal selection (IMPORTANT-1).
  // Indices (not flags) are tracked so a rebuild can never be mis-indexed
  // against `lines[2 + i]` when the affix is shed a second time in one call.
  let keptAffix = 0
  let markerChars = 0
  const affixIndices: number[] = []
  for (const item of items) {
    const text = sanitizeRecallText(typeof item?.text === "string" ? item.text : "")
    if (!text) continue
    const chunkId = typeof item?.id === "string" ? item.id : ""
    const serveId = typeof item?.serve_id === "string" ? item.serve_id : ""
    const prefix = itemMarkerPrefix(item)
    // R2 provenance: the affix rides ONLY an explicitly-pinned item; a captured
    // (different source) or source-less item is NOT annotated — absence is the
    // captured signal, the most token-lean rendering (design/11 §4.2).
    const pinned = typeof item?.source === "string" && item.source === EXPLICIT_PIN_SOURCE
    const affixLen = pinned ? PIN_SUFFIX.length : 0
    const lineCost = text.length + 1 + affixLen
    if (lineCost > remaining) {
      // design/11 §4.3 drop order: a kept affix must never change item choice
      // semantics — so on an overrun shed EVERY kept affix (refund their cost
      // and rebuild the committed lines bare) BEFORE dropping. Only a line whose
      // BARE cost still exceeds the sheddable-recovered budget stays fail-closed
      // (drops the whole selection, unchanged).
      if (text.length + 1 <= remaining + keptAffix) {
        if (keptAffix) {
          remaining += keptAffix
          keptAffix = 0
          for (const index of affixIndices) {
            lines[index] = lines[index].slice(0, -PIN_SUFFIX.length)
          }
          affixIndices.length = 0
        }
        registerNeedles(registry, text, chunkId, serveId)
        lines.push(prefix + text)
        remaining -= text.length + 1
        markerChars += prefix.length
        memories += 1
        chars += text.length
        committed = true
        continue
      }
      return null
    }
    registerNeedles(registry, text, chunkId, serveId)
    lines.push(prefix + (pinned ? text + PIN_SUFFIX : text))
    remaining -= lineCost
    markerChars += prefix.length
    keptAffix += affixLen
    memories += 1
    chars += text.length
    if (pinned) affixIndices.push(lines.length - 1)
    committed = true
  }
  if (!committed) return null
  lines.push(RECALL_FENCE_CLOSE)
  const block = lines.join("\n")
  if (block.length > itemBudget + wrapper + markerChars) return null
  return { block, registry, memories, chars, markerChars }
}

function pollCandidates(served: any): number {
  // The daemon's above-floor candidate count from the recall-pending payload.
  return typeof served?.non_focal_above_floor === "number" ? served.non_focal_above_floor : 0
}

async function fetchSessionTails(sessionID: string): Promise<TailResult> {
  // The ONE awaited network call in the whole hook (invariant): the daemon
  // read that feeds the injection, bounded by AbortSignal and fail-open.
  // A typed failure replaces the old bare null so a bounded re-anchor can
  // tell an infrastructure failure (retryable) from a no-match (terminal).
  const body: JsonRecord = {
    profile_id: PROFILE_ID,
    sessions: SESSION_TAIL_SESSIONS,
    per_session: SESSION_TAIL_PER_SESSION,
    exclude_session_id: sessionID,
    self_session_id: sessionID,
  }
  // Scoped-resume (issue #187): the session's first user prompt is the raw
  // resume_query for anchor matching, and the session's own parent id lets the
  // daemon know whether this caller is a root (no parent) — which hard-filters
  // child/subagent sessions out of the matched set.
  const resumeQuery = sessionFirstMessages.get(sessionID)
  if (resumeQuery) body.resume_query = resumeQuery.slice(0, 500)
  const spid = parentIdOfSessionID(sessionParentIds, sessionID)
  if (spid !== null) body.self_parent_id = spid
  try {
    const base = await effectiveBaseUrl()
    const response = await fetch(base + "/session/recent", {
      method: "POST",
      headers: daemonHeaders(),
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(TIMEOUT_MS),
    })
    if (!response.ok) {
      debugLog("session/recent rejected", { sessionID, status: response.status })
      spoolFailure("/session/recent", body)
      const failure: TailFailure =
        response.status === 404 || response.status === 410
          ? "index_unavailable"
          : response.status >= 500
            ? "daemon_unreachable"
            : "result_not_delivered"
      return { data: null, failure }
    }
    const data = await response.json()
    if (!Array.isArray(data?.sessions)) {
      debugLog("session/recent malformed", { sessionID })
      return { data: null, failure: "result_not_delivered" }
    }
    const selection = (data as any)?.selection
    const failure: TailFailure =
      typeof selection === "string" && selection !== "matched" ? "no_matching_selection" : "none"
    return { data, failure }
  } catch (error) {
    console.debug("mnemoseed-local: session/recent failed:", shortError(error))
    debugLog("session/recent failed", { sessionID, error: shortError(error) })
    spoolFailure("/session/recent", body)
    return { data: null, failure: "daemon_unreachable" }
  }
}

// Bounded re-anchor: event-driven from onSessionContext, never a timer.
// A stale observation is recorded but is never an injection precondition; only
// a retryable infrastructure failure with a real observed_at earns a second
// read. Success rebuilds the block from the daemon's real selection via the
// same builders as T1 — no content is fabricated — and posts a re-anchor tool
// event through the existing hook->daemon /ingest channel. The daemon's anchor
// status comes from its own hook-ingest observation, not from a wire marker.
async function tryReanchor(sessionID: string, event: any): Promise<void> {
  const state = reanchorState.get(sessionID)
  if (state === undefined || !state.observed_at) return
  if (state.attempts >= REANCHOR_MAX_ATTEMPTS) return
  if (!REANCHOR_RETRYABLE.has(state.last_status)) return

  state.attempts += 1
  const logAttempt = (failure: TailFailure): void => {
    debugLog("re-anchor attempt", {
      sessionID,
      attempt: state.attempts,
      failure,
      observed_at: state.observed_at,
      verified_at: state.verified_at,
    })
  }
  const tail = await fetchSessionTails(sessionID)
  if (tail.failure !== "none" || tail.data === null) {
    state.last_status =
      state.attempts >= REANCHOR_MAX_ATTEMPTS || !REANCHOR_RETRYABLE.has(tail.failure)
        ? "stale"
        : tail.failure
    logAttempt(tail.failure)
    return
  }
  const data = tail.data
  const dataMode = visibilityModeOf(data)
  if (dataMode !== null) lastVisibilityMode.set(sessionID, dataMode)
  const sentQuery = sessionFirstMessages.has(sessionID)
  const sel = data?.selection
  const injectionAllowed = typeof sel !== "string" ? !sentQuery : sel === "matched"
  if (!injectionAllowed) {
    state.last_status = "stale" // intent not matched: terminal, never retried
    logAttempt("no_matching_selection")
    return
  }
  const built = buildRecallInjection(data.sessions, data.self_window, dataMode)
  if (built === null) {
    state.last_status = "stale"
    logAttempt("result_not_delivered")
    return
  }
  const verifiedAt = new Date().toISOString()
  event.system.push({ type: "text", text: built.block })
  event.system.push({ type: "text", text: `${REANCHOR_SIGNAL_PREFIX} at ${verifiedAt}` })
  injectedRegistry.set(sessionID, built.registry)
  t1InjectedChunkIds.set(sessionID, built.includedIds)
  const rulesBlock = buildRulesBudgetInjection(data.rules_budget)
  if (rulesBlock !== null) event.system.push({ type: "text", text: rulesBlock })
  state.verified_at = verifiedAt
  state.last_status = "reverified"
  logAttempt("none")
  // Reuse the pinned tool-ingest site: the verification rides the existing
  // hook->daemon /ingest channel as a re-anchor tool event. No new call site,
  // no wire marker the daemon has to interpret — its anchor status is derived
  // from the hook ingest it actually observed.
  postToolIngest(
    sessionID,
    "mnemoseed.reanchor",
    { observed_at: state.observed_at, verified_at: verifiedAt },
    "",
    Date.now() / 1000,
    {},
  )
  postConsumption(sessionID, registryToInjectedEvidence(built.registry))
}

async function pullPendingRecall(sessionID: string): Promise<any | null> {
  // B2.1 T2 (D6/D8): the bounded mid-session pull — an awaited fetch with its
  // own 300ms timeout, fail-open (null = nothing to inject, the flag stays
  // armed). The seen list is the session's T1-injected chunk ids (flat,
  // <=16); the daemon merges them into the selection so a focal hit never
  // re-serves a T1 replay. NOT a post() call site — the arity invariants
  // stay untouched.
  const body: JsonRecord = {
    profile_id: PROFILE_ID,
    session_id: sessionID,
    seen_chunk_ids: t1InjectedChunkIds.get(sessionID) ?? [],
  }
  try {
    const base = await effectiveBaseUrl()
    const response = await fetch(base + "/session/recall-pending", {
      method: "POST",
      headers: daemonHeaders(),
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(RECALL_PULL_TIMEOUT_MS),
    })
    if (!response.ok) {
      debugLog("session/recall-pending rejected", { sessionID, status: response.status })
      spoolFailure("/session/recall-pending", body)
      return null
    }
    const data = await response.json()
    if (!Array.isArray(data?.items)) {
      debugLog("session/recall-pending malformed", { sessionID })
      return null
    }
    return data
  } catch (error) {
    console.debug("mnemoseed-local: session/recall-pending failed:", shortError(error))
    debugLog("session/recall-pending failed", { sessionID, error: shortError(error) })
    spoolFailure("/session/recall-pending", body)
    return null
  }
}

async function onSessionContext(event: any): Promise<void> {
  // B2.1 T1 gate semantics (PRD): a falsy session or a non-array system burns
  // NOTHING (the host may invoke the SessionContext hook with an empty shape on a
  // warmup call — that must not cost the session its first-turn replay); once
  // armed, the attempt is consumed no matter what the read returns. The body
  // is wrapped in try/catch because this is the ONLY handler the host awaits
  // on the model-call path — a fault (out-of-range latest_at in isoEnded, a
  // frozen system array, a malformed payload) must fail open like every
  // sibling: debug-only, never reject the model call, never mutate.
  // Injected blocks ride the V2 system array as text parts (SystemPart).
  const sessionID = String(event?.sessionID ?? "")
  if (!sessionID) return
  if (!Array.isArray(event?.system)) return
  try {
    // the once-per-session capture signal renders at the next transform,
    // only under the most recently observed compact mode (off holds the latch).
    if (lastVisibilityMode.get(sessionID) === "compact" && takeCaptureSignal(sessionID)) {
      event.system.push({ type: "text", text: CAPTURE_SIGNAL })
    }
    // T1 (session-start replay) and T2 (mid-session recall) are INDEPENDENT
    // branches: the T1 attempt gate must NEVER early-return past the T2 pull
    // (D8 — the pre-T2 `injectedSessions.has` return silently strangled the
    // whole mid-session lane).
    if (!injectedSessions.has(sessionID)) {
      injectedSessions.set(sessionID, true) // SYNCHRONOUS, before the first await
      const tail = await fetchSessionTails(sessionID)
      const data = tail.data
      const dataMode = visibilityModeOf(data)
      if (dataMode !== null) lastVisibilityMode.set(sessionID, dataMode)
      // Scoped-resume (issue #187): T1 injection proceeds only when the
      // daemon returns selection "matched". Unresolved/unscoped selections
      // yield no injection. A response without a selection key is an old
      // daemon: it fails closed when this hook sent resume_query (the
      // first prompt was captured); without a captured first prompt there
      // is no intent to scope from and the legacy path applies.
      const sentQuery = sessionFirstMessages.has(sessionID)
      const sel = (data as any)?.selection
      const injectionAllowed =
        data !== null && (typeof sel !== "string" ? !sentQuery : sel === "matched")
      let built = null
      if (injectionAllowed) {
        built = buildRecallInjection(data.sessions, data.self_window, dataMode)
      } else {
        debugLog("session-start injection skipped (selection=%s)", {
          sessionID,
          selection: typeof sel === "string" ? sel : data === null ? "unavailable" : "legacy-daemon",
        })
      }
      // B2.12: one observability line per session-start injection attempt.
      if (DEBUG) {
        debugLog("session-start injection", {
          sessionID,
          groups: Array.isArray(data?.sessions) ? data.sessions.length : 0,
          injectedChars: built !== null ? built.block.length : 0,
          reason:
            built === null
              ? data === null
                ? "session/recent unavailable"
                : "no injectable recall content"
              : undefined,
        })
      }
      if (built !== null) {
        event.system.push({ type: "text", text: built.block })
        injectedRegistry.set(sessionID, built.registry)
        postConsumption(sessionID, registryToInjectedEvidence(built.registry))
        // the T2 seen list = every chunk the T1 injection ADMITTED (needle
        // or not): the daemon merges it so a focal hit never re-serves a T1
        // replay. The daemon caps the list at 16 ids; the T1 budget
        // (2 x 8 chunks) stays under it.
        t1InjectedChunkIds.set(sessionID, built.includedIds)
      }
      // B2.7 Scheme 3 (Task C): the standing rules budget rides the same
      // session-start read; append it (absent key -> no block). Independent
      // of the memory-recall block's budget.
      if (data !== null) {
        const rulesBlock = buildRulesBudgetInjection(data.rules_budget)
        if (rulesBlock !== null) event.system.push({ type: "text", text: rulesBlock })
      }
      // Record the failed first attempt for a bounded re-anchor. Only a real
      // failure is an observation; a successful injection leaves no pending
      // state so the once-per-session gate is unchanged.
      if (tail.failure !== "none") {
        const observedAt = new Date().toISOString()
        reanchorState.set(sessionID, {
          attempts: 1,
          observed_at: observedAt,
          last_status: REANCHOR_RETRYABLE.has(tail.failure) ? tail.failure : "stale",
        })
        debugLog("re-anchor attempt", {
          sessionID,
          attempt: 1,
          failure: tail.failure,
          observed_at: observedAt,
        })
      }
    } else {
      // The bounded re-anchor runs on a SUBSEQUENT transform, only for a
      // session whose T1 already ran, and BEFORE the T2 lane so its early
      // returns (pull failed / budget drop) can never starve a re-verification.
      await tryReanchor(sessionID, event)
    }
    const pull = pendingPull.get(sessionID)
    if (pull !== undefined && pull.armed && pull.acked) {
      // T2: the awaited pull is bounded (300ms) and fail-open; a timeout, a
      // 503 or an empty selection keeps the arm for the next transform —
      // the daemon's slot survives an empty serve (D6).
      const served = await pullPendingRecall(sessionID)
      if (served === null) {
        if (DEBUG) debugLog("recall-pending poll", { sessionID, reason: "pull failed" })
        return
      }
      const servedMode = visibilityModeOf(served)
      if (servedMode !== null) lastVisibilityMode.set(sessionID, servedMode)
      // the first-observed-mode render — the mode may arrive in THIS
      // transform's pull, so the latch is re-checked here after observing it.
      if (servedMode === "compact" && takeCaptureSignal(sessionID)) {
        event.system.push({ type: "text", text: CAPTURE_SIGNAL })
      }
      // verbose capture: the daemon's capture count rides the pull; each
      // count>0 pull renders one count line ahead of any block.
      if (
        servedMode === "verbose" &&
        typeof served.visibility?.capture === "number" &&
        served.visibility.capture > 0
      ) {
        event.system.push({ type: "text", text: captureCountLine(served.visibility.capture) })
      }
      let injectedChars = 0
      if (served.enabled === true && served.items.length > 0) {
        // QA BLOCKER-1: the daemon's budget_chars IS the item budget — the
        // old fixed cap (RECALL_PULL_MAX_CHARS minus the fence+disclaimer
        // wrapper) silently dropped daemon-legal selections in (1044, 1200].
        // The arm is cleared only AFTER a successful build+append: a dropped
        // block must not burn the arm while the daemon already consumed the
        // slot — the next acked turn re-pulls and slot_consumed on the retry
        // clears it.
        const itemBudget =
          typeof served.budget_chars === "number" && served.budget_chars > 0
            ? served.budget_chars
            : RECALL_PULL_MAX_CHARS
        const built = buildT2Injection(served.items, itemBudget, servedMode)
        if (built === null) {
          debugLog("recall pull dropped: selection exceeds the item budget", {
            sessionID,
            items: served.items.length,
            budget_chars: served.budget_chars,
          })
          if (DEBUG) {
            debugLog("recall-pending poll", {
              sessionID,
              candidatesAboveFloor: pollCandidates(served),
              injectedChars: 0,
              slotConsumed: served.slot_consumed === true,
              reason: "selection exceeds the item budget",
            })
          }
          return
        }
        event.system.push({ type: "text", text: built.block })
        pendingPull.delete(sessionID) // a non-empty serve consumes the flags (D8)
        injectedChars = built.block.length
        let registry = injectedRegistry.get(sessionID)
        if (registry === undefined) {
          registry = new Map<string, Map<string, string>>()
          injectedRegistry.set(sessionID, registry)
        }
        mergeRegistry(registry, built.registry)
        postConsumption(sessionID, registryToInjectedEvidence(built.registry))
      } else if (served.enabled === true && served.slot_consumed === true) {
        // IMPORTANT-2: a serve whose response was lost in transit must not
        // leave the arm pulling into the void — the daemon already consumed
        // the slot, so this empty answer is terminal; clear the flags.
        pendingPull.delete(sessionID)
      } else if (served.enabled !== true) {
        // enabled:false — the daemon owns the switch; zero append, and the
        // (consumed) slot clears the flag so the next prompt's arm is fresh.
        pendingPull.delete(sessionID)
      }
      // B2 event advisory: render the matched standing-rule advisory into the
      // SAME existing RULES fence, drawn ONLY from the remaining per-turn
      // capacity (MAX_INJECT_CHARS minus the RECALL block bytes this turn).
      // The RECALL block is never truncated; the advisory may be truncated or
      // dropped (redacted local reason), never round-tripped to the daemon.
      if (served.rule_served === true && typeof served.rule_advisory === "string") {
        const remaining = MAX_INJECT_CHARS - injectedChars
        const advisory = buildAdvisoryInjection(served.rule_advisory, remaining)
        if (advisory.block === null) {
          debugLog("rules advisory dropped: remaining capacity exhausted", { sessionID, remaining })
        } else {
          event.system.push({ type: "text", text: advisory.block })
          if (advisory.truncated) {
            debugLog("rules advisory truncated (rule_partial=true)", { sessionID })
          }
        }
      }
      // items empty ∧ enabled ∧ not consumed: keep the arm — a fresh pull can
      // still consume the surviving slot (D8).
      // B2.12: one observability line per pending-recall poll outcome.
      if (DEBUG) {
        debugLog("recall-pending poll", {
          sessionID,
          candidatesAboveFloor: pollCandidates(served),
          injectedChars,
          slotConsumed: served.slot_consumed === true,
          armCleared: !pendingPull.has(sessionID),
        })
      }
    }
  } catch (err) {
    console.debug("mnemoseed-local: session context hook failed:", err)
    debugLog("session context hook failed", { sessionID, error: String(err) })
  }
}

// ---- B2.2 crash durability (PRD-B2.2, single mechanism): the host persists
// the full session history itself, so crash recovery = replay the missing
// tail from the host session read into the same ingest lane. Watermarks live
// in one deletable file family `hook-watermarks*.json`: the legacy
// `hook-watermarks.json` (read-only for new code) plus one exclusive
// per-process shard `hook-watermarks.<pid>.<uuid>.json`. The overlap margin
// feeds the daemon's near-dup absorb (repeats are absorbed by design).
const WATERMARKS_LEGACY_BASENAME = "hook-watermarks.json"
const REPLAY_OVERLAP_MS = 30000
const WATERMARK_SHARD_GC_MAX_AGE_MS = 24 * 60 * 60 * 1000
const WATERMARK_SHARD_GC_MAX_DELETE = 20
const WATERMARK_TMP_GC_MAX_DELETE = 20
// Age-based sweep for stale watermark artifacts a crashed instance
// left behind. The legacy `hook-watermarks.json.<Date.now>.tmp` family is not
// matched by the own-prefix or crash-tmp sweeps above, so it accumulated
// unbounded. TTL = 7 days: far longer
// than any in-flight atomic write, so a live persist's tmp is never eligible.
// Guarded to at most one directory scan per interval; the first persist of a
// process sweeps immediately (last-sweep clock starts at 0).
const WATERMARK_STALE_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000
const WATERMARK_STALE_SWEEP_INTERVAL_MS = 60 * 60 * 1000
const WATERMARK_STALE_SWEEP_MAX_DELETE = 50
const WATERMARK_PERSIST_RETRY_MAX = 5
const WATERMARK_PERSIST_RETRY_BASE_MS = 10
// Bounded follow-up writes when a note lands mid-cycle (IMPORTANT-5): the
// same serialized persist re-snapshots at most this many extra times. Notes
// arriving during the final write stay cached for the next cadence persist
// (the existing at-most-one-turn boundary).
const WATERMARK_DIRTY_FOLLOWUP_MAX = 2

const WATERMARK_SHARD_UUID: string = (() => {
  try {
    return randomUUID()
  } catch {
    return `${Date.now()}-${Math.floor(Math.random() * 1000000000)}`
  }
})()
const WATERMARK_SHARD_PID: number =
  typeof process !== "undefined" && typeof process.pid === "number" ? process.pid : 0
const WATERMARK_SHARD_BASENAME = `hook-watermarks.${WATERMARK_SHARD_PID}.${WATERMARK_SHARD_UUID}.json`
const WATERMARK_SHARD_PATH: string = join(DATA_DIR, WATERMARK_SHARD_BASENAME)
let watermarkTmpCounter = 0
let watermarkRenameFault: "off" | "once" | "always" = "off"
let watermarkUnlinkFault: "off" | "once" | "always" = "off"
let watermarkLivenessFault: "off" | "dead" = "off"
// Last-run clock for the stale-tmp sweep guard (0 => first persist
// of the process sweeps immediately).
let watermarkStaleSweepLastAt = 0
let persistInnerActive = 0
let persistInnerMaxActive = 0
// Monotonic edit counter: every accepted watermark advance bumps it, so a
// persist parked inside its write window can detect a newer value.
let watermarkRevision = 0
// One-shot test barrier parked between payload snapshot and write.
let watermarkIoBarrierArmed = false
let watermarkIoBarrierHit = false
let watermarkIoBarrierWaiters: Array<() => void> = []
let watermarkIoBarrierRelease: () => void = () => {}
let watermarkIoBarrierGate: Promise<void> = Promise.resolve()

const reconciledSessions = new Map<string, true>()
let watermarksCache: Record<string, number> | null = null
// Pre-load accumulation: ack callbacks may fire before the first lazy load.
// Valid early notes wait here in a null-prototype map; the first load folds
// disk maxima into this same map instead of replacing it, so no acked turn
// is ever dropped by load ordering.
let pendingWatermarks: Record<string, number> | null = null
let persistChain: Promise<void> = Promise.resolve()

function isValidWatermarkValue(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
}

function parseShardPid(basename: string): number | null {
  const match = /^hook-watermarks\.(\d+)\.([0-9a-fA-F-]{8,})\.json$/.exec(basename)
  if (!match) return null
  const pid = Number(match[1])
  if (!Number.isInteger(pid) || pid <= 0) return null
  return pid
}

function isShardBasename(basename: string): boolean {
  return parseShardPid(basename) !== null
}

function classifyPid(pid: number): "dead" | "alive" | "unknown" {
  if (watermarkLivenessFault === "dead") return "dead"
  try {
    process.kill(pid, 0)
    return "alive"
  } catch (error: any) {
    const code = error?.code
    if (code === "ESRCH") return "dead"
    if (code === "EPERM") return "alive"
    return "unknown"
  }
}

function isTransientPersistError(error: any): boolean {
  const code = error?.code
  return code === "EPERM" || code === "EACCES" || code === "EBUSY" || code === "ENOENT"
}

function delayMs(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function watermarkOwnedTmpPath(): string {
  watermarkTmpCounter += 1
  return join(
    DATA_DIR,
    `.${WATERMARK_SHARD_BASENAME}.tmp.${WATERMARK_SHARD_UUID}.${watermarkTmpCounter}`,
  )
}

function watermarkOwnedTmpPrefix(): string {
  return `.${WATERMARK_SHARD_BASENAME}.tmp.`
}

// Exact-format stale tmp from any crashed instance:
// .hook-watermarks.<pid>.<uuid>.json.tmp.<uuid>.<counter>
const WATERMARK_CRASH_TMP_RE =
  /^\.hook-watermarks\.([0-9]+)\.[0-9a-fA-F-]{8,}\.json\.tmp\.[0-9a-fA-F-]{8,}\.[0-9]+$/

async function watermarkUnlink(path: string): Promise<void> {
  if (watermarkUnlinkFault === "once" || watermarkUnlinkFault === "always") {
    if (watermarkUnlinkFault === "once") watermarkUnlinkFault = "off"
    const fault: any = new Error(`EPERM: operation not permitted, unlink '${path}'`)
    fault.code = "EPERM"
    throw fault
  }
  await unlink(path)
}

async function sweepOwnedTmps(limit: number): Promise<number> {
  // Same-instance recovery: a failed immediate unlink leaves an owned tmp
  // behind; the next serialized persist sweeps the exact own prefix. Bounded
  // and best-effort — failures stay for the persist after next.
  let entries: string[]
  try {
    entries = await readdir(DATA_DIR)
  } catch {
    return 0
  }
  const prefix = watermarkOwnedTmpPrefix()
  let removed = 0
  for (const name of entries) {
    if (removed >= limit) break
    if (!name.startsWith(prefix)) continue
    try {
      await watermarkUnlink(join(DATA_DIR, name))
      removed += 1
    } catch {
      // best-effort cleanup only
    }
  }
  if (removed > 0) debugLog("watermark own tmp sweep", { removed })
  return removed
}

function isWatermarkTmpArtifact(name: string): boolean {
  // Only the watermark family's atomic-write leftovers are eligible: the
  // legacy `hook-watermarks.json.<Date.now>.tmp`, this process's own tmp
  // prefix, and the exact crash-tmp format. Unrelated tools' tmps never match.
  if (name.startsWith(`${WATERMARKS_LEGACY_BASENAME}.`) && name.endsWith(".tmp")) return true
  if (name.startsWith(watermarkOwnedTmpPrefix())) return true
  return WATERMARK_CRASH_TMP_RE.test(name)
}

async function sweepStaleWatermarkArtifacts(force: boolean): Promise<number> {
  // Age-based cleanup of watermark artifacts a crashed/killed
  // instance left behind. This is a weaker-coverage backstop relative to
  // collectWatermarkGarbage (dead PID + 24h + valid-content for shards and
  // crash-tmps): it catches the legacy `hook-watermarks.json.*.tmp` family that
  // the own-prefix and crash-tmp sweeps never match, plus a coarse 7-day
  // backstop for tmp artifacts whose owner PID can no longer be classified
  // (a live atomic write never spans 7 days). Best-effort and bounded. The per-process interval guard makes the directory scan at most
  // hourly per process (the first persist of a process, last=0, sweeps
  // immediately).
  const now = Date.now()
  if (
    !force &&
    watermarkStaleSweepLastAt !== 0 &&
    now - watermarkStaleSweepLastAt < WATERMARK_STALE_SWEEP_INTERVAL_MS
  ) {
    return 0
  }
  watermarkStaleSweepLastAt = now
  let entries: string[]
  try {
    entries = await readdir(DATA_DIR)
  } catch {
    return 0
  }
  let removed = 0
  for (const name of entries) {
    if (removed >= WATERMARK_STALE_SWEEP_MAX_DELETE) break
    if (name === WATERMARK_SHARD_BASENAME) continue
    const isTmp = isWatermarkTmpArtifact(name)
    if (!isTmp && !isShardBasename(name)) continue
    const full = join(DATA_DIR, name)
    let mtimeMs: number
    try {
      mtimeMs = (await stat(full)).mtimeMs
    } catch {
      continue
    }
    if (now - mtimeMs <= WATERMARK_STALE_MAX_AGE_MS) continue
    if (!isTmp) {
      // shard: only ever delete a conclusively dead owner's file — never the
      // 7-day age alone (a paused/long-lived owner may still hold its shard).
      // Corrupt bytes are preserved, matching collectWatermarkGarbage's
      // content-validity discipline.
      const pid = parseShardPid(name)
      if (pid === null || classifyPid(pid) !== "dead") continue
      let parsed: unknown
      try {
        parsed = JSON.parse(await readFile(full, "utf8"))
      } catch {
        continue
      }
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) continue
      let hasInvalid = false
      for (const value of Object.values(parsed as Record<string, unknown>)) {
        if (!isValidWatermarkValue(value)) {
          hasInvalid = true
          break
        }
      }
      if (hasInvalid) continue
    }
    try {
      await watermarkUnlink(full)
      removed += 1
    } catch {
      // best-effort cleanup only
    }
  }
  if (removed > 0) debugLog("watermark stale artifact sweep", { removed })
  return removed
}

function armWatermarkIoBarrier(): void {
  watermarkIoBarrierArmed = true
  watermarkIoBarrierHit = false
  watermarkIoBarrierGate = new Promise<void>((resolve) => {
    watermarkIoBarrierRelease = resolve
  })
}

async function maybeHoldWatermarkIoBarrier(): Promise<void> {
  if (!watermarkIoBarrierArmed) return
  watermarkIoBarrierArmed = false
  watermarkIoBarrierHit = true
  for (const waiter of watermarkIoBarrierWaiters.splice(0)) waiter()
  await watermarkIoBarrierGate
}

async function readMergedWatermarksFromDisk(prelisted?: string[]): Promise<Record<string, number>> {
  const merged: Record<string, number> = {}
  let entries: string[]
  if (prelisted !== undefined) {
    entries = [...prelisted]
  } else {
    try {
      entries = await readdir(DATA_DIR)
    } catch {
      return merged
    }
  }
  entries.sort()
  for (const name of entries) {
    if (name.includes(".tmp.")) continue
    if (name !== WATERMARKS_LEGACY_BASENAME && !isShardBasename(name)) continue
    const full = join(DATA_DIR, name)
    let raw: string
    try {
      raw = await readFile(full, "utf8")
    } catch {
      continue
    }
    let parsed: unknown
    try {
      parsed = JSON.parse(raw)
    } catch {
      let mtime: number | null = null
      try {
        mtime = (await stat(full)).mtimeMs
      } catch {
        mtime = null
      }
      debugLog("watermark snapshot skipped: invalid file", {
        path: full,
        size: raw.length,
        mtime,
      })
      continue
    }
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      let mtime: number | null = null
      try {
        mtime = (await stat(full)).mtimeMs
      } catch {
        mtime = null
      }
      debugLog("watermark snapshot skipped: invalid file", {
        path: full,
        size: raw.length,
        mtime,
      })
      continue
    }
    let invalidKeys = 0
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (!isValidWatermarkValue(value)) {
        invalidKeys += 1
        continue
      }
      const prev = merged[key] ?? 0
      if (value > prev) merged[key] = value
    }
    if (invalidKeys > 0) {
      debugLog("watermark snapshot skipped invalid keys", { path: full, invalidKeys })
    }
  }
  return merged
}

async function loadWatermarks(): Promise<Record<string, number>> {
  if (watermarksCache !== null) return watermarksCache
  let disk: Record<string, number> = {}
  try {
    disk = await readMergedWatermarksFromDisk()
  } catch {
    // Missing/corrupt files degrade to "no marks" — never a main-lane fault.
    disk = {}
  }
  if (pendingWatermarks !== null) {
    for (const [key, value] of Object.entries(disk)) {
      const prev = pendingWatermarks[key] ?? 0
      if (value > prev) pendingWatermarks[key] = value
    }
    watermarksCache = pendingWatermarks
    pendingWatermarks = null
  } else {
    watermarksCache = disk
  }
  return watermarksCache
}

function noteWatermark(sessionID: string, tsSeconds: number): void {
  // ACK-clock only (B2.2 BLOCKER): callers reach here exclusively through
  // post()'s 2xx branch, so the mark can never outrun the daemon's receipt.
  // Only finite nonnegative timestamps advance the clock — NaN, Infinity and
  // negatives are rejected at the entry, matching the merge-time value gate.
  if (!sessionID || !isValidWatermarkValue(tsSeconds)) return
  if (watermarksCache === null || typeof watermarksCache !== "object") {
    if (pendingWatermarks === null) pendingWatermarks = Object.create(null)
    const prev = pendingWatermarks[sessionID] ?? 0
    if (tsSeconds > prev) {
      pendingWatermarks[sessionID] = tsSeconds
      watermarkRevision += 1
    }
    return
  }
  const prev = watermarksCache[sessionID] ?? 0
  if (tsSeconds > prev) {
    watermarksCache[sessionID] = tsSeconds
    watermarkRevision += 1
  }
}

async function watermarkRenameWithFault(tmp: string, target: string): Promise<void> {
  if (watermarkRenameFault === "once" || watermarkRenameFault === "always") {
    if (watermarkRenameFault === "once") watermarkRenameFault = "off"
    const fault: any = new Error(`EPERM: operation not permitted, rename '${tmp}' -> '${target}'`)
    fault.code = "EPERM"
    throw fault
  }
  await rename(tmp, target)
}

async function collectWatermarkGarbage(prelisted?: string[]): Promise<void> {
  let entries: string[]
  if (prelisted !== undefined) {
    entries = [...prelisted]
  } else {
    try {
      entries = await readdir(DATA_DIR)
    } catch {
      return
    }
  }
  entries.sort()
  const now = Date.now()
  const candidates: string[] = []
  const tmpCandidates: string[] = []
  for (const name of entries) {
    if (name.includes(".tmp.")) {
      // Cross-instance stale tmp recovery only: exact crash-tmp format older
      // than 24h whose encoded PID is conclusively ESRCH-dead. Legacy
      // Date.now tmps, unrelated names, and live/ambiguous tmps are never
      // touched here — same-instance leftovers are swept by sweepOwnedTmps.
      if (!WATERMARK_CRASH_TMP_RE.test(name)) continue
      if (tmpCandidates.length >= WATERMARK_TMP_GC_MAX_DELETE) continue
      const pidMatch = /^\.hook-watermarks\.([0-9]+)\./.exec(name)
      const pid = pidMatch ? Number(pidMatch[1]) : NaN
      if (!Number.isInteger(pid) || pid <= 0) continue
      const full = join(DATA_DIR, name)
      let mtimeMs: number
      try {
        mtimeMs = (await stat(full)).mtimeMs
      } catch {
        continue
      }
      if (now - mtimeMs <= WATERMARK_SHARD_GC_MAX_AGE_MS) continue
      if (classifyPid(pid) !== "dead") continue
      tmpCandidates.push(full)
      continue
    }
    if (name === WATERMARKS_LEGACY_BASENAME) continue
    if (name === WATERMARK_SHARD_BASENAME) continue
    if (!isShardBasename(name)) continue
    const full = join(DATA_DIR, name)
    let mtimeMs: number
    try {
      mtimeMs = (await stat(full)).mtimeMs
    } catch {
      continue
    }
    if (now - mtimeMs <= WATERMARK_SHARD_GC_MAX_AGE_MS) continue
    const pid = parseShardPid(name)
    if (pid === null) continue
    if (classifyPid(pid) !== "dead") continue
    let raw: string
    try {
      raw = await readFile(full, "utf8")
    } catch {
      continue
    }
    let parsed: unknown
    try {
      parsed = JSON.parse(raw)
    } catch {
      debugLog("watermark GC skipped corrupt file", { path: full })
      continue
    }
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      debugLog("watermark GC skipped corrupt file", { path: full })
      continue
    }
    let hasInvalid = false
    for (const value of Object.values(parsed as Record<string, unknown>)) {
      if (!isValidWatermarkValue(value)) {
        hasInvalid = true
        break
      }
    }
    if (hasInvalid) {
      debugLog("watermark GC skipped file with invalid keys", { path: full })
      continue
    }
    candidates.push(full)
    if (candidates.length >= WATERMARK_SHARD_GC_MAX_DELETE) break
  }
  let deleted = 0
  for (const full of candidates.slice(0, WATERMARK_SHARD_GC_MAX_DELETE)) {
    try {
      await unlink(full)
      deleted += 1
    } catch (error) {
      debugLog("watermark GC delete failed", { path: full, error: String(error) })
    }
  }
  let tmpDeleted = 0
  for (const full of tmpCandidates.slice(0, WATERMARK_TMP_GC_MAX_DELETE)) {
    try {
      await unlink(full)
      tmpDeleted += 1
    } catch (error) {
      debugLog("watermark tmp GC delete failed", { path: full, error: String(error) })
    }
  }
  if (deleted > 0) debugLog("watermark GC deleted", { deleted })
  if (tmpDeleted > 0) debugLog("watermark tmp GC deleted", { tmpDeleted })
}

async function persistWatermarksInner(): Promise<void> {
  // No null-cache drop here: early notes may wait in the pending map and the
  // body loads (folding them) before writing.
  persistInnerActive += 1
  if (persistInnerActive > persistInnerMaxActive) persistInnerMaxActive = persistInnerActive
  try {
    await persistWatermarksBody()
  } finally {
    persistInnerActive -= 1
  }
}

async function writeOwnShardWithRetry(payload: string): Promise<boolean> {
  for (let attempt = 0; attempt < WATERMARK_PERSIST_RETRY_MAX; attempt += 1) {
    const tmp = watermarkOwnedTmpPath()
    try {
      await writeFile(tmp, payload, "utf8")
    } catch (error) {
      try {
        await watermarkUnlink(tmp)
      } catch {
        // best-effort cleanup only
      }
      if (!isTransientPersistError(error) || attempt === WATERMARK_PERSIST_RETRY_MAX - 1) {
        console.debug("mnemoseed-local: watermark persist failed:", error)
        debugLog("watermark persist failed", { error: String(error) })
        return false
      }
      debugLog("watermark persist retry", { attempt: attempt + 1 })
      await delayMs(Math.min(100, WATERMARK_PERSIST_RETRY_BASE_MS * 2 ** attempt))
      continue
    }
    try {
      await watermarkRenameWithFault(tmp, WATERMARK_SHARD_PATH)
      return true
    } catch (error) {
      try {
        await watermarkUnlink(tmp)
      } catch {
        // best-effort cleanup only
      }
      if (!isTransientPersistError(error) || attempt === WATERMARK_PERSIST_RETRY_MAX - 1) {
        console.debug("mnemoseed-local: watermark persist failed:", error)
        debugLog("watermark persist failed", { error: String(error) })
        return false
      }
      debugLog("watermark persist retry", { attempt: attempt + 1 })
      await delayMs(Math.min(100, WATERMARK_PERSIST_RETRY_BASE_MS * 2 ** attempt))
    }
  }
  return false
}

async function persistWatermarksBody(): Promise<void> {
  if (watermarksCache === null) {
    try {
      await loadWatermarks()
    } catch {
      // fail-open: without a cache there is nothing to write
    }
  }
  if (watermarksCache === null) return
  try {
    await mkdir(DATA_DIR, { recursive: true })
  } catch (error) {
    console.debug("mnemoseed-local: watermark persist failed:", error)
    debugLog("watermark persist failed", { error: String(error) })
    return
  }
  let entries: string[] = []
  try {
    entries = await readdir(DATA_DIR)
  } catch {
    entries = []
  }
  try {
    await sweepOwnedTmps(WATERMARK_SHARD_GC_MAX_DELETE)
  } catch (error) {
    console.debug("mnemoseed-local: watermark tmp sweep failed:", error)
  }
  for (let cycle = 0; ; cycle += 1) {
    try {
      entries = await readdir(DATA_DIR)
    } catch {
      // keep the previous listing on failure
    }
    try {
      const disk = await readMergedWatermarksFromDisk(entries)
      for (const [key, value] of Object.entries(disk)) {
        const prev = watermarksCache[key] ?? 0
        if (value > prev) watermarksCache[key] = value
      }
    } catch (error) {
      console.debug("mnemoseed-local: watermark merge failed:", error)
    }
    const revision = watermarkRevision
    const payload = JSON.stringify(watermarksCache)
    try {
      await maybeHoldWatermarkIoBarrier()
    } catch {
      // barrier wait is best-effort; a fault must not lose the write
    }
    if (!(await writeOwnShardWithRetry(payload))) return
    if (watermarkRevision === revision || cycle >= WATERMARK_DIRTY_FOLLOWUP_MAX) break
    debugLog("watermark follow-up flush", { cycle: cycle + 1 })
  }
  try {
    await collectWatermarkGarbage(entries)
  } catch (error) {
    console.debug("mnemoseed-local: watermark GC failed:", error)
  }
  // Fold-before-delete holds — every shard's keys were merged into
  // the own shard above, so an old dead-owner shard is safe to reap. The
  // legacy `.tmp` family has no keys and is reaped by age alone.
  try {
    await sweepStaleWatermarkArtifacts(false)
  } catch (error) {
    console.debug("mnemoseed-local: watermark stale sweep failed:", error)
  }
}

async function persistWatermarks(): Promise<void> {
  const run = persistChain.then(() => persistWatermarksInner())
  persistChain = run.catch((error: unknown) => {
    console.debug("mnemoseed-local: watermark persist chain failed:", error)
  })
  try {
    await run
  } catch (error) {
    console.debug("mnemoseed-local: watermark persist failed:", error)
    debugLog("watermark persist failed", { error: String(error) })
  }
}

function assistantContentText(content: unknown): string {
  if (!Array.isArray(content)) return ""
  return content
    .filter((part) => part && part.type === "text" && typeof part.text === "string")
    .map((part) => String(part.text))
    .join("\n")
    .trim()
}

async function readSessionContext(ctx: any, sessionID: string): Promise<any[] | null> {
  // V2 SDK: the ctx.session read ({ sessionID }) lists the session's active
  // messages — user text on the message, assistant text/tool parts in
  // the content array. The call is timeout-raced so a hung SDK promise never
  // leaks (the v1 fetches carried the same bound).
  if (typeof ctx?.session?.context !== "function") return null
  try {
    const response: any = await Promise.race([
      ctx.session.context({ sessionID }),
      new Promise((_resolve, reject) =>
        setTimeout(() => reject(new Error("session context fetch timeout")), FETCH_TIMEOUT_MS),
      ),
    ])
    const entries = Array.isArray(response?.data) ? response.data : response
    return Array.isArray(entries) ? entries : null
  } catch (error) {
    console.debug("mnemoseed-local: session context fetch failed:", error)
    debugLog("session context fetch failed", { sessionID, error: String(error) })
    return null
  }
}

function modelRefOf(value: unknown): JsonRecord | undefined {
  if (value === null || typeof value !== "object") return undefined
  const ref = value as JsonRecord
  if (typeof ref.providerID !== "string" && typeof ref.id !== "string") return undefined
  return ref
}

function modelIdOfRef(ref: JsonRecord | undefined): string | undefined {
  const provider = typeof ref?.providerID === "string" ? ref.providerID : ""
  const model = typeof ref?.id === "string" ? ref.id : ""
  if (provider && model) return `${provider}/${model}`
  if (model) return model
  return undefined
}

function sessionIdOfEvent(event: any): string {
  const data = event?.data ?? {}
  return typeof data.sessionID === "string" ? data.sessionID : ""
}

// opencode fires session.idle after EVERY completed reply — idle means the
// agent went quiet, NOT that the conversation ended (dogfood 2026-08-19:
// mapping idle -> /session/end settled the session at the first reply; all
// later ingest then answered 409 and was swallowed silently). Flush closes
// and drains the in-flight turn while keeping the session ingestable.
function flushSession(sessionID: string): void {
  if (!sessionID) return
  post("/flush", { session_id: sessionID, profile_id: PROFILE_ID })
}

function settle(sessionID: string): void {
  if (!sessionID) return
  if (seen(settledSessions, sessionID)) return
  post("/session/end", {
    session_id: sessionID,
    profile_id: PROFILE_ID,
    ts: Date.now() / 1000,
  })
}

function scheduleRecovery(sessionID: string): () => void {
  // nack: a rejected/lost ingest re-arms reconciliation for this session —
  // the next event replays from the last ACKED mark, so an outage hole can
  // never be leapfrogged by a later acked turn (re-review IMPORTANT-NEW-1).
  return () => {
    reconciledSessions.delete(sessionID)
  }
}

function postUserIngest(
  sessionID: string,
  text: string,
  ts: number,
  raw: JsonRecord,
  agent?: string,
): void {
  // B2.1 T2: posting a user prompt ARMS the mid-session pending-recall pull;
  // the daemon's 2xx is the ACK (ack-implies-ready — the ingest handler parks
  // the focal slot before answering). A rejected/nacked prompt stays armed but
  // un-acked: the SessionContext handler cannot pull a slot that never existed.
  const pull = pendingPull.get(sessionID) ?? { armed: false, acked: false }
  pull.armed = true
  pull.acked = false
  pendingPull.set(sessionID, pull)
  const body: JsonRecord = {
    host: HOST_ID,
    event: "user_prompt",
    session_id: sessionID,
    profile_id: PROFILE_ID,
    ts,
    content: { text },
    raw,
  }
  // B2.9: the canonical `agent` field anchors the daemon's turn routing
  // (agent-bound profile routing). The V2 host has no per-message agent; the
  // session-level tracker supplies it live, and an untracked session stays
  // honestly unattributed.
  if (agent) body.agent = agent
  const spid = parentIdOfSessionID(sessionParentIds, sessionID)
  if (spid !== null) body.session_parent_id = spid
  post(
    "/ingest",
    body,
    () => {
      noteWatermark(sessionID, ts)
      armCaptureSignal(sessionID)
      const armed = pendingPull.get(sessionID)
      if (armed !== undefined) armed.acked = true
    },
    scheduleRecovery(sessionID),
  )
}

function postAssistantIngest(
  sessionID: string,
  messageID: string,
  modelId: string | undefined,
  text: string,
  ts?: number,
): void {
  const stamp = ts ?? Date.now() / 1000
  const content: JsonRecord = { text }
  if (modelId) content.model_id = modelId
  const astBody: JsonRecord = {
      host: HOST_ID,
      event: "assistant_message",
      session_id: sessionID,
      profile_id: PROFILE_ID,
      ts: stamp,
      content,
      raw: { messageID },
    }
  const astSpid = parentIdOfSessionID(sessionParentIds, sessionID)
  if (astSpid !== null) astBody.session_parent_id = astSpid
  post(
    "/ingest",
    astBody,
    () => {
      noteWatermark(sessionID, stamp)
      armCaptureSignal(sessionID)
    },
    () => {
      // failure: the fingerprint was marked at issue — roll it back and
      // re-arm reconciliation; the un-advanced watermark makes the next
      // reconcile replay the turn from the host's own session store.
      if (messageID) sentAssistant.delete(`${sessionID}:${messageID}`)
      scheduleRecovery(sessionID)()
    },
  )
  // B2.1 T3 consumption guard: the reply text just left the host — run the
  // citation check on EVERY ingest of an assistant turn (live, sweep, replay).
  noteConsumption(sessionID, text)
}

function postToolIngest(
  sessionID: string,
  toolName: string,
  args: JsonRecord,
  output: string,
  ts: number,
  raw: JsonRecord,
): void {
  const toolBody: JsonRecord = {
      host: HOST_ID,
      event: "tool_use",
      session_id: sessionID,
      profile_id: PROFILE_ID,
      ts,
      content: { tool_name: toolName, input: args, output },
      raw,
    }
  const toolSpid = parentIdOfSessionID(sessionParentIds, sessionID)
  if (toolSpid !== null) toolBody.session_parent_id = toolSpid
  post(
    "/ingest",
    toolBody,
    () => {
      noteWatermark(sessionID, ts)
      armCaptureSignal(sessionID)
    },
    scheduleRecovery(sessionID),
  )
}

function noteConsumption(sessionID: string, text: string): void {
  // B2.1 T3 (TA-6): only an assistant reply that actually CITES an injected
  // slice counts as consumption. The matcher normalization is collapse +
  // lowercase, no role-prefix strip (the reply text is raw). One reinforce
  // per chunk per session; the POST carries NO ack (a usage event is not
  // content — it never advances the replay watermark) and its failure is a
  // debug log only (never scheduleRecovery).
  const registry = injectedRegistry.get(sessionID)
  if (registry === undefined || registry.size === 0) return
  if (!text) return
  const normalized = String(text).replace(/\s+/g, " ").toLowerCase()
  let cited = citedChunks.get(sessionID)
  if (cited === undefined) {
    cited = new Set<string>()
    citedChunks.set(sessionID, cited)
  }
  const hits: string[] = []
  const consumed: ConsumptionEvidence[] = []
  for (const [needle, pairs] of registry) {
    if (!normalized.includes(needle)) continue
    const serveIds = new Set<string>()
    for (const serveId of pairs.values()) if (serveId) serveIds.add(serveId)
    const exact = serveIds.size === 1
    for (const [chunkId, serveId] of pairs) {
      if (cited.has(chunkId)) continue
      cited.add(chunkId)
      hits.push(chunkId)
      consumed.push({
        eventKind: "consumed_attested",
        evidenceId: chunkId,
        serveId: exact ? serveId : "",
        method: "citation_substring_v1",
        observedAt: Date.now() / 1000,
        needle,
      })
    }
  }
  if (hits.length === 0) return
  // NIT-1: batch to the daemon's 64-id cap (REINFORCE_BATCH_SIZE) — one post
  // per batch, so an overflow can never 422 the whole cited set at once.
  for (let i = 0; i < hits.length; i += REINFORCE_BATCH_SIZE) {
    const batch = hits.slice(i, i + REINFORCE_BATCH_SIZE)
    post("/memory/reinforce", { profile_id: PROFILE_ID, chunk_ids: batch }, undefined, () =>
      debugLog("reinforce POST failed", { sessionID, hits: batch }),
    )
  }
  if (consumed.length > 0) postConsumption(sessionID, consumed)
}

// Per-session FIFO task chain (B2.2 BLOCKER): turn boundaries at the daemon
// are cut on ARRIVAL order, so every lane that posts turn CONTENT for one
// session — live ingest, crash replay — is serialized through one promise
// chain. The replay leg is enqueued at the session's first event and
// therefore lands strictly before that session's live posts; the hook
// handlers themselves still await nothing on the hot path.
const sessionChains = new Map<string, Promise<void>>()

function enqueueForSession(sessionID: string, task: () => unknown): void {
  const chain = sessionChains.get(sessionID) ?? Promise.resolve()
  const next = chain
    .then(() => task())
    .then(() => undefined)
    .catch((error: unknown) => console.debug("mnemoseed-local: session chain task failed:", error))
  sessionChains.set(sessionID, next)
}

// B2.2 T2: crash-resume reconciliation. Runs ONCE per session per plugin
// process, lazily at the session's first event — never eagerly scanning the
// host. Replays the tail after (watermark - overlap) from the host's own
// persisted history through the SAME ingest lane; the overlap rides the
// daemon's near-dup absorb. A session with NO watermark predates the feature
// (or lost the file): skip replaying whole histories — its already-drained
// turns live in the daemon's store, and the FIRST acked turn from now on
// writes the watermark that makes the NEXT crash recoverable (KISS boundary;
// the skip decision is logged in the debug lane, not silent).
async function reconcileSession(ctx: any, sessionID: string): Promise<void> {
  if (!sessionID) return
  if (reconciledSessions.has(sessionID)) return
  if (Date.now() < outageCooldownUntil) return
  try {
    const marks = await loadWatermarks()
    const mark = marks[sessionID]
    if (typeof mark !== "number") {
      debugLog("reconcile skipped: no watermark", { sessionID })
      noteWatermark(sessionID, Date.now() / 1000)
      reconciledSessions.set(sessionID, true)
      return
    }
    const entries = await readSessionContext(ctx, sessionID)
    if (entries === null) return // stays unflagged: retried at the next event
    // The V2 read is compaction-bounded (only messages after the last
    // compaction): the replay window is min(watermark - overlap, the
    // compaction boundary). A daemon outage spanning that boundary loses the
    // pre-compaction unacked tail — logged so the loss is never silent.
    debugLog("reconcile window is compaction-bounded", { sessionID })
    const sinceSeconds = mark - REPLAY_OVERLAP_MS / 1000
    for (const message of entries) {
      const createdS =
        typeof message?.time?.created === "number" ? message.time.created / 1000 : undefined
      const completedS =
        typeof message?.time?.completed === "number" ? message.time.completed / 1000 : undefined
      if (message?.type === "user" && createdS !== undefined && createdS > sinceSeconds) {
        const text = typeof message?.text === "string" ? String(message.text).trim() : ""
        if (text) {
          const raw: JsonRecord = { replayed: true }
          if (typeof message?.id === "string") raw.messageID = message.id
          postUserIngest(sessionID, text, createdS, raw)
        }
      } else if (message?.type === "assistant" && completedS !== undefined && completedS > sinceSeconds) {
        const text = assistantContentText(message?.content)
        const messageID = typeof message?.id === "string" ? message.id : ""
        // The live lane (step boundary handler) owns a fingerprint the moment
        // it touches the message — replay defers to it.
        if (text && !(messageID && seen(sentAssistant, `${sessionID}:${messageID}`))) {
          postAssistantIngest(
            sessionID,
            messageID,
            modelIdOfRef(modelRefOf(message?.model)),
            text,
            completedS,
          )
        }
        if (Array.isArray(message?.content)) {
          for (const part of message.content) {
            if (part && part.type === "tool") {
              const args =
                part.state?.input && typeof part.state.input === "object"
                  ? (part.state.input as JsonRecord)
                  : {}
              postToolIngest(
                sessionID,
                String(part.name ?? "tool"),
                args,
                stringifyReplayedToolOutput(part),
                completedS,
                { replayed: true },
              )
            }
          }
        }
      }
    }
    reconciledSessions.set(sessionID, true)
  } catch (error) {
    console.debug("mnemoseed-local: reconcile failed:", error)
    debugLog("session reconcile failed", { sessionID, error: String(error) })
  }
}

function truncateToolOutput(text: string): string {
  if (text.length > MAX_TOOL_OUTPUT_CHARS) {
    return `${text.slice(0, MAX_TOOL_OUTPUT_CHARS)}\n[... truncated at ${MAX_TOOL_OUTPUT_CHARS} chars]`
  }
  return text
}

function stringifyReplayedToolOutput(part: any): string {
  // V2 replayed tool parts carry state.content (text/file items) or an error
  // string — no raw output value like the v1 parts had.
  const state: any = part?.state
  const content = state?.content
  let text = ""
  if (typeof content === "string") text = content
  else if (Array.isArray(content)) {
    text = content
      .filter((item: any) => item && item.type === "text" && typeof item.text === "string")
      .map((item: any) => String(item.text))
      .join("\n")
  }
  if (!text && state?.error !== undefined && state?.error !== null) text = String(state.error)
  return truncateToolOutput(text)
}

// ---- project-binding gate (launch-root verification). Under an explicit
// profile env the plugin verifies ONCE, at setup, that the location it loaded
// for is a root bound to that profile. This host supplies no per-event cwd,
// so the honest capability line is launch-root-only. A conflicting binding, a
// location outside every bound root, or an unreadable registry disables the
// whole bundle for this instance (console.error refusal with restart
// instructions) — never a silent namespace switch, never a crash.
const BINDINGS_FILENAME = "project-bindings.json"
const BINDING_RESTART_INSTRUCTION =
  "restart the host with 'mnemoseed-local project run --root <project> -- <host argv>' " +
  "so the root and the profile stay pinned together"
const BINDING_UNSUPPORTED_SUFFIX =
  "this instance is recorded unsupported for the project binding"

type BindingEntry = { project_root: string; profile_id: string }

function foldRoot(path: string): string {
  return process.platform === "win32" ? path.replace(/\//g, "\\").toLowerCase() : path
}

function isUnderRoot(root: string, directory: string): boolean {
  const base = foldRoot(root)
  const child = foldRoot(directory)
  return child === base || child.startsWith(base + sep)
}

function bindingRefusal(directory: string): string | null {
  // The profile VALUE is always the env selection; the registry only refuses
  // inconsistencies. No env var, no registry file: legacy behavior, unbound.
  const profile = (process.env.MNEMOSEED_LOCAL_PROFILE_ID || "").trim()
  if (!profile) return null
  const bindings: BindingEntry[] = []
  try {
    const home = process.env.MNEMOSEED_LOCAL_HOME || join(homedir(), ".mnemoseed-local")
    const parsed: any = JSON.parse(readFileSync(join(home, BINDINGS_FILENAME), "utf8"))
    if (
      parsed === null ||
      typeof parsed !== "object" ||
      parsed.version !== 1 ||
      !Array.isArray(parsed.bindings)
    ) {
      throw new Error("unsupported version or shape")
    }
    for (const entry of parsed.bindings) {
      if (
        entry === null ||
        typeof entry !== "object" ||
        typeof entry.project_root !== "string" ||
        typeof entry.profile_id !== "string"
      ) {
        throw new Error("malformed binding entry")
      }
      bindings.push({ project_root: entry.project_root, profile_id: entry.profile_id })
    }
  } catch (error: any) {
    if (error?.code === "ENOENT") return null
    const reason = String(error?.message ?? error)
    return `project binding registry is unreadable (${reason}); ${BINDING_RESTART_INSTRUCTION}; ${BINDING_UNSUPPORTED_SUFFIX}`
  }
  const roots = bindings
    .filter((entry) => entry.profile_id === profile)
    .map((entry) => entry.project_root)
  try {
    directory = realpathSync(directory)
  } catch {
    // the launch root of a running host is real; keep the raw spelling
  }
  const bound = roots.length > 0 ? `bound root(s) for ${profile}: ${roots.join(", ")}` : "no bound root"
  const exact = bindings.find((entry) => foldRoot(entry.project_root) === foldRoot(directory))
  if (exact !== undefined) {
    if (exact.profile_id === profile) return null
    return `cwd ${directory} is bound to profile ${exact.profile_id}, not the active profile ${profile}; ${bound}; ${BINDING_RESTART_INSTRUCTION}; ${BINDING_UNSUPPORTED_SUFFIX}`
  }
  if (roots.some((root) => isUnderRoot(root, directory))) return null
  if (roots.length === 0) return null
  return `cwd ${directory} does not match the bound project for the active profile ${profile}; ${bound}; ${BINDING_RESTART_INSTRUCTION}; ${BINDING_UNSUPPORTED_SUFFIX}`
}


// ---- V2 event-stream capture: assistant replies arrive as session.text.ended
// parts (one per text part, ordinal-keyed) and post at the step boundary. The
// stream carries no per-message model info, so the session's current model is
// tracked from session.created / session.model.selected for content.model_id.

function assistantPartKey(sessionID: string, messageID: string): string {
  return `${sessionID}:${messageID}`
}

function accumulateAssistantText(sessionID: string, messageID: string, ordinal: number, text: string): void {
  const key = assistantPartKey(sessionID, messageID)
  const parts = assistantTextParts.get(key) ?? new Map<number, string>()
  parts.set(ordinal, text)
  assistantTextParts.set(key, parts)
}

function assembledAssistantText(sessionID: string, messageID: string): string {
  const parts = assistantTextParts.get(assistantPartKey(sessionID, messageID))
  if (parts === undefined) return ""
  return Array.from(parts.entries())
    .sort(([left], [right]) => left - right)
    .map(([, text]) => text)
    .join("\n")
    .trim()
}

// B1 provider-failure nomination over the V2 shapes: the step/execution error
// payload leads; provider/model come from the tracked session model. The
// classifier (normalizeProviderStatus) stays fail-closed and unchanged.
function noteProviderFailureFromStep(sessionID: string, rawId: string, rawError: unknown): void {
  if (rawError === null || rawError === undefined) return
  const tracked = sessionModels.get(sessionID)
  // The error MESSAGE leads (it carries the quota/usage nuance the bare
  // numeric status cannot); the structured status is the fallback, mirroring
  // the v1 payload-leads contract.
  const statusRaw =
    (rawError as any)?.message ??
    (rawError as any)?.code ??
    (rawError as any)?.type ??
    (rawError as any)?.status ??
    rawError
  noteProviderFailure(
    sessionID,
    tracked?.providerID as string | undefined,
    tracked?.id as string | undefined,
    statusRaw,
    rawId,
    rawError,
  )
}

// The step boundary assembles and posts the accumulated reply text exactly
// once (the fingerprint also covers the replay lane). A failed step posts its
// partial text the same way — the error path still produced real content.
async function settleAssistantStep(event: any, failed: boolean): Promise<void> {
  const data: any = event?.data ?? {}
  const sessionID = String(data?.sessionID ?? "")
  const messageID = String(data?.assistantMessageID ?? "")
  if (!sessionID || !messageID) return
  // DEBUG: log the boundary shape for abort diagnosis
  if (DEBUG) {
    debugLog("assistant step shape", {
      sessionID,
      messageID,
      failed,
      finish: data?.finish,
      hasError: data?.error != null,
      error: data?.error ?? null,
    })
  }
  if (failed) noteProviderFailureFromStep(sessionID, messageID, data?.error)
  const text = assembledAssistantText(sessionID, messageID)
  assistantTextParts.delete(assistantPartKey(sessionID, messageID))
  if (!text) return
  const fingerprint = `${sessionID}:${messageID}`
  if (seen(sentAssistant, fingerprint)) return
  const createdMs = typeof event?.created === "number" ? event.created : Date.now()
  postAssistantIngest(sessionID, messageID, modelIdOfRef(sessionModels.get(sessionID)), text, createdMs / 1000)
}

async function onBusEvent(event: any): Promise<void> {
  try {
    const type = String(event?.type ?? "")
    const data: any = event?.data ?? {}
    const sessionID = typeof data?.sessionID === "string" ? data.sessionID : ""
    // B2.2: lazily reconcile this session once per plugin process (the
    // session's first event of any kind is the trigger), chained BEFORE the
    // event's own content posts so replayed turns land first.
    if (sessionID) enqueueForSession(sessionID, () => reconcileSession(pluginCtx, sessionID))
    switch (type) {
      case "session.created":
      case "session.forked": {
        if (sessionID) {
          const parentID = data?.parentID
          if (typeof parentID === "string" && parentID) sessionParentIds.set(sessionID, parentID)
          else if (!sessionParentIds.has(sessionID)) sessionParentIds.set(sessionID, null)
          const model = modelRefOf(data?.model)
          if (model) sessionModels.set(sessionID, model)
          const agent = data?.agent
          if (typeof agent === "string" && agent) sessionAgents.set(sessionID, agent)
        }
        break
      }
      case "session.agent.selected": {
        const agent = data?.agent
        if (sessionID && typeof agent === "string" && agent) sessionAgents.set(sessionID, agent)
        break
      }
      case "session.model.selected": {
        const model = modelRefOf(data?.model)
        if (sessionID && model) sessionModels.set(sessionID, model)
        break
      }
      case "session.text.ended": {
        const messageID = String(data?.assistantMessageID ?? "")
        const ordinal = typeof data?.ordinal === "number" ? data.ordinal : 0
        const text = typeof data?.text === "string" ? data.text : ""
        if (sessionID && messageID && text) accumulateAssistantText(sessionID, messageID, ordinal, text)
        break
      }
      case "session.step.ended": {
        enqueueForSession(sessionID, () => settleAssistantStep(event, false))
        break
      }
      case "session.step.failed": {
        enqueueForSession(sessionID, () => settleAssistantStep(event, true))
        break
      }
      case "session.idle":
      case "session.execution.failed": {
        // B1: execution failure may carry provider failure; nominate before flush
        if (type === "session.execution.failed") {
          noteProviderFailureFromStep(sessionID, sessionID, data?.error)
        }
        await persistWatermarks()
        enqueueForSession(sessionID, () => flushSession(sessionID))
        break
      }
      case "session.deleted": {
        // B2.1 T1/T2/T3 lifecycle cleanup: a settled session's injection
        // gate, consumption registry, cited set, pending-recall arm and T1
        // seen list are dropped with it.
        injectedSessions.delete(sessionID)
        reanchorState.delete(sessionID)
        injectedRegistry.delete(sessionID)
        citedChunks.delete(sessionID)
        pendingPull.delete(sessionID)
        t1InjectedChunkIds.delete(sessionID)
        firstCaptureSeen.delete(sessionID)
        lastVisibilityMode.delete(sessionID)
        sessionParentIds.delete(sessionID)
        sessionFirstMessages.delete(sessionID)
        sessionModels.delete(sessionID)
        sessionAgents.delete(sessionID)
        await persistWatermarks()
        enqueueForSession(sessionID, () => settle(sessionID))
        break
      }
      default:
        break
    }
  } catch (error) {
    console.debug("mnemoseed-local: event hook failed:", error)
  }
}

async function onSessionCompacting(event: any): Promise<void> {
  try {
    const sessionID = String(event?.sessionID ?? "")
    if (sessionID) post("/flush", { session_id: sessionID, profile_id: PROFILE_ID })
    void persistWatermarks()
  } catch (error) {
    console.debug("mnemoseed-local: session compaction hook failed:", error)
  }
}

function stringifyToolOutput(value: unknown): string {
  let text: string
  if (typeof value === "string") text = value
  else if (value === undefined || value === null) text = ""
  else {
    try {
      text = JSON.stringify(value)
    } catch {
      text = String(value)
    }
  }
  return truncateToolOutput(text)
}

// The V2 tool result carries content (text/file items) and optionally a raw
// output value; the error status carries the tool error instead.
function toolResultText(event: any): string {
  const result: any = event?.result
  if (event?.status === "error") return stringifyToolOutput(event?.error)
  if (result === null || result === undefined) return ""
  if (typeof result.output === "string") return result.output
  const content = result.content
  if (typeof content === "string") return content
  if (Array.isArray(content)) {
    return content
      .filter((item: any) => item && item.type === "text" && typeof item.text === "string")
      .map((item: any) => String(item.text))
      .join("\n")
  }
  return stringifyToolOutput(result)
}

async function onToolExecuteAfter(event: any): Promise<void> {
  try {
    const sessionID = String(event?.sessionID ?? "")
    if (!sessionID) return
    const args = event?.input && typeof event.input === "object" ? (event.input as JsonRecord) : {}
    const raw: JsonRecord = {}
    if (typeof event?.id === "string" && event.id) raw.callID = event.id
    const stamp = Date.now() / 1000
    const toolName = String(event?.tool ?? "")
    const output = toolResultText(event)
    enqueueForSession(sessionID, () => reconcileSession(pluginCtx, sessionID))
    enqueueForSession(sessionID, () => postToolIngest(sessionID, toolName, args, output, stamp, raw))
  } catch (error) {
    console.debug("mnemoseed-local: tool execute.after hook failed:", error)
  }
}

async function onPromptAdmitted(event: any): Promise<void> {
  try {
    const text = String(event?.prompt?.text ?? "").trim()
    if (!text) return
    const sessionID = String(event?.sessionID ?? "")
    if (!sessionID) return
    // Cache the first user prompt text as the session's resume_query
    if (!sessionFirstMessages.has(sessionID)) {
      sessionFirstMessages.set(sessionID, text)
    }
    const raw: JsonRecord = {}
    const messageID = event?.messageID
    if (typeof messageID === "string" && messageID) raw.messageID = messageID
    const stamp = Date.now() / 1000
    // B2.9: the session's agent at admission time is the agent this prompt is
    // admitted under — the daemon's agent-bound profile routing rides it. An
    // untracked session stays honestly unattributed.
    const agent = sessionAgents.get(sessionID)
    // B2.2 lazy reconcile: enqueued FIRST so the replayed host tail
    // reaches the daemon strictly before this session's live posts; both
    // legs are fire-and-forget for the handler (T4 hot-path red line).
    enqueueForSession(sessionID, () => reconcileSession(pluginCtx, sessionID))
    enqueueForSession(sessionID, () => postUserIngest(sessionID, text, stamp, raw, agent))
  } catch (error) {
    console.debug("mnemoseed-local: prompt hook failed:", error)
  }
}

// The V2 plugin definition. The loader validates the default export's
// "id" string + "setup" function and runs setup once with the plugin
// ctx; every registration rides it and the returned cleanup aborts
// the event subscription. The module stays dependency-free: Plugin.define()
// is the identity function, so the plain object literal is the definition.
let pluginCtx: any = undefined

export default {
  id: "mnemoseed-local",
  setup(ctx: any): () => void {
    // Single bundle switch: an explicit options.enabled === false registers
    // nothing — no hooks, no MCP injection (the V2 { package, options } entry).
    if (
      ctx?.options !== null &&
      typeof ctx?.options === "object" &&
      (ctx.options as JsonRecord)["enabled"] === false
    ) {
      return () => {}
    }
    const bindingRefusalText = bindingRefusal(String(ctx?.location?.directory ?? process.cwd()))
    if (bindingRefusalText !== null) {
      console.error(`mnemoseed-local: ${bindingRefusalText}`)
      return () => {}
    }
    pluginCtx = ctx

    // The prompt and SessionContext hooks are awaited by the host on the admission
    // and model-call paths — they must fail open like every sibling (the
    // handlers catch internally) and stay fire-and-forget on the daemon POSTs.
    // A failed registration (unknown hook designator on a drifted host) is
    // logged, never an unhandled rejection.
    const register = (lane: string, registration: Promise<unknown>): void => {
      void registration.catch((error: unknown) =>
        console.debug(`mnemoseed-local: ${lane} registration failed:`, error),
      )
    }
    register("prompt hook", ctx.session.hook("prompt", (event: any) => onPromptAdmitted(event)))
    register("context hook", ctx.session.hook("context", (event: any) => onSessionContext(event)))
    register("compaction hook", ctx.session.hook("compaction", (event: any) => onSessionCompacting(event)))
    register("tool hook", ctx.tool.hook("execute.after", (event: any) => onToolExecuteAfter(event)))
    try {
      register("mcp transform", ctx.mcp.transform((editor: any) => installMcpEntry(editor)))
    } catch (error) {
      console.debug("mnemoseed-local: mcp transform failed:", error)
    }

    // The bus dispatcher runs this loop detached: awaiting the parts
    // assembly never blocks the host. Unknown event types fall through the
    // switch's default arm; per-event faults are swallowed fail-open.
    const controller = new AbortController()
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: controller.signal })) {
          await onBusEvent(event)
        }
      } catch (error) {
        console.debug("mnemoseed-local: event subscription failed:", error)
      }
    })()
    return () => controller.abort()
  },
}

// Opt-in watermark test seam (env-gated named export — the host loader only
// reads the default export's id/setup). Delegates straight to the production
// entries (no cache pre-initialization) so pre-load accumulation is exercised.
export const __watermarkTest =
  process.env.MNEMOSEED_LOCAL_WATERMARK_TEST === "1"
    ? {
        shardPath: () => WATERMARK_SHARD_PATH,
        shardBasename: () => WATERMARK_SHARD_BASENAME,
        note: (sessionID: string, tsSeconds: number) => {
          noteWatermark(sessionID, tsSeconds)
        },
        persist: () => persistWatermarks(),
        load: async () => {
          if (watermarksCache === null) await loadWatermarks()
          const disk = await readMergedWatermarksFromDisk()
          const view: Record<string, number> = { ...(watermarksCache ?? {}) }
          for (const [key, value] of Object.entries(disk)) {
            const prev = view[key] ?? 0
            if (value > prev) view[key] = value
          }
          watermarksCache = view
          return { ...view }
        },
        setRenameFault: (mode: string) => {
          watermarkRenameFault = mode === "once" ? "once" : mode === "always" ? "always" : "off"
        },
        setUnlinkFault: (mode: string) => {
          watermarkUnlinkFault = mode === "once" ? "once" : mode === "always" ? "always" : "off"
        },
        setLivenessFault: (mode: string) => {
          watermarkLivenessFault = mode === "dead" ? "dead" : "off"
        },
        runGc: () => collectWatermarkGarbage(),
        runStaleSweep: (force: boolean) => sweepStaleWatermarkArtifacts(force === true),
        maxConcurrency: () => persistInnerMaxActive,
        armIoBarrier: () => {
          armWatermarkIoBarrier()
        },
        whenPaused: () => {
          if (watermarkIoBarrierHit) return Promise.resolve()
          return new Promise<void>((resolve) => {
            watermarkIoBarrierWaiters.push(resolve)
          })
        },
        releaseBarrier: () => {
          watermarkIoBarrierRelease()
        },
      }
    : undefined
