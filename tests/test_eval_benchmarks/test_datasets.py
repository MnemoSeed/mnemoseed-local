from __future__ import annotations

import json
from pathlib import Path

import pytest
from bench_support import sha256_bytes, write_manifest

from mnemoseed_local.eval.benchmarks import datasets
from mnemoseed_local.eval.benchmarks.errors import (
    DatasetError,
    DatasetRefused,
    DatasetVerificationError,
)


def test_packaged_manifest_marks_longmemeval_unpinned_and_pins_split() -> None:
    manifest = datasets.load_manifest()
    assert manifest.schema == datasets.MANIFEST_SCHEMA
    pin = manifest.pin("longmemeval")
    assert pin.pinned is False
    assert pin.sha256 is None
    assert pin.bytes is None
    split_path = datasets.DEFAULT_MANIFEST_PATH.parent / pin.split_file
    assert split_path.is_file()
    raw_split = split_path.read_bytes()
    assert b"\r" not in raw_split
    assert datasets.sha256_file(split_path) == pin.split_sha256
    assert pin.split_sha256 == "0035a46a49f6b5fb7e60f021eeb35677808925cb176d9f13d29ad61602ce0781"
    assert pin.split_source == "mzm-mempalace@81c20ee:benchmarks/lme_split_50_450.json"
    with pytest.raises(DatasetRefused):
        datasets.verify_dataset("longmemeval", split_path)


def test_packaged_split_matches_reference_contract() -> None:
    manifest = datasets.load_manifest()
    pin = manifest.pin("longmemeval")
    catalog, split_path, digest = datasets.load_split_catalog(pin, manifest.path.parent)
    assert split_path == datasets.DEFAULT_MANIFEST_PATH.parent / "splits" / "longmemeval-50-450.json"
    assert digest == pin.split_sha256
    assert b"\r" not in split_path.read_bytes()
    assert sha256_bytes(split_path.read_bytes()) == digest
    assert catalog.seed == 42
    assert len(catalog.dev) == 50
    assert len(catalog.held_out) == 450
    assert datasets.clean_held_out_ids(catalog) == tuple(
        qid for qid in catalog.held_out if qid not in datasets.CONTAMINATED_HELD_OUT_IDS
    )
    assert len(datasets.clean_held_out_ids(catalog)) == 447
    assert set(datasets.CONTAMINATED_HELD_OUT_IDS) <= set(catalog.held_out)


def test_verify_dataset_accepts_pinned_fake_manifest(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b'[{"question_id":"cc06de0d"}]')
    verified = datasets.verify_dataset(
        "longmemeval", fixture.dataset_path, manifest_path=fixture.manifest_path
    )
    assert verified.pin.dataset_id == "longmemeval"
    assert verified.sha256 == sha256_bytes(fixture.data)
    assert verified.bytes == len(fixture.data)
    assert verified.pin.revision == "rev-test"
    assert verified.pin.license == "MIT"
    assert verified.split_sha256 == fixture.entry["split_sha256"]
    assert verified.split.dev == ("cc06de0d", "f9e8c073")


def test_verify_dataset_rejects_sha_mismatch_even_when_path_is_given(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b"original")
    fixture.dataset_path.write_bytes(b"tampered")
    with pytest.raises(DatasetVerificationError, match="sha256"):
        datasets.verify_dataset("longmemeval", fixture.dataset_path, manifest_path=fixture.manifest_path)


def test_verify_dataset_rejects_wrong_byte_count(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b"original")
    fixture.dataset_path.write_bytes(b"original-plus")
    with pytest.raises(DatasetVerificationError):
        datasets.verify_dataset("longmemeval", fixture.dataset_path, manifest_path=fixture.manifest_path)


def test_verify_dataset_rejects_byte_count_mismatch_while_sha_matches(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b"abcd")
    doc = json.loads(fixture.manifest_path.read_text(encoding="utf-8"))
    doc["datasets"][0]["bytes"] = len(fixture.data) + 1
    fixture.manifest_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(DatasetVerificationError, match="bytes"):
        datasets.verify_dataset("longmemeval", fixture.dataset_path, manifest_path=fixture.manifest_path)


def test_verify_dataset_rejects_missing_file(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b"original")
    fixture.dataset_path.unlink()
    with pytest.raises(DatasetVerificationError, match="missing"):
        datasets.verify_dataset("longmemeval", fixture.dataset_path, manifest_path=fixture.manifest_path)


def test_verify_dataset_refuses_unpinned_entry(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b"anything", pinned=False)
    with pytest.raises(DatasetRefused, match="not pinned"):
        datasets.verify_dataset("longmemeval", fixture.dataset_path, manifest_path=fixture.manifest_path)


def test_verify_dataset_rejects_tampered_split_file(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b"original")
    fixture.split_path.write_text('{"dev": [], "held_out": [], "seed": 1, "dev_size": 0}', encoding="utf-8")
    with pytest.raises(DatasetError, match="split"):
        datasets.verify_dataset("longmemeval", fixture.dataset_path, manifest_path=fixture.manifest_path)


def test_missing_manifest_and_missing_dataset_entry_reject(tmp_path: Path) -> None:
    with pytest.raises(DatasetError):
        datasets.load_manifest(tmp_path / "absent.json")
    fixture = write_manifest(tmp_path, dataset_bytes=b"[]")
    with pytest.raises(DatasetError):
        datasets.verify_dataset("unknown-bench", fixture.dataset_path, manifest_path=fixture.manifest_path)


