import sqlite3
from contextlib import closing
from dataclasses import asdict

import pytest
from test_snapshot_rows import (
    _CANONICAL,
    _MARKER,
    _SCORE,
    _VECTOR,
    _canonical,
    _fx,
    _simple,
)

from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.storage.score_store import ScoreUpdate

_CFG = b"storage.vector.dimensions=2\nstorage.embed.dimension=2"
_MODELS = {
    "model_quantized.onnx": b"onnx\x00v1",
    "sparse_linear.pt": b"sparse",
    "tokenizer.json": b"{}",
}


def _changed(first, second):
    first_fields, second_fields = asdict(first), asdict(second)
    return {key for key in first_fields if first_fields[key] != second_fields[key]}


def _run(table, scores, cfg=_CFG, models=_MODELS, marker=_MARKER):
    from mnemoseed_local.eval.realcorpus_recall.semantic_digest import semantic_digest

    return semantic_digest(
        table=table,
        scores=scores,
        marker=marker,
        config_toml=cfg,
        model_files=models,
    )


def test_fixed_values_frozen_and_slots(tmp_path):
    with _fx(tmp_path, _canonical, _CANONICAL) as (table, scores, _):
        got = _run(table, scores)
    assert (got.row_count, got.vector_sha256, got.score_sha256) == (2, _VECTOR, _SCORE)
    assert got.config_sha256 == "f4b01020c2287bdf60a7f9719bb13a72c1ff4e50552b57c5bfb7dcd2e2699039"
    assert got.model_sha256 == "4f48f6fabaa5421f57f8e717027e30f1af2b3512fd2d82ced11e0cbc7d3732ab"
    assert got.root_sha256 == "f9d8934bb4543d989f1fb3dc4eeabc106d836297db726bd4c28e127ad44afbd2"
    assert got.authority == "diagnostic"
    with pytest.raises(AttributeError):
        got.row_count = 3
    assert not hasattr(got, "__dict__")


def test_config_equivalence_input_isolation_and_mutation(tmp_path, monkeypatch):
    explicit = (
        b'preset="embedded"\n'
        b'recall={path="split",rescue_cue_min=0.2,rescue_floor=0.15}\n'
        b'storage={embed={dimension=2,driver="bge_m3_onnx",max_length=1024},'
        b'vector={dimensions=2,driver="lancedb_embedded"}}\n'
    )
    nested = b"[storage.vector]\ndimensions=2\n[storage.embed]\ndimension=2\n"
    int_cfg, float_cfg = _CFG + b"\nrecall.rescue_floor=1", _CFG + b"\nrecall.rescue_floor=1.0"
    reversed_models = dict(reversed(list(_MODELS.items())))
    with _fx(tmp_path, _canonical, _CANONICAL) as (table, scores, _):
        rows, changes, models = table.to_arrow().to_pylist(), scores.total_changes, dict(_MODELS)
        base = _run(table, scores)
        assert _run(table, scores, cfg=explicit).config_sha256 == base.config_sha256
        assert _run(table, scores, cfg=nested).config_sha256 == base.config_sha256
        int_run = _run(table, scores, cfg=int_cfg)
        float_run = _run(table, scores, cfg=float_cfg)
        assert int_run.config_sha256 == float_run.config_sha256
        assert int_run.root_sha256 == float_run.root_sha256
        reordered = _run(table, scores, models=reversed_models)
        assert reordered.model_sha256 == base.model_sha256
        assert reordered.root_sha256 == base.root_sha256
        (tmp_path / "unrelated.log").write_text("noise\n", encoding="utf-8")
        monkeypatch.setenv("MNEMOSEED_LOCAL_HOME", str(tmp_path / "other"))
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        assert _run(table, scores).root_sha256 == base.root_sha256
        assert table.to_arrow().to_pylist() == rows
        assert scores.total_changes == changes
    assert _MODELS == models


def test_component_sensitivity(tmp_path):
    with _fx(tmp_path, _canonical, _CANONICAL) as (table, scores, _):
        base = _run(table, scores)
        same = (base.row_count, base.vector_sha256, base.score_sha256, base.config_sha256)
        for name in _MODELS:
            got = _run(table, scores, models={**_MODELS, name: _MODELS[name] + b"x"})
            assert (got.row_count, got.vector_sha256, got.score_sha256, got.config_sha256) == same
            assert got.model_sha256 != base.model_sha256
            assert got.root_sha256 != base.root_sha256
        changed_cfg = _CFG + b"\nrecall.rescue_floor=0.5"
        gc = _run(table, scores, cfg=changed_cfg)
        same_cfg = (base.row_count, base.vector_sha256, base.score_sha256, base.model_sha256)
        assert (gc.row_count, gc.vector_sha256, gc.score_sha256, gc.model_sha256) == same_cfg
        assert gc.config_sha256 != base.config_sha256
        assert gc.root_sha256 != base.root_sha256


