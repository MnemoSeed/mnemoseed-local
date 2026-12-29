from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import test_hook_ts_behavior as ts

_PROBE = r"""
import {
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  writeFileSync,
  writeSync,
} from "node:fs";
import { randomUUID } from "node:crypto";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const phase = process.argv[2];
const cwd = process.cwd();
const queue = join(cwd, "hook-debug.jsonl");
const lock = join(cwd, "hook-outbox.lock");
const pending = join(cwd, "hook-outbox.pending");
const old = JSON.stringify({
  ts: new Date().toISOString(),
  tag: "hook-outbox",
  payload: {
    ts: Date.now(),
    endpoint: "/ingest",
    body: { event: "tool_use", content: { tool_name: "old" } },
  },
}) + "\n";
const fail = (message) => {
  writeSync(2, message + "\n");
  process.exit(1);
};
const fragments = () =>
  existsSync(pending)
    ? readdirSync(pending).filter((name) => name.endsWith(".jsonl")).length
    : 0;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const until = async (predicate, timeout = 8000) => {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await sleep(20);
  }
  return predicate();
};
const sends = [];
globalThis.fetch = async (url, init) => {
  if (String(url).includes("/ingest")) {
    const raw = typeof init?.body === "string" ? JSON.parse(init.body) : init?.body;
    sends.push(raw?.content?.tool_name ?? raw?.tool_name ?? null);
  }
  return {
    ok: true,
    status: 200,
    statusText: "OK",
    json: async () => ({ ok: true }),
    text: async () => '{"ok":true}',
  };
};
let fire;
const noop = async () => {};
let markerName = "";
let before = "";
if (phase === "blocked") {
  writeFileSync(queue, old);
  mkdirSync(lock);
  const marker = join(lock, process.pid + "-" + randomUUID());
  writeFileSync(marker, "");
  markerName = marker.slice(lock.length + 1);
  before = old;
}
console.debug = () => {};
const plugin = await import(pathToFileURL(process.argv[1]).href);
await plugin.default.setup({
  session: { hook: noop, context: async () => [] },
  tool: {
    hook: async (_name, callback) => {
      fire = callback;
    },
  },
  event: { subscribe: async function* () {} },
  mcp: { transform: noop },
  location: { directory: cwd },
});
if (phase === "blocked") {
  await fire({ sessionID: "s", tool: phase, id: phase, input: {}, result: { output: "ok" } });
  if (!(await until(() => fragments() >= 1))) {
    fail("no durable pending fragment; sends=" + JSON.stringify(sends));
  }
  const after = readFileSync(queue, "utf8");
  if (fragments() !== 1) fail("fragments=" + fragments());
  if (sends.length !== 0) fail("unexpected sends=" + JSON.stringify(sends));
  if (after !== before) fail("queue changed while lock owner remained");
  writeSync(1, JSON.stringify({ before, after, sends, fragments: fragments(), marker: markerName }));
  process.exit(0);
}
if (phase === "live") {
  await Promise.all(
    Array.from({ length: 8 }, (_, index) =>
      fire({
        sessionID: "s",
        tool: "live" + index,
        id: "live" + index,
        input: {},
        result: { output: "ok" },
      }),
    ),
  );
  await until(() => sends.length >= 10 && fragments() === 0, 8000);
  const result = { sends, fragments: fragments() };
  writeSync(1, JSON.stringify(result));
  process.exit(0);
}
fail("unknown phase: " + phase);
"""


def _run(tmp_path: Path, bundle: Path, phase: str) -> dict[str, object]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("MNEMOSEED_")}
    home = str(tmp_path)
    env.update(
        {
            "HOME": home,
            "USERPROFILE": home,
            "MNEMOSEED_LOCAL_DATA_DIR": home,
            "MNEMOSEED_LOCAL_HOME": home,
            "MNEMOSEED_LOCAL_BASEURL": "http://127.0.0.1:53973",
        }
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", _PROBE, str(bundle), phase],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"{phase} failed:\nstderr={proc.stderr}\nstdout={proc.stdout}"
    return json.loads(proc.stdout)


def test_deferred_spool_survives_live_lock_and_restart(tmp_path: Path) -> None:
    bundle = ts._bundle(tmp_path)
    blocked = _run(tmp_path, bundle, "blocked")
    queue = tmp_path / "hook-debug.jsonl"
    lock = tmp_path / "hook-outbox.lock"
    pending = tmp_path / "hook-outbox.pending"
    original = queue.read_bytes()
    assert original.decode("utf-8") == blocked["before"] == blocked["after"], original
    assert blocked["sends"] == [], blocked["sends"]
    assert blocked["fragments"] == 1, blocked["fragments"]
    queue.write_bytes(original)
    (lock / str(blocked["marker"])).unlink()
    lock.rmdir()
    live = _run(tmp_path, bundle, "live")
    sends = live["sends"]
    assert isinstance(sends, list), live
    assert sends[:2] == ["old", "blocked"], live
    assert sorted(sends[2:]) == [f"live{index}" for index in range(8)], live
    assert live["fragments"] == 0, live
    assert not any(pending.glob("*.jsonl")), list(pending.glob("*.jsonl"))
    queued = [json.loads(line) for line in queue.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert not any(entry.get("tag") == "hook-outbox" for entry in queued), queued