def test_manifest_schema_is_strict(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b"[]")
    doc = json.loads(fixture.manifest_path.read_text(encoding="utf-8"))
    doc["schema"] = "other/1"
    fixture.manifest_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(DatasetError, match="schema"):
        datasets.load_manifest(fixture.manifest_path)


def test_manifest_rejects_duplicate_ids_duplicate_keys_and_fabricated_hashes(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b"[]")
    doc = json.loads(fixture.manifest_path.read_text(encoding="utf-8"))
    doc["datasets"].append(dict(doc["datasets"][0]))
    fixture.manifest_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(DatasetError, match="duplicate"):
        datasets.load_manifest(fixture.manifest_path)

    fixture.manifest_path.write_text(
        '{"schema": "mnemoseed.bench-datasets/1", "schema": "x"}', encoding="utf-8"
    )
    with pytest.raises(DatasetError):
        datasets.load_manifest(fixture.manifest_path)

    unpinned = write_manifest(tmp_path / "u", dataset_bytes=b"[]", pinned=False)
    doc = json.loads(unpinned.manifest_path.read_text(encoding="utf-8"))
    doc["datasets"][0]["sha256"] = "a" * 64
    unpinned.manifest_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(DatasetError, match="sha256"):
        datasets.load_manifest(unpinned.manifest_path)

    unpinned_bytes = write_manifest(tmp_path / "ub", dataset_bytes=b"[]", pinned=False)
    doc = json.loads(unpinned_bytes.manifest_path.read_text(encoding="utf-8"))
    doc["datasets"][0]["bytes"] = len(unpinned_bytes.data)
    unpinned_bytes.manifest_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(DatasetError, match="bytes"):
        datasets.load_manifest(unpinned_bytes.manifest_path)


def test_manifest_rejects_unsafe_split_path_and_bad_sha_shape(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b"[]")
    doc = json.loads(fixture.manifest_path.read_text(encoding="utf-8"))
    doc["datasets"][0]["split_file"] = "../escape.json"
    fixture.manifest_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(DatasetError, match="split_file"):
        datasets.load_manifest(fixture.manifest_path)

    fixture = write_manifest(tmp_path / "b", dataset_bytes=b"[]")
    doc = json.loads(fixture.manifest_path.read_text(encoding="utf-8"))
    doc["datasets"][0]["split_sha256"] = "not-a-sha"
    fixture.manifest_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(DatasetError, match="split_sha256"):
        datasets.load_manifest(fixture.manifest_path)


def test_split_selection_covers_all_named_splits_and_excludes_contaminated_held_out(tmp_path: Path) -> None:
    fixture = write_manifest(
        tmp_path,
        dataset_bytes=b"[]",
        split={
            "dev": ["q-dev-b", "q-dev-a"],
            "held_out": ["d6233ab6", "q-hold-a", "4dfccbf8", "ceb54acb", "q-hold-b"],
            "seed": 7,
            "dev_size": 2,
        },
    )
    verified = datasets.verify_dataset(
        "longmemeval", fixture.dataset_path, manifest_path=fixture.manifest_path
    )
    qids = ["q-hold-a", "q-dev-a", "ceb54acb", "q-dev-b", "q-hold-b", "d6233ab6", "4dfccbf8", "unrelated"]
    assert datasets.select_split("dev", qids, verified.split) == ("q-dev-a", "q-dev-b")
    assert datasets.select_split("held-out", qids, verified.split) == (
        "q-hold-a",
        "ceb54acb",
        "q-hold-b",
        "d6233ab6",
        "4dfccbf8",
    )
    assert datasets.select_split("clean-held-out", qids, verified.split) == ("q-hold-a", "q-hold-b")
    assert datasets.select_split("full", qids, verified.split) == tuple(qids)
    with pytest.raises(DatasetError):
        datasets.select_split("bogus", qids, verified.split)


def test_split_selection_rejects_split_ids_absent_from_dataset(tmp_path: Path) -> None:
    fixture = write_manifest(
        tmp_path,
        dataset_bytes=b"[]",
        split={"dev": ["q-a", "q-b"], "held_out": ["q-h"], "seed": 1, "dev_size": 2},
    )
    verified = datasets.verify_dataset(
        "longmemeval", fixture.dataset_path, manifest_path=fixture.manifest_path
    )
    with pytest.raises(DatasetError, match="absent"):
        datasets.select_split("dev", ["q-a"], verified.split)
    with pytest.raises(DatasetError, match="absent"):
        datasets.select_split("held-out", ["q-a", "q-b"], verified.split)


def test_split_catalog_rejects_bad_shape(tmp_path: Path) -> None:
    fixture = write_manifest(tmp_path, dataset_bytes=b"[]")
    fixture.split_path.write_text(json.dumps({"dev": ["a"], "held_out": ["a"], "seed": 1, "dev_size": 1}))
    doc = json.loads(fixture.manifest_path.read_text(encoding="utf-8"))
    doc["datasets"][0]["split_sha256"] = sha256_bytes(fixture.split_path.read_bytes())
    fixture.manifest_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(DatasetError, match="split"):
        datasets.verify_dataset("longmemeval", fixture.dataset_path, manifest_path=fixture.manifest_path)