def test_invalid_config_and_models_raise(tmp_path):
    invalid_cfgs = [
        None,
        b"\xff",
        b"\xef\xbb\xbf" + _CFG,
        _CFG + b"\nstorage.vector.dimensions=2",
        _CFG + b"\nunknown=1",
        _CFG + b"\nstorage.embed.path='x'",
        _CFG + b"\nstorage.embed.preset='x'",
        _CFG + b"\nstorage.embed.graph='x'",
        _CFG + b"\nstorage.embed.driver='x'",
        _CFG + b"\nrecall.rescue_floor=0",
        _CFG + b"\nrecall.rescue_floor=true",
        _CFG + b"\nrecall.rescue_floor=nan",
        _CFG + b"\nstorage.embed.max_length=0",
        b"storage.vector.dimensions=2\nstorage.embed.dimension=2.5",
        b"storage.vector.dimensions=2\nstorage.embed.dimension=3",
    ]
    invalid_models = [
        None,
        {},
        {"model_quantized.onnx": b"x", "sparse_linear.pt": b"x"},
        {**_MODELS, "extra": b"x"},
        {**_MODELS, "tokenizer.json": b""},
        {**_MODELS, "tokenizer.json": "x"},
    ]
    with _fx(tmp_path, _canonical, _CANONICAL) as (table, scores, _):
        for cfg in invalid_cfgs:
            with pytest.raises(InvalidRun):
                _run(table, scores, cfg=cfg)
        for models in invalid_models:
            with pytest.raises(InvalidRun):
                _run(table, scores, models=models)


def test_semantic_digest_delete_matches_clean(tmp_path):
    ids = [f"s{i:04d}" for i in range(513)]
    updates = [ScoreUpdate(chunk_id, 0.5, 1.0, 2, None, 3) for chunk_id in ids]
    rows = _simple(["gone", *ids])
    with _fx(tmp_path / "d", rows, updates, delete="chunk_id = 'gone'") as (table, scores, _):
        result = _run(table, scores)
    with _fx(tmp_path / "c", _simple(ids[::-1]), updates) as (table, scores, _):
        clean = _run(table, scores)
    assert result == clean
    assert result.row_count == 513
    edited = _simple(ids)
    edited[0]["text"] = "changed"
    with _fx(tmp_path / "e", edited, updates) as (table, scores, _):
        changed = _run(table, scores)
    assert _changed(result, changed) == {"vector_sha256", "root_sha256"}
    assert changed.score_sha256 == result.score_sha256


def test_semantic_digest_invalid_runs(tmp_path):
    with _fx(tmp_path, _canonical, _CANONICAL) as (table, scores, _):
        with pytest.raises(InvalidRun):
            _run(table, scores, marker=None)
        with pytest.raises(InvalidRun):
            _run(table, None)
        with pytest.raises(InvalidRun):
            _run(table, scores, cfg=b"")
        with pytest.raises(InvalidRun):
            _run(None, scores)


def test_semantic_digest_wal_snapshots(tmp_path):
    with _fx(tmp_path, _canonical, _CANONICAL) as (table, scores, _):
        baseline = _run(table, scores)

        def read():
            with (
                closing(sqlite3.connect((tmp_path / "scores.db").as_uri() + "?mode=ro", uri=True)) as source,
                closing(sqlite3.connect(":memory:")) as memory,
            ):
                source.backup(memory)
                memory.execute("PRAGMA query_only=ON")
                memory.execute("BEGIN")
                return _run(table, memory)

        with closing(sqlite3.connect(tmp_path / "scores.db")) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE chunk_score SET decay_weight=0.75 WHERE chunk_id='z'")
            writer.commit()
            committed = read()
            assert _changed(baseline, committed) == {"score_sha256", "root_sha256"}
            writer.execute("UPDATE chunk_score SET decay_weight=0.875 WHERE chunk_id='z'")
            uncommitted = read()
            writer.rollback()
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            checkpoint = read()
        assert uncommitted == committed
        assert checkpoint == committed


class BadInput(dict):
    def items(self):
        raise OSError("bad")


class Twice(dict):
    def items(self):
        yield from super().items()
        yield "tokenizer.json", b"abc"


def _rejects(tmp_path, **kwargs):
    import unittest.mock

    from mnemoseed_local.eval.realcorpus_recall import semantic_digest as module

    with _fx(tmp_path, _canonical, _CANONICAL) as (table, scores, _):
        with unittest.mock.patch.object(
            module, "measure_snapshot_rows", wraps=module.measure_snapshot_rows
        ) as spy:
            with pytest.raises(InvalidRun):
                _run(table, scores, **kwargs)
        spy.assert_not_called()


def test_overlong_config_rejected_before_storage(tmp_path):
    _rejects(tmp_path, cfg=b"storage.embed.max_length=" + b"1" * 5300)


def test_deep_config_rejected_before_storage(tmp_path):
    _rejects(tmp_path, cfg=b"recall=" + b"[" * 3100 + b"]" * 3100)


def test_models_items_error_rejected_before_storage(tmp_path):
    _rejects(tmp_path, models=BadInput(_MODELS))


def test_duplicate_model_entries_rejected_before_storage(tmp_path):
    _rejects(tmp_path, models=Twice(_MODELS))
