"""Synthetic work home that exercises every default persistent writer."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from mnemoseed_local.config import load_config
from mnemoseed_local.credential import CREDENTIAL_SECRET_NAME
from mnemoseed_local.daemon.ingest_queue import IngestQueue
from mnemoseed_local.dream.snapshot import Snapshot, SnapshotChunk, SnapshotPhase, write_snapshot_file
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.schema.graph import GraphNode, NodeType
from mnemoseed_local.schema.stamp import (
    EXPLICIT_PIN_SOURCE,
    ChunkStamp,
    CognitiveTier,
    Cues,
    Provenance,
    ProvenanceEvent,
)
from mnemoseed_local.schema.turn import HostId, IngestEvent, IngestEventType, MessageContent
from mnemoseed_local.secrets.store import FileSecretStore
from mnemoseed_local.storage.factory import Stores, build_stores, score_db_path
from mnemoseed_local.storage.ports import TurnRange
from mnemoseed_local.storage.score_store import ScoreStore, ScoreUpdate
from mnemoseed_local.storage.version_gate import (
    VECTOR_SCHEMA_SCORE_SPLIT,
    write_marker,
)

FIXED_CLOCK = 1767225600.0
FIXED_CREDENTIAL = "golden-fixture-credential"
FIXED_DATASET_ID = "0" * 32
FIXED_INSTANCE_ID = "00000000-0000-0000-0000-000000000000"
FIXED_PID = 4242
PROFILE = "default"
GOLDEN_QUERY = "Where is the LanternLedger checkpoint stored?"
GRAPH_DB_NAME = "graph.db"

_ENTITY = "LanternLedger"
_TARGET_CHUNK_ID = "golden-target"
_DISTRACTOR_CHUNK_ID = "golden-distractor"
_FRESH_CHUNK_ID = "golden-fresh"
_PIN_CHUNK_ID = "golden-pin"
_GRAPH_NODE_ID = "golden-node"
_WATERMARK = TurnRange(0, 2)
_TARGET_TEXT = GOLDEN_QUERY
_DISTRACTOR_TEXT = "Garden notes about weather and soil."
_FRESH_TEXT = "LanternLedger refresh for the pines."
_PIN_TEXT = "Standing rule: always keep the LanternLedger checkpoint offline."
_INGEST_SESSION = "golden-ingest-session"

GOLDEN_DIR = Path(__file__).parent / "golden"
TEMPLATE_DIR = GOLDEN_DIR / "chunks-lance-template"
TEMPLATE_MANIFEST_PATH = GOLDEN_DIR / "chunks-lance-manifest.json"
TEMPLATE_SCHEMA = "mnemoseed.chunks-lance-template/1"
_HEX64 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class FixtureOptions:
    dream_auto_trigger: bool = False
    decay_enabled: bool = False
    seed_state: str = "complete"
    pin_marker: bool = True
    ingest_pending: bool = False
    pair_dataset: bool = True
    journal_snapshot: bool = False
    explicit_pin_needs_rebuild: bool = False
    pool_due: bool = False
    idle_open_session: bool = False


def _config_text(options: FixtureOptions) -> str:
    auto_trigger = "true" if options.dream_auto_trigger else "false"
    decay_enabled = "true" if options.decay_enabled else "false"
    idle_min = 0.0 if options.pool_due else 86400.0
    return (
        'preset = "embedded"\n'
        "[storage.vector]\n"
        'uri = "chunks.lance"\n'
        "dimensions = 64\n"
        "[storage.graph]\n"
        f'path = "{GRAPH_DB_NAME}"\n'
        "[storage.graph.instances.isolated]\n"
        'path = "isolated.db"\n'
        "[storage.meta]\n"
        'path = "meta.db"\n'
        "[storage.embed]\n"
        'driver = "synthetic"\n'
        "dimension = 64\n"
        "[dream]\n"
        f"auto_trigger = {auto_trigger}\n"
        # Floor rule disabled so the floor rule can never fire; the default
        # pool_forced_cap (50) still fires at balance >= 50, and because the
        # floor exceeds the cap (forced_cap is checked before floor_idle),
        # floor_idle is unreachable in this fixture by construction.
        "floor_pool_points = 1000000\n"
        f"idle_min_sec = {idle_min}\n"
        "[dream.llm.dream]\n"
        'driver = "stub"\n'
        'model = "stub"\n'
        "[decay]\n"
        f"enabled = {decay_enabled}\n"
        "[capture]\n"
        "idle_flush_sec = 600\n"
    )


_BUILD_CLOCK = FIXED_CLOCK


def clock_value() -> float:
    return _BUILD_CLOCK


def _chunk(
    chunk_id: str,
    text: str,
    *,
    turn_start: int,
    turn_end: int,
    entities: tuple[str, ...],
    consolidated: bool,
    source: str | None = None,
) -> ChunkStamp:
    clock = clock_value()
    session = source or f"golden-session-{chunk_id}"
    provenance = Provenance(
        asserted_by="user",
        session_id=session,
        source=session,
        confidence=0.9,
        asserted_at=clock,
        history=[ProvenanceEvent(action="created", actor="user", at=clock)],
    )
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=PROFILE,
        text=text,
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="stub",
        cues=Cues(entities=list(entities)),
        provenance=provenance,
        decay_weight=1.0,
        last_reinforced=clock,
        score=0.5,
        consolidated=consolidated,
        ingested_at=clock,
        turn_start=turn_start,
        turn_end=turn_end,
    )


def _graph_node() -> GraphNode:
    clock = clock_value()
    return GraphNode(
        node_id=_GRAPH_NODE_ID,
        profile_id=PROFILE,
        node_type=NodeType.HABIT,
        entities=[_ENTITY],
        props={"statement": _TARGET_TEXT},
        confidence=0.9,
        decay_weight=1.0,
        last_reinforced=clock,
        valid_from=clock,
        created_at=clock,
        updated_at=clock,
        provenance=Provenance(
            asserted_by="user",
            session_id="golden-graph-session",
            source="golden-graph-session",
            confidence=0.9,
            asserted_at=clock,
            history=[ProvenanceEvent(action="created", actor="user", at=clock)],
        ),
    )


class _SeedSource:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def read_score_page(self, *, offset: int = 0, limit: int = 2000) -> list[dict[str, object]]:
        return self._rows[offset : offset + limit]


@contextlib.contextmanager
def _time_patch(value: float | None):
    if value is None:
        yield
        return
    with mock.patch("time.time", lambda: value):
        yield


@contextlib.contextmanager
def _home_env(root: Path):
    previous = os.environ.get("MNEMOSEED_LOCAL_HOME")
    previous_cwd = os.getcwd()
    os.environ["MNEMOSEED_LOCAL_HOME"] = str(root)
    os.chdir(root)
    try:
        yield
    finally:
        os.chdir(previous_cwd)
        if previous is None:
            os.environ.pop("MNEMOSEED_LOCAL_HOME", None)
        else:
            os.environ["MNEMOSEED_LOCAL_HOME"] = previous


@contextlib.contextmanager
def _uuid_patch():
    with mock.patch("uuid.uuid4", lambda: uuid.UUID(FIXED_INSTANCE_ID)):
        yield


def _close_stores(stores: Stores) -> None:
    asyncio.run(stores.close())


def _write_pending_ingest(meta: object, clock: float) -> None:
    event = IngestEvent(
        host=HostId.CLAUDE_CODE,
        event=IngestEventType.USER_PROMPT,
        session_id=_INGEST_SESSION,
        profile_id=PROFILE,
        ts=clock,
        content=MessageContent(text="Pending capture about the LanternLedger vault."),
        transcript_ordinal=0,
        transcript_rollout_id="golden-rollout",
    )
    queue = IngestQueue(meta)  # type: ignore[arg-type]
    queue.record(event, actor="user")


def _set_utime(root: Path, clock: float) -> None:
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            os.utime(Path(dirpath) / name, (clock, clock))


def _validate_template_relpath(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise InvalidRun(f"unsafe template path: {value!r}")
    if value.startswith("/") or "\\" in value or ":" in value:
        raise InvalidRun(f"unsafe template path: {value!r}")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise InvalidRun(f"unsafe template path: {value!r}")
    return value


def _template_tree_sha256(dirs: list[str], files: list[dict[str, object]]) -> str:
    canonical = json.dumps(
        {"dirs": dirs, "files": files},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _load_template_manifest(manifest_path: Path) -> dict[str, object]:
    try:
        raw = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidRun(f"invalid template manifest: {exc}") from exc
    if not isinstance(raw, dict) or set(raw) != {"schema", "dirs", "files", "tree_sha256"}:
        raise InvalidRun("invalid template manifest shape")
    if raw["schema"] != TEMPLATE_SCHEMA:
        raise InvalidRun(f"invalid template schema: {raw['schema']!r}")
    dirs = raw["dirs"]
    files = raw["files"]
    tree_sha = raw["tree_sha256"]
    if (
        not isinstance(dirs, list)
        or not isinstance(files, list)
        or not isinstance(tree_sha, str)
        or not _HEX64.fullmatch(tree_sha)
    ):
        raise InvalidRun("invalid template manifest fields")
    seen: set[str] = set()
    clean_dirs: list[str] = []
    for rel in dirs:
        _validate_template_relpath(rel)
        if rel in seen:
            raise InvalidRun(f"duplicate template path: {rel}")
        seen.add(rel)
        clean_dirs.append(rel)
    if clean_dirs != sorted(clean_dirs):
        raise InvalidRun("template manifest directories are not sorted")
    dir_set = set(clean_dirs)
    for rel in clean_dirs:
        if "/" in rel and rel.rsplit("/", 1)[0] not in dir_set:
            raise InvalidRun(f"template manifest missing parent of {rel}")
    clean_files: list[dict[str, object]] = []
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"relpath", "size", "sha256"}:
            raise InvalidRun("invalid template manifest file entry")
        rel = _validate_template_relpath(entry["relpath"])
        if rel in seen:
            raise InvalidRun(f"duplicate template path: {rel}")
        seen.add(rel)
        size = entry["size"]
        sha = entry["sha256"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise InvalidRun(f"invalid template file size: {rel}")
        if not isinstance(sha, str) or not _HEX64.fullmatch(sha):
            raise InvalidRun(f"invalid template file digest: {rel}")
        if "/" in rel and rel.rsplit("/", 1)[0] not in dir_set:
            raise InvalidRun(f"template manifest missing directory for {rel}")
        clean_files.append({"relpath": rel, "size": size, "sha256": sha})
    if [entry["relpath"] for entry in clean_files] != sorted(entry["relpath"] for entry in clean_files):
        raise InvalidRun("template manifest files are not sorted")
    if _template_tree_sha256(clean_dirs, clean_files) != tree_sha:
        raise InvalidRun("template manifest tree_sha256 mismatch")
    return {
        "schema": TEMPLATE_SCHEMA,
        "dirs": clean_dirs,
        "files": clean_files,
        "tree_sha256": tree_sha,
    }


def _scan_template_tree(root: Path) -> tuple[list[str], dict[str, bytes]]:
    root = Path(root)
    try:
        root_info = os.lstat(root)
    except OSError as exc:
        raise InvalidRun(f"template root unavailable: {exc}") from exc
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise InvalidRun(f"template root is not a directory: {root}")
    dirs: list[str] = []
    files: dict[str, bytes] = {}

    def walk(current: Path) -> None:
        for entry in sorted(current.iterdir(), key=lambda item: item.name):
            rel = _validate_template_relpath(entry.relative_to(root).as_posix())
            info = os.lstat(entry)
            if stat.S_ISLNK(info.st_mode):
                raise InvalidRun(f"symlink entry in template: {rel}")
            if stat.S_ISDIR(info.st_mode):
                dirs.append(rel)
                walk(entry)
            elif stat.S_ISREG(info.st_mode):
                files[rel] = entry.read_bytes()
            else:
                raise InvalidRun(f"non-regular entry in template: {rel}")

    walk(root)
    dirs.sort()
    return dirs, files


def verify_template(
    template_dir: Path = TEMPLATE_DIR,
    manifest_path: Path = TEMPLATE_MANIFEST_PATH,
) -> dict[str, object]:
    manifest = _load_template_manifest(manifest_path)
    dirs, files = _scan_template_tree(Path(template_dir))
    if dirs != manifest["dirs"]:
        raise InvalidRun("template directory set does not match manifest")
    listed = manifest["files"]
    if sorted(files) != [entry["relpath"] for entry in listed]:
        raise InvalidRun("template file set does not match manifest")
    for entry in listed:
        data = files[str(entry["relpath"])]
        if len(data) != entry["size"]:
            raise InvalidRun(f"template file size mismatch: {entry['relpath']}")
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise InvalidRun(f"template file digest mismatch: {entry['relpath']}")
    return manifest


def template_sha256() -> str:
    return str(verify_template()["tree_sha256"])


def materialize_template(
    dest: Path,
    template_dir: Path = TEMPLATE_DIR,
    manifest_path: Path = TEMPLATE_MANIFEST_PATH,
) -> Path:
    dest = Path(dest)
    if dest.exists() or dest.is_symlink():
        raise InvalidRun(f"template destination already exists: {dest}")
    manifest = verify_template(template_dir, manifest_path)
    root = Path(template_dir)
    dest.mkdir(parents=True)
    for rel in manifest["dirs"]:
        (dest / str(rel)).mkdir(parents=True, exist_ok=True)
    for entry in manifest["files"]:
        rel = str(entry["relpath"])
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((root / rel).read_bytes())
    verify_template(dest, manifest_path)
    return dest


def _assert_synthetic_tree(files: dict[str, bytes], source_home: Path) -> None:
    resolved = source_home.resolve()
    needles = {
        os.fspath(source_home).encode("utf-8"),
        source_home.as_posix().encode("utf-8"),
        os.fspath(resolved).encode("utf-8"),
        resolved.as_posix().encode("utf-8"),
        FIXED_CREDENTIAL.encode("utf-8"),
    }
    for rel, data in files.items():
        if rel.endswith(("-wal", "-shm", "-journal")):
            raise InvalidRun(f"sidecar entry in template source: {rel}")
        for needle in needles:
            if needle and needle in data:
                raise InvalidRun(f"host path or credential leaked into template: {rel}")


def export_chunks_lance_template(
    scratch_root: Path,
    template_dir: Path = TEMPLATE_DIR,
    manifest_path: Path = TEMPLATE_MANIFEST_PATH,
) -> dict[str, object]:
    template_dir = Path(template_dir)
    manifest_path = Path(manifest_path)
    if (
        template_dir.exists()
        or template_dir.is_symlink()
        or manifest_path.exists()
        or manifest_path.is_symlink()
    ):
        raise InvalidRun("refusing to replace an existing template")
    scratch_root = Path(scratch_root)
    scratch_root.mkdir(parents=True, exist_ok=True)
    home = _build_home(
        scratch_root / "constructor-home",
        options=FixtureOptions(),
        clock=FIXED_CLOCK,
        wall=FIXED_CLOCK,
        use_template=False,
    )
    source = home / "chunks.lance"
    dirs, files = _scan_template_tree(source)
    _assert_synthetic_tree(files, home)
    template_dir.mkdir(parents=True)
    for rel in dirs:
        (template_dir / rel).mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, object]] = []
    for rel in sorted(files):
        data = files[rel]
        (template_dir / rel).write_bytes(data)
        entries.append({"relpath": rel, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    manifest = {
        "schema": TEMPLATE_SCHEMA,
        "dirs": dirs,
        "files": entries,
        "tree_sha256": _template_tree_sha256(dirs, entries),
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    verify_template(template_dir, manifest_path)
    return manifest


def build_fixture_home(
    root: Path,
    *,
    options: FixtureOptions = FixtureOptions(),  # noqa: B008
    clock: float = FIXED_CLOCK,
    wall: float | None = None,
) -> Path:
    use_template = options == FixtureOptions() and clock == FIXED_CLOCK
    return _build_home(root, options=options, clock=clock, wall=wall, use_template=use_template)


def _build_home(
    root: Path,
    *,
    options: FixtureOptions,
    clock: float,
    wall: float | None,
    use_template: bool,
) -> Path:
    global _BUILD_CLOCK
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.toml").write_bytes(_config_text(options).encode("utf-8"))
    root = root.resolve()
    if use_template:
        materialize_template(root / "chunks.lance")
    with _home_env(root), _time_patch(wall), _uuid_patch():
        previous_clock = _BUILD_CLOCK
        _BUILD_CLOCK = clock
        try:
            config = load_config(root / "config.toml")
            with _time_patch(clock):
                stores = build_stores(config)
            try:
                _populate_stores(root, config, clock, options, stores, use_template=use_template)
            finally:
                _close_stores(stores)
        finally:
            _BUILD_CLOCK = previous_clock
    _set_utime(root, clock)
    return root


def _populate_stores(
    root: Path,
    config: object,
    clock: float,
    options: FixtureOptions,
    stores: Stores,
    *,
    use_template: bool = False,
) -> None:
    target = _chunk(
        _TARGET_CHUNK_ID,
        _TARGET_TEXT,
        turn_start=0,
        turn_end=1,
        entities=(_ENTITY,),
        consolidated=False,
    )
    distractor = _chunk(
        _DISTRACTOR_CHUNK_ID,
        _DISTRACTOR_TEXT,
        turn_start=0,
        turn_end=1,
        entities=(),
        consolidated=True,
    )
    fresh = _chunk(
        _FRESH_CHUNK_ID,
        _FRESH_TEXT,
        turn_start=_WATERMARK.end + 1,
        turn_end=_WATERMARK.end + 1,
        entities=(_ENTITY,),
        consolidated=False,
    )
    chunks = [target, distractor, fresh]
    if options.explicit_pin_needs_rebuild:
        pin = _chunk(
            _PIN_CHUNK_ID,
            _PIN_TEXT,
            turn_start=0,
            turn_end=1,
            entities=(_ENTITY,),
            consolidated=False,
            source=EXPLICIT_PIN_SOURCE,
        )
        chunks.append(pin)
    if not use_template:
        for chunk in chunks:
            embedding = stores.embed.embed(chunk.text)
            stores.vector.upsert_chunk(chunk, list(embedding.dense), embedding.sparse)

    with _time_patch(clock):
        stores.graph.upsert_node(_graph_node())
        stores.meta.pool_credit(PROFILE, 0.0, _WATERMARK)

    score_store = ScoreStore(score_db_path(config), clock=lambda: clock)
    try:
        if options.pair_dataset:
            score_store.pair_dataset(FIXED_DATASET_ID)
        score_rows = [
            ScoreUpdate(
                chunk_id=chunk.chunk_id,
                decay_weight=chunk.decay_weight,
                last_reinforced=clock,
                hit_increment=0,
                last_hit_at=None,
                reinforce_increment=0,
            )
            for chunk in chunks
        ]
        score_store.record_new(score_rows)
        if options.seed_state == "complete":
            source_rows = [
                {
                    "chunk_id": row.chunk_id,
                    "decay_weight": row.decay_weight,
                    "last_reinforced": row.last_reinforced,
                    "hit_count": row.hit_increment,
                    "last_hit_at": row.last_hit_at,
                    "reinforce_count": row.reinforce_increment,
                }
                for row in score_rows
            ]
            score_store.seed(_SeedSource(source_rows))
    finally:
        score_store.close()

    with _time_patch(clock):
        write_marker(
            str(root / "chunks.lance"),
            vector_schema_version=VECTOR_SCHEMA_SCORE_SPLIT,
            dataset_id=FIXED_DATASET_ID if options.pair_dataset else "f" * 32,
            clock=lambda: clock,
        )
        if options.seed_state != "complete":
            _make_legacy_vector(root, clock, empty=options.seed_state == "absent")
        if not options.pair_dataset:
            conn = sqlite3.connect(root / "scores.db")
            try:
                conn.execute("DELETE FROM score_meta WHERE key IN ('dataset_id', 'dataset_id_paired_at')")
                conn.commit()
            finally:
                conn.close()
        if options.pin_marker:
            from mnemoseed_local.decay.rebuild import PIN_REBUILD_MARKER_KEY

            stores.meta.set_config(PIN_REBUILD_MARKER_KEY, {"completed_at": clock})
    if options.ingest_pending:
        _write_pending_ingest(stores.meta, clock)
    if options.journal_snapshot:
        snapshot = Snapshot(
            snapshot_id="golden-snapshot",
            profile_id=PROFILE,
            turn_range=TurnRange(0, 1),
            chunks=(SnapshotChunk.from_stamp(target),),
            created_at=clock,
            phases=frozenset({SnapshotPhase.SNAPSHOT_DONE.value}),
        )
        with _time_patch(clock):
            write_snapshot_file(root / "dreams", snapshot)
    FileSecretStore(root).set(CREDENTIAL_SECRET_NAME, FIXED_CREDENTIAL)
    os.utime(root / "secrets", (clock, clock))


def _make_legacy_vector(root: Path, clock: float, *, empty: bool = False) -> None:
    import lancedb
    import pyarrow as pa

    from mnemoseed_local.storage.version_gate import VECTOR_SCHEMA_LEGACY

    db = lancedb.connect(str(root / "chunks.lance"))
    table = db.open_table("chunks")
    data = table.to_arrow()
    if empty:
        data = data.slice(0, 0)
    for name, value, arrow_type in (
        ("decay_weight", 1.0, pa.float64()),
        ("last_reinforced", clock, pa.float64()),
        ("hit_count", 0, pa.int64()),
        ("last_hit_at", None, pa.float64()),
        ("reinforce_count", 0, pa.int64()),
    ):
        data = data.append_column(name, pa.array([value] * data.num_rows, type=arrow_type))
    db.create_table("chunks", data=data, mode="overwrite")
    write_marker(
        str(root / "chunks.lance"),
        vector_schema_version=VECTOR_SCHEMA_LEGACY,
        dataset_id=FIXED_DATASET_ID,
        clock=lambda: clock,
    )


def fresh_copy(root: Path, dest: Path) -> Path:
    shutil.copytree(root, dest, copy_function=shutil.copy2)
    return dest


def fixture_sha256(root: Path) -> str:
    from mnemoseed_local.eval.realcorpus_recall.neutral import writable_state_digest

    return writable_state_digest(root).digest
