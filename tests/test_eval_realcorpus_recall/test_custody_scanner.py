"""Custody scanner for cue, target-id and rare n-gram leakage."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from mnemoseed_local.eval.realcorpus_recall import custody, probes
from mnemoseed_local.eval.realcorpus_recall.custody import AllowlistEntry, CustodyHit
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.probes import FamilyMember, Presence, Probe, ProbeSet


def _probe(
    qid: str,
    cue: str,
    *,
    chunk_id: str = "target-one",
    kind: str = "positive",
) -> Probe:
    honest = kind == "honest_empty"
    family = () if honest else (FamilyMember(chunk_id=chunk_id, normalized_text_sha256="a" * 64),)
    return Probe(
        qid=qid,
        cue=cue,
        lang="en",
        kind=kind,
        stratum="cross_turn",
        source={
            "origin": "synthetic",
            "session_id": None if honest else "s-1",
            "turn_start": None if honest else 1,
            "turn_end": None if honest else 1,
            "document_id": None if honest else "doc-1",
        },
        family=family,
        overlap=None if honest else {"cue_in_target": False, "char5_jaccard": 0.0, "entity_overlap": 0.0},
        presence=Presence(verified=False if honest else True, checked_at="2026-12-19"),
        absence=(
            {
                "lexical_hits": 0,
                "entity_hits": 0,
                "nn_max_cosine": 0.0,
                "nn_chunk_id": "",
                "attested_by": "owner",
                "attested_at": "2026-12-19",
            }
            if honest
            else None
        ),
        competitor=None,
        author="owner",
        date="2026-12-19",
        frozen_sha256="b" * 64,
    )


def _probe_set(phase: str, entries: list[Probe]) -> ProbeSet:
    return ProbeSet(
        schema=probes.PROBE_SET_SCHEMA,
        phase=phase,
        entries=tuple(entries),
        rule_digest={},
        snapshot={},
        status="FROZEN - synthetic fixture (test only)",
        signed=True,
        owner_signature={},
        frozen_at="2026-12-19",
        frozen_sha256_algorithm=probes.FROZEN_SHA256_ALGORITHM,
        frozen_sha256=hashlib.sha256(phase.encode()).hexdigest(),
    )


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _scan(
    root: Path,
    probe_sets: list[ProbeSet],
    *,
    allowlist: tuple[AllowlistEntry, ...] = (),
    snapshot_df: dict[str, int] | None = None,
    roots: tuple[Path, ...] | None = None,
    base: Path | None = None,
) -> custody.CustodyReport:
    return custody.custody_scan(
        roots if roots is not None else (root / "src" / "mnemoseed_local",),
        probe_sets,
        allowlist=allowlist,
        snapshot_df=snapshot_df or {},
        base=base or root,
    )


def _hash(needle: str) -> str:
    return hashlib.sha256(needle.encode("utf-8")).hexdigest()


def test_short_cue_fires(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "VALUE = 'cat'\n")
    report = _scan(root, [_probe_set("tune", [_probe("T-1", "cat")])])
    assert report.verdict == "fail"
    assert any(hit.kind == "cue" for hit in report.hits)
    hit = next(hit for hit in report.hits if hit.kind == "cue")
    assert hit.path == "src/mnemoseed_local/product/mod.py"
    assert hit.needle_sha256 == _hash("cat")


def test_normalization_variant_fires(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "VALUE = 'ＸＹＺ'\n")
    report = _scan(root, [_probe_set("tune", [_probe("T-1", "xyz")])])
    assert report.verdict == "fail"
    assert any(hit.kind == "cue" and hit.needle_sha256 == _hash("xyz") for hit in report.hits)


def test_clean_tree_zero_hits(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "def clean():\n    return 1\n")
    report = _scan(root, [_probe_set("tune", [_probe("T-1", "quartz specimen")])])
    assert report.hits == ()
    assert report.verdict == "pass"
    assert report.files_scanned == 1


def test_allowlist_requires_audit_fields(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "VALUE = 'cat'\n")
    probe_sets = [_probe_set("tune", [_probe("T-1", "cat")])]
    entry = AllowlistEntry(
        path="src/mnemoseed_local/product/mod.py",
        needle_sha256=_hash("cat"),
        rationale="",
        added_by="owner",
        date="2026-12-19",
    )
    with pytest.raises(InvalidRun):
        _scan(root, probe_sets, allowlist=(entry,))


def test_allowlist_suppresses_matching_hit(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "VALUE = 'cat'\n")
    probe_sets = [_probe_set("tune", [_probe("T-1", "cat")])]
    allowed = AllowlistEntry(
        path="src/mnemoseed_local/product/mod.py",
        needle_sha256=_hash("cat"),
        rationale="synthetic approved exception",
        added_by="owner",
        date="2026-12-19",
    )
    report = _scan(root, probe_sets, allowlist=(allowed,))
    assert report.hits == ()
    assert report.verdict == "pass"


def test_allowlist_invalid_sha_rejected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "VALUE = 1\n")
    entry = AllowlistEntry(
        path="src/mnemoseed_local/product/mod.py",
        needle_sha256="not-a-sha",
        rationale="synthetic approved exception",
        added_by="owner",
        date="2026-12-19",
    )
    with pytest.raises(InvalidRun):
        _scan(root, [_probe_set("tune", [_probe("T-1", "cat")])], allowlist=(entry,))


def test_eval_package_exempt_product_code_not(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/eval/x.py", "VALUE = 'cat'\n")
    _write(root, "src/mnemoseed_local/product/mod.py", "VALUE = 'cat'\n")
    _write(root, "docs/placeholder.md", "clean\n")
    report = _scan(
        root,
        [_probe_set("tune", [_probe("T-1", "cat")])],
        roots=custody.default_scan_roots(root),
    )
    assert report.hits
    assert all(hit.path == "src/mnemoseed_local/product/mod.py" for hit in report.hits)
    assert not any(hit.path.startswith("src/mnemoseed_local/eval/") for hit in report.hits)


def test_target_id_fires(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "VALUE = 'TARGET-XYZ'\n")
    report = _scan(root, [_probe_set("tune", [_probe("T-1", "unrelated cue", chunk_id="target-xyz")])])
    assert report.verdict == "fail"
    assert any(hit.kind == "target_id" for hit in report.hits)


def test_distinctive_ngram_fires(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "VALUE = 'quartz'\n")
    report = _scan(root, [_probe_set("tune", [_probe("T-1", "quartz specimen")])], snapshot_df={})
    assert report.verdict == "fail"
    ngram_hits = [hit for hit in report.hits if hit.kind == "ngram"]
    assert ngram_hits
    assert {hit.needle_sha256 for hit in ngram_hits} & {_hash("quart"), _hash("uartz")}
    assert isinstance(ngram_hits[0], CustodyHit)


def test_missing_root_rejected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    with pytest.raises(InvalidRun):
        _scan(
            root,
            [_probe_set("tune", [_probe("T-1", "cat")])],
            roots=(root / "missing",),
        )


def test_default_scan_roots_exempts_docs_eval(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "VALUE = 1\n")
    _write(root, "docs/guide.md", "VALUE = 'cat'\n")
    _write(root, "docs/zh/eval/private.json", "VALUE = 'cat'\n")
    roots = custody.default_scan_roots(root)
    assert all(path.exists() for path in roots)
    report = _scan(root, [_probe_set("tune", [_probe("T-1", "cat")])], roots=roots)
    paths = {hit.path for hit in report.hits}
    assert "docs/guide.md" in paths
    assert "docs/zh/eval/private.json" not in paths


def test_distinctive_ngrams_cross_set_density_and_snapshot_df(tmp_path: Path) -> None:
    tune = _probe_set(
        "tune",
        [
            _probe("T-1", "abcde fghij pqrst"),
            _probe("T-2", "fghij zzzzz"),
        ],
    )
    judge = _probe_set(
        "judge",
        [
            _probe("J-1", "abcde fghij uvwxy"),
        ],
    )
    snapshot_df = {"abcde": 1, "fghij": 0, "pqrst": 4, "uvwxy": 3}
    ngrams = custody.distinctive_ngrams([tune, judge], snapshot_df)
    assert "abcde" in ngrams
    assert "fghij" not in ngrams
    assert "pqrst" not in ngrams
    assert "uvwxy" in ngrams
    narrow = custody.distinctive_ngrams([tune, judge], snapshot_df, max_probe_df=1, max_corpus_df=3)
    assert "uvwxy" in narrow
    assert "abcde" not in narrow
    assert "fghij" not in narrow
    strict_df = custody.distinctive_ngrams([tune, judge], snapshot_df, max_probe_df=2, max_corpus_df=0)
    assert "abcde" not in strict_df
    assert "uvwxy" not in strict_df
    assert "zzzzz" in strict_df
    with pytest.raises(InvalidRun):
        custody.distinctive_ngrams([tune, judge], snapshot_df, max_probe_df=True)


def test_default_scan_roots_requires_product_and_docs_dirs(tmp_path: Path) -> None:
    only_product = tmp_path / "product-only"
    (only_product / "src" / "mnemoseed_local").mkdir(parents=True)
    with pytest.raises(InvalidRun):
        custody.default_scan_roots(only_product)

    only_docs = tmp_path / "docs-only"
    (only_docs / "docs").mkdir(parents=True)
    with pytest.raises(InvalidRun):
        custody.default_scan_roots(only_docs)

    with pytest.raises(InvalidRun):
        custody.default_scan_roots(tmp_path / "missing")


def test_default_roots_include_docs_data_and_markdown_except_eval(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "VALUE = 1\n")
    _write(root, "docs/notes.md", "VALUE = 'cat'\n")
    _write(root, "docs/table.json", '{"value": "cat"}\n')
    _write(root, "docs/zh/eval/private.json", "VALUE = 'cat'\n")
    _write(root, "docs/zh/eval/nested/data.json", "VALUE = 'cat'\n")
    roots = custody.default_scan_roots(root)
    assert set(roots) == {root / "src" / "mnemoseed_local", root / "docs"}
    report = _scan(root, [_probe_set("tune", [_probe("T-1", "cat")])], roots=roots)
    paths = {hit.path for hit in report.hits}
    assert "docs/notes.md" in paths
    assert "docs/table.json" in paths
    assert not any(path.startswith("docs/zh/eval/") for path in paths)


def test_pycache_bytecode_skipped(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/mod.py", "def clean():\n    return 1\n")
    bytecode = root / "src" / "mnemoseed_local" / "product" / "__pycache__" / "mod.cpython-312.pyc"
    bytecode.parent.mkdir(parents=True)
    bytecode.write_bytes(b"\xff\xfe\x00\x80")
    report = _scan(root, [_probe_set("tune", [_probe("T-1", "quartz specimen")])])
    assert report.verdict == "pass"
    assert report.files_scanned == 1


def test_non_utf8_source_rejected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    source = root / "src" / "mnemoseed_local" / "product" / "broken.py"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\xff\xfe\x00\x80")
    with pytest.raises(InvalidRun):
        _scan(root, [_probe_set("tune", [_probe("T-1", "quartz specimen")])])


def test_pyc_outside_pycache_not_skipped(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    stray = root / "src" / "mnemoseed_local" / "product" / "stray.pyc"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"\xff\xfe\x00\x80")
    with pytest.raises(InvalidRun):
        _scan(root, [_probe_set("tune", [_probe("T-1", "quartz specimen")])])


def test_hidden_directory_source_scanned(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/mnemoseed_local/product/.hidden/mod.py", "VALUE = 'cat'\n")
    report = _scan(root, [_probe_set("tune", [_probe("T-1", "cat")])])
    assert report.verdict == "fail"
    assert any(hit.path == "src/mnemoseed_local/product/.hidden/mod.py" for hit in report.hits)


def test_multiline_normalized_cue_hit_and_determinable_line(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(
        root,
        "src/mnemoseed_local/product/multiline.py",
        "clean\nROUTING RETRY\npolicy window\n",
    )
    _write(
        root,
        "src/mnemoseed_local/product/single.py",
        "clean\nvalue = 'routing retry policy window'\n",
    )
    report = _scan(root, [_probe_set("tune", [_probe("T-1", "routing retry policy window")])])
    by_path = {hit.path: hit for hit in report.hits if hit.kind == "cue"}
    multiline = by_path["src/mnemoseed_local/product/multiline.py"]
    assert multiline.line in (None, 2)
    assert by_path["src/mnemoseed_local/product/single.py"].line == 2
