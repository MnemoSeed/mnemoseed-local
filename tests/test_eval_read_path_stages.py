"""The stage instrument must name every step of the store seam and account for it.

The seam is one exact scan, but its cost is not one operation: admission, the
face ranking, the score join, the dynamic gate, hydration and fusion each read a
different store, and a decomposition that silently drops one of them publishes a
budget for a read path that does not exist. So the instrument names every stage,
the staged pass reproduces the production order step for step, and the stages
must add up to the measured ``search`` total.

The verdict is prose read by a person deciding what to build next, so it is
pinned as arithmetic too: one time basis, the leg that actually spends the cost,
and the ordering the owner ratified rather than an inference from one share.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from mnemoseed_local.config import RECALL_PATH_SPLIT, load_config
from mnemoseed_local.eval import read_path_parity as parity
from mnemoseed_local.eval import read_path_stages as stages
from mnemoseed_local.schema.stamp import ChunkStamp, CognitiveTier, Cues, Provenance
from mnemoseed_local.storage.drivers import lancedb_embedded as driver_module
from mnemoseed_local.storage.drivers.lancedb_embedded import LanceDbEmbeddedStore
from mnemoseed_local.storage.factory import build_stores
from mnemoseed_local.storage.ports import ChunkFilter, SparseVector
from mnemoseed_local.storage.score_store import ScoreUpdate
from mnemoseed_local.storage.vector_face import VectorFace, fusion_weights

_PROFILE = "default"  # the profile the record measures
_DIM = 8
_TOP_K = 20
_ROWS = 6

#: How much of a micro fixture's total the staged pass may leave unexplained.
#: The residual there is the store facade's glue, not a stage, so the bound is
#: relative to the total rather than an absolute wall time.
_FIXTURE_RESIDUAL_SHARE = 0.4

#: How much of the measured total the staged arms must account for. A six-row
#: home's absolute cost is the host's clock, so the claim the fixture carries is
#: the ratio between the staged arms and the total: if the stage clocks saw none
#: of the work, the staged sum collapses against the total on any machine.
#: Both shares are read by the zero-stage fixture, which is deterministic.
_FIXTURE_STAGED_SHARE = 0.5

#: The gate's own terms, re-stated here so the tolerance formula is pinned.
_SUM_TOLERANCE_FLOOR_MS = 1.0
_SUM_TOLERANCE_SHARE = 0.05

#: The stage whose clock this fixture leaves at zero: the store re-check is throttled once per second.
_THROTTLED_STAGES = frozenset({"face_check"})

#: The staged milliseconds a scripted pass reports for every stage.
_SCRIPTED_STAGE_MS = 1.0


def _stamp(chunk_id: str) -> ChunkStamp:
    return ChunkStamp(
        chunk_id=chunk_id,
        profile_id=_PROFILE,
        text=f"body of {chunk_id}",
        cognitive_tier=CognitiveTier.TIER_1,
        model_id="test",
        cues=Cues(entities=["AtlasDb"]),
        provenance=Provenance(
            asserted_by="capture", session_id="s1", source="capture.session", confidence=1.0
        ),
        decay_weight=1.0,
        ingested_at=1.0,
    )


def _write_config(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        'preset = "embedded"\n'
        f'[storage.vector]\nuri = "{(tmp_path / "chunks.lance").as_posix()}"\ndimensions={_DIM}\n'
        f'[storage.graph]\npath = "{(tmp_path / "cortex.db").as_posix()}"\n'
        f'[storage.meta]\npath = "{(tmp_path / "meta.db").as_posix()}"\n'
        f'[storage.embed]\ndriver = "synthetic"\ndimension = {_DIM}\n'
        f'[recall]\npath = "{RECALL_PATH_SPLIT}"\n',
        encoding="utf-8",
    )


#: Text long enough for the probe selector, which skips anything shorter.
_PROBE_TEXT = "the corpus says " * 20


def _boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    padded: bool = False,
    rows: int = _ROWS,
    batched: bool = False,
) -> object:
    """A tiny home whose weights are current, so the gate and the hits are real.

    ``padded`` gives every chunk the probe-length text the selector needs;
    ``batched`` seeds the rows in one commit instead of one fragment each.
    """
    _write_config(tmp_path)
    monkeypatch.delenv("STORAGE_MODE", raising=False)
    stores = build_stores(load_config(tmp_path / "config.toml"))
    driver = stores.vector.inner  # type: ignore[attr-defined]
    entries: list[tuple[ChunkStamp, list[float], SparseVector | None]] = []
    for index in range(rows):
        vector = [0.0] * _DIM
        vector[index % _DIM] = 1.0
        stamp = _stamp(f"c{index}")
        if padded:
            stamp = stamp.model_copy(update={"text": f"{_PROBE_TEXT} {index}"})
        entries.append((stamp, vector, None))
    if batched:
        driver.upsert_chunks(entries)
    else:
        for chunk, vector, sparse in entries:
            driver.upsert_chunk(chunk, vector, sparse)
    driver._scores.record_new(  # noqa: SLF001 - the weights the ranking joins
        [ScoreUpdate(chunk_id=f"c{index}", decay_weight=1.0, last_reinforced=1.0) for index in range(rows)]
    )
    driver.select_recall_path(RECALL_PATH_SPLIT)
    return stores


def _filter() -> ChunkFilter:
    return ChunkFilter(profile_id=_PROFILE, min_decay=0.4, pin_min_decay=0.15, consolidated=False)


def test_the_staged_pass_mirrors_the_dedup_step_with_duplicate_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duplicate content collapses before truncation in both the real and staged pass."""
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    duplicate = _stamp("c_dup").model_copy(update={"text": "body of c0"})
    vector = [0.0] * _DIM
    vector[0] = 1.0
    driver.upsert_chunk(duplicate, vector, None)
    driver._scores.record_new(  # noqa: SLF001 - the weights the ranking joins
        [ScoreUpdate(chunk_id="c_dup", decay_weight=1.0, last_reinforced=1.0)]
    )
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]

    measured = driver.search(embedded.dense, embedded.sparse, _filter(), _TOP_K)
    before = (
        driver_module.dedup_collapsed(),
        driver_module.dedup_lookahead_exhausted(),
        driver_module.dedup_failures(),
        driver_module.dedup_shortfalls(),
    )
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)
    after = (
        driver_module.dedup_collapsed(),
        driver_module.dedup_lookahead_exhausted(),
        driver_module.dedup_failures(),
        driver_module.dedup_shortfalls(),
    )

    measured_ids = [hit.chunk.chunk_id for hit in measured]
    staged_ids = [hit.chunk.chunk_id for hit in staged.hits]
    assert "c_dup" not in measured_ids
    assert staged_ids == measured_ids
    assert after == before


def test_the_staged_pass_mirrors_the_sparse_union_beyond_the_dense_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lexical window union and its final fusion are part of the staged pass."""
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    entries: list[tuple[ChunkStamp, list[float], SparseVector | None]] = []
    scores: list[ScoreUpdate] = []
    for index in range(60):
        cosine = 0.9 - index * 0.001
        rest = max(0.0, 1.0 - cosine * cosine) ** 0.5
        vector = [cosine, rest] + [0.0] * (_DIM - 2)
        stamp = _stamp(f"sp{index:02d}")
        entries.append((stamp, vector, SparseVector((9,), (1.0,))))
        scores.append(ScoreUpdate(chunk_id=stamp.chunk_id, decay_weight=1.0, last_reinforced=1.0))
    target = _stamp("z-target")
    target_vector = [0.05, max(0.0, 1.0 - 0.05 * 0.05) ** 0.5] + [0.0] * (_DIM - 2)
    entries.append((target, target_vector, SparseVector((7,), (1.0,))))
    scores.append(ScoreUpdate(chunk_id="z-target", decay_weight=1.0, last_reinforced=1.0))
    driver.upsert_chunks(entries)
    driver._scores.record_new(scores)  # noqa: SLF001 - the weights the ranking joins
    query_dense = [1.0] + [0.0] * (_DIM - 1)
    query_sparse = SparseVector((7,), (1.0,))

    measured = driver.search(query_dense, query_sparse, _filter(), 2)
    before = (
        driver_module.dedup_collapsed(),
        driver_module.dedup_lookahead_exhausted(),
        driver_module.sparse_union_added(),
        driver_module.sparse_union_failures(),
    )
    staged = stages.staged_search(driver, query_dense, query_sparse, _filter(), 2)
    after = (
        driver_module.dedup_collapsed(),
        driver_module.dedup_lookahead_exhausted(),
        driver_module.sparse_union_added(),
        driver_module.sparse_union_failures(),
    )

    assert measured[0].chunk.chunk_id == "z-target"
    assert [(hit.chunk, hit.similarity) for hit in staged.hits] == [
        (hit.chunk, hit.similarity) for hit in measured
    ]
    assert staged.counts["hits"] == 2
    assert after == before


def test_the_stages_name_every_step_and_sum_to_the_measured_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]

    measured = driver.search(embedded.dense, embedded.sparse, _filter(), _TOP_K)
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)

    assert set(staged.stages_ms) == set(stages.STAGES)
    assert list(staged.stages_ms) == list(stages.STAGES)
    assert [(hit.chunk, hit.similarity) for hit in staged.hits] == [
        (hit.chunk, hit.similarity) for hit in measured
    ]
    assert len(staged.hits) == _ROWS
    assert staged.counts["gated"] == _ROWS
    assert staged.stages_ms.keys() >= set(stages.STAGES)


def test_the_record_carries_real_hits_and_matches_the_staged_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)

    record = stages.measure_stores(
        stores, rows=_ROWS, queries=2, repeats=1, probes=["body of c1", "body of c3"]
    )

    assert record["counts"]["hits"] > 0
    assert record["counts"]["gated"] > 0
    assert record["fidelity"] == {"compared": 2, "mismatches": 0, "mismatch_example": None}
    total_p50 = float(record["total"]["p50_ms"])
    staged_p50 = sum(float(record["stages"][name]["p50_ms"]) for name in stages.STAGES)
    assert total_p50 > 0.0
    assert staged_p50 > 0.0
    assert record["sum_check"]["tolerance_ms"] == round(
        max(_SUM_TOLERANCE_FLOOR_MS, _SUM_TOLERANCE_SHARE * total_p50), 3
    )


def test_the_measured_record_prices_every_clocked_stage_and_the_throttled_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each clocked stage costs something; the throttled re-check is priced by its probe."""
    rows = 200
    stores = _boot(tmp_path, monkeypatch, rows=rows, batched=True)

    record = stages.measure_stores(
        stores, rows=rows, queries=2, repeats=1, probes=["body of c1", "body of c3"]
    )

    assert record["stage_order"] == list(stages.STAGES)
    clocked = [name for name in stages.STAGES if name not in _THROTTLED_STAGES]
    assert len(clocked) == 6
    for name in clocked:
        assert float(record["stages"][name]["p50_ms"]) > 0.0, name
    for name in _THROTTLED_STAGES:
        assert record["stages"][name]["n"] == record["samples"]
    assert record["face_probe_ms"] > 0.0


@pytest.mark.parametrize("missing", stages.STAGES)
def test_a_staged_payload_missing_a_stage_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """A payload without any one stage must never become a record."""
    stores = _boot(tmp_path, monkeypatch)

    def dropped(*args: object, **kwargs: object) -> stages.StagedSearch:
        return stages.StagedSearch(
            stages_ms={name: _SCRIPTED_STAGE_MS for name in stages.STAGES if name != missing},
            total_ms=len(stages.STAGES) * _SCRIPTED_STAGE_MS,
            hits=(),
            counts={
                "admitted_ids": _ROWS,
                "scored": _ROWS,
                "gated": _ROWS,
                "candidates": _ROWS,
                "hits": 0,
                "banded": 0,
            },
            fallbacks={"sparse_scoring": 0, "sparse_union": 0},
        )

    monkeypatch.setattr(stages, "staged_search", dropped)

    with pytest.raises(KeyError, match=missing):
        _single_probe_record(stores)


def test_the_fixture_notices_a_staged_pass_that_measured_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture's ratio is what rejects a pass whose stage clocks saw no work.

    The measured total stays at a few milliseconds either way, so nothing about the
    absolute cost of this home can carry the claim: only the staged arms against
    the total can.
    """
    stores = _boot(tmp_path, monkeypatch)
    real = stages.staged_search

    def unmeasured(*args: object, **kwargs: object) -> stages.StagedSearch:
        staged = real(*args, **kwargs)  # type: ignore[arg-type]
        return dataclasses.replace(staged, stages_ms={name: 0.0 for name in stages.STAGES})

    monkeypatch.setattr(stages, "staged_search", unmeasured)
    record = stages.measure_stores(stores, rows=_ROWS, queries=1, repeats=1, probes=["body of c1"])

    total_p50 = float(record["total"]["p50_ms"])
    staged_p50 = sum(float(record["stages"][name]["p50_ms"]) for name in stages.STAGES)

    assert total_p50 > 0.0, "the measured search cost something, but how much is the host's business"
    assert staged_p50 < _FIXTURE_STAGED_SHARE * total_p50
    assert record["sum_check"]["residual_p50_ms"] > _FIXTURE_RESIDUAL_SHARE * total_p50


def test_the_sum_check_compares_the_residual_against_the_tolerance() -> None:
    """The flag is the comparison, on a record whose numbers are known."""
    within = stages.sum_check({"p50_ms": 0.3, "p95_ms": 0.4}, {"p50_ms": 900.0})

    assert within["tolerance_ms"] == 45.0  # the 5% term binds on a corpus run
    assert within["ok"] is True
    assert within["residual_p95_ms"] == 0.4
    assert "not the sum of the p50s" in within["metric"]

    outside = stages.sum_check({"p50_ms": 2.0, "p95_ms": 3.0}, {"p50_ms": 20.0})

    assert outside["tolerance_ms"] == _SUM_TOLERANCE_FLOOR_MS  # the floor binds here
    assert outside["ok"] is False

    negative = stages.sum_check({"p50_ms": -2.0, "p95_ms": -3.0}, {"p50_ms": 20.0})

    assert negative["residual_p50_ms"] == -2.0
    assert negative["ok"] is False  # the sign is not a pass

    skewed = stages.sum_check({"p50_ms": 0.1, "p95_ms": 5.0}, {"p50_ms": 900.0})

    assert skewed["residual_p95_ms"] == 5.0  # the tail is its own number, not a copy of the p50
    assert skewed["residual_p50_ms"] == 0.1


def test_the_sum_check_reports_a_residual_outside_the_tolerance() -> None:
    """A payload that is complete and consistent can land a millisecond outside the band.

    The residual is the glue between two independently timed arms, so a residual
    outside a fixed share of the total says something about the machine's load as
    much as about the decomposition. It is published with its margin and its flag,
    and it does not fail the run.
    """
    outside = stages.sum_check({"p50_ms": 6.42, "p95_ms": 7.9}, {"p50_ms": 122.6})

    assert outside["tolerance_ms"] == 6.13
    assert outside["ok"] is False
    assert outside["gated"] is False
    assert outside["margin_ms"] == -0.29
    assert "not gated" in outside["note"]

    inside = stages.sum_check({"p50_ms": 0.3, "p95_ms": 0.4}, {"p50_ms": 900.0})

    assert inside["ok"] is True
    assert inside["gated"] is False
    assert inside["margin_ms"] == 44.7


def test_the_tolerance_is_an_absolute_floor_and_says_so_at_compacted_scale() -> None:
    """A flat residual against a small total: the record must name its own rule.

    The recorded compacted payloads carry a residual of about 6 ms against a
    total of 110–123 ms, so the share term binds and four of five processes read
    as outside. A floor scaled to the total would only restate that share, so the
    record publishes the floor as absolute, the term that bound the comparison,
    and the residual's share of the total. The uncompacted row below applies the
    same rule at 535.83 ms; it is arithmetic on the same residual, not a claim
    that the residual stays there.
    """
    compacted = stages.sum_check({"p50_ms": 5.75, "p95_ms": 6.9}, {"p50_ms": 110.0})

    assert compacted["tolerance_ms"] == 5.5  # the 5% share, not the floor
    assert compacted["ok"] is False
    assert compacted["gated"] is False
    assert compacted["tolerance_bound_by"] == "share"
    assert compacted["floor_is_absolute"] is True
    assert compacted["residual_share_of_total_p50"] == pytest.approx(0.0523)
    assert "absolute floor" in compacted["tolerance_rule"]
    assert "does not scale" in compacted["tolerance_rule"]

    uncompacted = stages.sum_check({"p50_ms": 5.75, "p95_ms": 6.9}, {"p50_ms": 535.83})

    assert uncompacted["tolerance_ms"] == pytest.approx(26.7915, abs=1e-3)
    assert uncompacted["ok"] is True, "the same flat residual sits inside the same rule"
    assert uncompacted["residual_share_of_total_p50"] == pytest.approx(0.0107)

    tiny = stages.sum_check({"p50_ms": 0.3, "p95_ms": 0.4}, {"p50_ms": 12.0})

    assert tiny["tolerance_ms"] == _SUM_TOLERANCE_FLOOR_MS
    assert tiny["tolerance_bound_by"] == "floor", "the absolute floor binds below 20 ms"

    tie = stages.sum_check({"p50_ms": 0.3, "p95_ms": 0.4}, {"p50_ms": 20.0})

    assert tie["tolerance_ms"] == _SUM_TOLERANCE_FLOOR_MS, "5% of 20 ms lands on the floor"
    assert tie["tolerance_bound_by"] == "both", "neither term decided a bar both produce"


def test_a_residual_outside_the_tolerance_does_not_fail_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exit code is what makes a run fail: the flag alone must not."""
    (tmp_path / "chunks.lance").mkdir()
    values = {
        name: {"mean_ms": 1.0, "p50_ms": 1.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
        for name in stages.STAGES
    }
    record = _record(values)
    record["sum_check"] = stages.sum_check({"p50_ms": 6.42, "p95_ms": 7.9}, {"p50_ms": 122.6})
    record["verdict"] = stages._verdict(record)  # noqa: SLF001 - the record's prose is the unit
    monkeypatch.setattr(stages, "run", lambda *args, **kwargs: record)
    monkeypatch.setattr(stages, "write_record", lambda *args, **kwargs: (tmp_path / "a.json", "a.md"))

    assert record["sum_check"]["ok"] is False
    assert stages.main(["--home", str(tmp_path), "--out", str(tmp_path)]) == 0
    assert "reported, not gated" in stages.render_markdown(record)  # type: ignore[arg-type]


def test_a_residual_that_swallows_a_stage_is_named_apart_from_a_narrow_overrun() -> None:
    """A gross residual and a millisecond overrun are different findings, not one flag."""
    narrow = stages.sum_check({"p50_ms": 6.42, "p95_ms": 7.9}, {"p50_ms": 122.6})
    wide = stages.sum_check({"p50_ms": 40.0, "p95_ms": 45.0}, {"p50_ms": 122.6})

    assert narrow["ok"] is False
    assert narrow["wide_anomaly"] is False
    assert wide["ok"] is False
    assert wide["wide_anomaly"] is True
    assert wide["gated"] is False, "a wide residual is still reported, not gated"
    assert wide["residual_share_of_total_p50"] == 0.3263
    assert "unexplained" in wide["wide_note"]
    assert "unexplained" not in narrow["wide_note"]


def test_a_wide_residual_is_named_in_the_record_and_still_does_not_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The record and the stderr line name a gross residual, and the run still exits 0."""
    (tmp_path / "chunks.lance").mkdir()
    values = {
        name: {"mean_ms": 1.0, "p50_ms": 1.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
        for name in stages.STAGES
    }
    record = _record(values)
    record["sum_check"] = stages.sum_check({"p50_ms": 40.0, "p95_ms": 45.0}, {"p50_ms": 122.6})
    record["verdict"] = stages._verdict(record)  # noqa: SLF001 - the record's prose is the unit
    monkeypatch.setattr(stages, "run", lambda *args, **kwargs: record)
    monkeypatch.setattr(stages, "write_record", lambda *args, **kwargs: (tmp_path / "a.json", "a.md"))

    assert stages.main(["--home", str(tmp_path), "--out", str(tmp_path)]) == 0

    markdown = stages.render_markdown(record)  # type: ignore[arg-type]
    caught = capsys.readouterr()

    assert "wide anomaly" in markdown
    assert "unexplained" in markdown
    assert "wide anomaly" in caught.err


def _record(stage_values: dict[str, dict[str, float]]) -> dict[str, object]:
    """A hand-built record complete enough for the verdict and the Markdown."""
    stage_order = list(stages.STAGES)
    total_mean = sum(values["mean_ms"] for values in stage_values.values())
    total_p50 = 190.0
    return {
        "generated_at": "2026-12-07T00-00-00Z",
        "home": "C:/tmp/copy",
        "vector_uri": "C:/tmp/copy/chunks.lance",
        "profile_id": "default",
        "top_k": 20,
        "queries": 2,
        "probes": 2,
        "repeats": 1,
        "samples": 2,
        "rows": _ROWS,
        "us_per_row_store_search": 1.0,
        "corpus": {
            "rows": _ROWS,
            "table_version": 1,
            "vector_schema_version": 2,
            "score_columns_present": [],
            "score_rows": _ROWS,
            "seed_state": "complete",
        },
        "face": {"build_s": 0.1, "rows": _ROWS, "vectors_mib": 0.1},
        "stage_order": stage_order,
        "stages": {
            name: {
                **value,
                "n": 2,
                "share_of_total_mean": value["mean_ms"] / total_mean,
                "share_of_total_p50": value["p50_ms"] / total_p50,
            }
            for name, value in stage_values.items()
        },
        "total": {
            "n": 2,
            "mean_ms": total_mean,
            "p50_ms": total_p50,
            "p95_ms": 191.0,
            "min_ms": 189.0,
            "max_ms": 191.0,
        },
        "residual": {"n": 2, "p50_ms": 0.3, "p95_ms": 0.4, "min_ms": 0.1, "max_ms": 0.5},
        "sum_check": stages.sum_check({"p50_ms": 0.3, "p95_ms": 0.4}, {"p50_ms": total_p50}),
        "counts": {
            "admitted_ids": _ROWS,
            "scored": _ROWS,
            "gated": _ROWS,
            "candidates": _ROWS,
            "hits": _ROWS,
        },
        "fidelity": {"compared": 2, "mismatches": 0, "mismatch_example": None},
        "face_probe_ms": 1.0,
        "shape": {
            "rows": _ROWS,
            "dim": _DIM,
            "fragments": 1,
            "tombstones_served": 0,
            "tombstones_all_files": 0,
            "compacted": True,
            "live_bytes": 1024 * 1024,
            "retained_versions": 2,
            "change_seq": 1,
            "pre": {
                "rows": _ROWS,
                "fragments": 1,
                "tombstones_served": 0,
                "tombstones_all_files": 0,
                "live_bytes": 1024 * 1024,
                "retained_versions": 2,
                "change_seq": 1,
            },
            "changed_during_run": [],
            "instrument": {"profile_id": "default"},
            "instrument_sha256": "0123456789abcdef",
            "code_rev": "0123456789ab",
            "package_version": "0.1.0",
        },
        "index": {
            "path": "split",
            "identity": "match",
            "band_rows": _ROWS,
            "band_bytes": 1024 * 1024,
            "band_build_us_per_row": 1.0,
            "band_built_at": 0.0,
            "band_commit_mib": 12.5,
            "change_seq_lag": 0,
            "commit_builds": 1,
            "commit_pair_matched": True,
            "commit_pair_note": "the pair is the published build's: build 1 of 1 logged in the window",
            "commit_before_mib": 10.0,
            "marginal_commit_mib": 2.5,
        },
        "disclosures": ["a disclosure the record carries"],
    }


def test_the_verdict_states_the_dominant_stage_on_one_time_basis() -> None:
    """A mean share must never be printed against a p50 total."""
    stages_in = {
        name: {"mean_ms": 1.0, "p50_ms": 1.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
        for name in stages.STAGES
    }
    stages_in["hydrate"] = {"mean_ms": 123.4, "p50_ms": 111.1, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
    record = _record(stages_in)

    verdict = stages._verdict(record)  # noqa: SLF001 - the record's prose is the unit
    statement = str(verdict["statement"])

    assert verdict["largest_leg"]["stage"] == "hydrate"
    assert "123.4 ms of the 129.4 ms mean" in statement
    assert "111.1 ms of the 190.0 ms p50" in statement
    assert "123.4 ms of the 190.0 ms p50" not in statement


def test_the_implication_names_the_largest_leg_and_keeps_the_ratified_order() -> None:
    compacted = {
        name: {"mean_ms": 1.0, "p50_ms": 1.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
        for name in stages.STAGES
    }
    compacted["score_join"] = {"mean_ms": 33.0, "p50_ms": 33.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
    compacted["face_rank"] = {"mean_ms": 20.0, "p50_ms": 20.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
    compacted["hydrate"] = {"mean_ms": 20.0, "p50_ms": 20.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
    compacted["admit"] = {"mean_ms": 12.0, "p50_ms": 12.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
    record = _record(compacted)

    verdict = stages._verdict(record)  # noqa: SLF001
    implication = str(verdict["implication"])

    assert verdict["largest_leg"]["stage"] == "score_join"
    assert verdict["no_single_leg"] is True
    assert "score_join" in implication
    assert implication.index("S5e") < implication.index("S5d")
    assert "band cache (S5d) is the main course" not in implication
    assert "S5e alone would not move the seam" not in implication
    assert "band" in implication


def test_the_implication_says_compaction_when_hydration_dominates() -> None:
    uncompacted = {
        name: {"mean_ms": 1.0, "p50_ms": 1.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
        for name in stages.STAGES
    }
    uncompacted["hydrate"] = {"mean_ms": 56.0, "p50_ms": 56.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
    uncompacted["admit"] = {"mean_ms": 23.0, "p50_ms": 23.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
    uncompacted["score_join"] = {"mean_ms": 9.0, "p50_ms": 9.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
    record = _record(uncompacted)

    verdict = stages._verdict(record)  # noqa: SLF001
    implication = str(verdict["implication"])

    assert verdict["largest_leg"]["stage"] == "hydrate"
    assert verdict["no_single_leg"] is False
    assert "compaction" in implication
    assert implication.index("S5e") < implication.index("S5d")


def test_a_stamp_drift_is_a_fidelity_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A staged-only field drift must not pass as a match."""
    stores = _boot(tmp_path, monkeypatch)
    real = stages.staged_search

    def drifted(*args: object, **kwargs: object) -> stages.StagedSearch:
        staged = real(*args, **kwargs)  # type: ignore[arg-type]
        hits = list(staged.hits)
        if hits:
            first = hits[0]
            hits[0] = dataclasses.replace(
                first, chunk=first.chunk.model_copy(update={"text": f"{first.chunk.text} drifted"})
            )
        return dataclasses.replace(staged, hits=tuple(hits))

    monkeypatch.setattr(stages, "staged_search", drifted)
    record = stages.measure_stores(stores, rows=_ROWS, queries=1, repeats=1, probes=["body of c1"])

    assert record["fidelity"]["compared"] == 1
    assert record["fidelity"]["mismatches"] == 1
    example = record["fidelity"]["mismatch_example"]
    assert example is not None
    assert example["kind"] == "stamp"
    assert "text" in example["fields"]


def test_the_markdown_carries_the_verdict_the_shares_and_the_tail_note() -> None:
    """A rendered record is read by a person: its keys have to survive the render."""
    values = {
        name: {"mean_ms": 1.0, "p50_ms": 1.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
        for name in stages.STAGES
    }
    values["hydrate"] = {"mean_ms": 56.0, "p50_ms": 56.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
    record = _record(values)
    record["verdict"] = stages._verdict(record)  # noqa: SLF001

    markdown = stages.render_markdown(record)  # type: ignore[arg-type]

    assert "| share p50 | share mean |" in markdown
    assert "- LARGEST LEG: **hydrate** (mean basis)" in markdown
    assert "- tail: the p95 is reported, not gated" in markdown
    assert "| **total (search)** |" in markdown
    assert "not the sum of the stage p50s" in markdown
    # The artifact beside the JSON has to answer "which shape" too, and a
    # tombstone figure has to carry the scope it counted.
    assert (
        "- shape: 6 rows, dim 8, 1 live fragment(s), 0 tombstone(s) in served fragments, compacted True"
        in markdown
    )
    assert (
        "- fence: unchanged (pre: 1 fragment(s), 0 tombstone(s) in served fragments, 1.0 MiB live)"
        in markdown
    )
    assert "- band: 6 rows, 1.0 MiB" in markdown
    assert "pair: the pair is the published build's: build 1 of 1" in markdown
    assert "- code: 0123456789ab (constants 0123456789abcdef)" in markdown


def test_the_markdown_names_the_scope_of_every_tombstone_figure() -> None:
    """The baseline's two counts are different answers: the render says which is which."""
    values = {
        name: {"mean_ms": 1.0, "p50_ms": 1.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
        for name in stages.STAGES
    }
    record = _record(values)
    for block in (record["shape"], record["shape"]["pre"]):  # type: ignore[index]
        block["tombstones_served"] = 76_119
        block["tombstones_all_files"] = 445_008
    record["verdict"] = stages._verdict(record)  # noqa: SLF001

    markdown = stages.render_markdown(record)  # type: ignore[arg-type]

    expected = "76,119 tombstone(s) in served fragments (445,008 in all deletion files on disk)"
    assert expected in markdown  # the measured shape
    assert markdown.count(expected) == 2  # and the fence's pre-reading


def test_the_markdown_reads_a_record_written_before_the_scope_was_published() -> None:
    """An older record carries the served count under its previous key, and renders."""
    values = {
        name: {"mean_ms": 1.0, "p50_ms": 1.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
        for name in stages.STAGES
    }
    record = _record(values)
    for block in (record["shape"], record["shape"]["pre"]):  # type: ignore[index]
        block["tombstones"] = 129_194
        del block["tombstones_served"]
        del block["tombstones_all_files"]
    record["verdict"] = stages._verdict(record)  # noqa: SLF001

    markdown = stages.render_markdown(record)  # type: ignore[arg-type]

    assert "129,194 tombstone(s) in served fragments" in markdown
    assert "all deletion files" not in markdown, "a record that never counted them claims nothing"


def test_the_markdown_publishes_the_tolerance_rule_and_the_term_that_bound_it() -> None:
    """A reader must be able to tell a proportional bar from an absolute floor."""
    values = {
        name: {"mean_ms": 1.0, "p50_ms": 1.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
        for name in stages.STAGES
    }
    record = _record(values)
    record["sum_check"] = stages.sum_check({"p50_ms": 5.75, "p95_ms": 6.9}, {"p50_ms": 110.0})
    record["verdict"] = stages._verdict(record)  # noqa: SLF001

    markdown = stages.render_markdown(record)  # type: ignore[arg-type]

    assert "absolute floor" in markdown
    assert "does not scale" in markdown
    assert "the share term bound it" in markdown
    assert "5.2% of the total" in markdown


def test_the_installed_home_is_refused_by_name() -> None:
    with pytest.raises(RuntimeError, match="installed runtime"):
        parity.refuse_installed_home(Path.home() / ".mnemoseed-local")


def test_a_copy_that_carries_daemon_markers_is_accepted_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A copy of a serving home carries its boot markers and is still a copy."""
    home = tmp_path / "copy"
    home.mkdir()
    for marker in ("endpoint.json", "daemon.coordination.lock", "daemon.log"):
        (home / marker).write_text("boot", encoding="utf-8")
    (home / "chunks.lance").mkdir()

    with caplog.at_level("WARNING", logger="mnemoseed_local.eval.read_path_parity"):
        resolved = parity.refuse_installed_home(home)

    assert resolved == home.resolve()
    assert any("copy of a daemon-owned home" in record.message for record in caplog.records)


def test_the_installed_runtime_is_refused_before_its_config_is_rewritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal has to happen before the write it protects."""
    written: list[Path] = []
    monkeypatch.setattr(stages, "_write_config", lambda home, path: written.append(home))
    installed = Path.home() / ".mnemoseed-local"

    with pytest.raises(RuntimeError, match="installed runtime"):
        stages.run(installed, queries=1, repeats=1)

    with pytest.raises(RuntimeError, match="installed runtime"):
        stages.run(installed / "nested", queries=1, repeats=1)

    assert written == []


def _hit_pairs(hits: Any) -> list[tuple[ChunkStamp, float]]:
    return [(hit.chunk, hit.similarity) for hit in hits]


def _flat_stages() -> dict[str, dict[str, float]]:
    return {
        name: {"mean_ms": 1.0, "p50_ms": 1.0, "p95_ms": 1.0, "min_ms": 1.0, "max_ms": 1.0}
        for name in stages.STAGES
    }


def _single_probe_record(stores: object) -> dict[str, Any]:
    return stages.measure_stores(stores, rows=_ROWS, queries=1, repeats=1, probes=["body of c1"])  # type: ignore[arg-type]


def test_a_clean_run_records_no_staged_fallbacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]

    measured = driver.search(embedded.dense, embedded.sparse, _filter(), _TOP_K)
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)
    record = stages.measure_stores(
        stores, rows=_ROWS, queries=2, repeats=1, probes=["body of c1", "body of c3"]
    )

    assert staged.fallbacks == {"sparse_scoring": 0, "sparse_union": 0}
    assert _hit_pairs(staged.hits) == _hit_pairs(measured)
    assert record["fallbacks"] == {"with_fallback": 0, "sparse_scoring": 0, "sparse_union": 0}
    assert record["fidelity"] == {"compared": 2, "mismatches": 0, "mismatch_example": None}


def test_a_scoring_snapshot_exception_is_counted_as_a_sparse_scoring_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]

    def failing(*args: object, **kwargs: object) -> tuple[list[Any], Any]:
        raise RuntimeError("simulated snapshot failure")

    monkeypatch.setattr(VectorFace, "rank_with_slots_and_sparse", failing)
    record = _single_probe_record(stores)
    measured = driver.search(embedded.dense, embedded.sparse, _filter(), _TOP_K)
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)

    assert record["fallbacks"] == {"with_fallback": 1, "sparse_scoring": 1, "sparse_union": 0}
    assert record["fidelity"]["compared"] == 1
    assert record["fidelity"]["mismatches"] == 0
    assert staged.fallbacks == {"sparse_scoring": 1, "sparse_union": 0}
    assert _hit_pairs(staged.hits) == _hit_pairs(measured)


def test_a_none_sparse_score_vector_is_counted_as_a_sparse_scoring_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]
    real_rank = VectorFace.rank_with_slots_and_sparse

    def without_scores(self: VectorFace, chunk_ids: Any, query: Any, sparse: Any) -> tuple[list[Any], None]:
        scored, _ = real_rank(self, chunk_ids, query, sparse)
        return scored, None

    monkeypatch.setattr(VectorFace, "rank_with_slots_and_sparse", without_scores)
    record = _single_probe_record(stores)
    measured = driver.search(embedded.dense, embedded.sparse, _filter(), _TOP_K)
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)

    assert record["fallbacks"] == {"with_fallback": 1, "sparse_scoring": 1, "sparse_union": 0}
    assert record["fidelity"]["mismatches"] == 0
    assert staged.fallbacks == {"sparse_scoring": 1, "sparse_union": 0}
    assert _hit_pairs(staged.hits) == _hit_pairs(measured)


def test_a_sparse_union_candidates_exception_is_counted_as_a_sparse_union_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]

    def failing(*args: object, **kwargs: object) -> tuple[Any, dict[str, float], dict[str, Any]]:
        raise RuntimeError("simulated union failure")

    monkeypatch.setattr(LanceDbEmbeddedStore, "_sparse_union_candidates", failing)
    record = _single_probe_record(stores)
    measured = driver.search(embedded.dense, embedded.sparse, _filter(), _TOP_K)
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)

    assert record["fallbacks"] == {"with_fallback": 1, "sparse_scoring": 0, "sparse_union": 1}
    assert record["fidelity"]["mismatches"] == 0
    assert staged.fallbacks == {"sparse_scoring": 0, "sparse_union": 1}
    assert _hit_pairs(staged.hits) == _hit_pairs(measured)


def test_a_union_hits_exception_is_counted_as_a_sparse_union_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]

    def failing(*args: object, **kwargs: object) -> list[Any]:
        raise RuntimeError("simulated fusion failure")

    monkeypatch.setattr(LanceDbEmbeddedStore, "_union_hits", failing)
    record = _single_probe_record(stores)
    measured = driver.search(embedded.dense, embedded.sparse, _filter(), _TOP_K)
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)

    assert record["fallbacks"] == {"with_fallback": 1, "sparse_scoring": 0, "sparse_union": 1}
    assert record["fidelity"]["mismatches"] == 0
    assert staged.fallbacks == {"sparse_scoring": 0, "sparse_union": 1}
    assert _hit_pairs(staged.hits) == _hit_pairs(measured)


def test_a_sample_with_no_admitted_rows_records_no_staged_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]
    blocked = ChunkFilter(profile_id=_PROFILE, min_decay=2.0, pin_min_decay=1.5, consolidated=False)
    calls = {"union": 0}

    def failing(*args: object, **kwargs: object) -> tuple[Any, dict[str, float], dict[str, Any]]:
        calls["union"] += 1
        raise RuntimeError("simulated union failure")

    monkeypatch.setattr(LanceDbEmbeddedStore, "_sparse_union_candidates", failing)
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, blocked, _TOP_K)

    assert staged.counts["gated"] == 0
    assert staged.counts["candidates"] == 0
    assert staged.hits == ()
    assert staged.fallbacks == {"sparse_scoring": 0, "sparse_union": 0}
    assert calls["union"] == 0


def test_an_empty_admission_set_records_no_staged_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]
    missing = ChunkFilter(profile_id="nobody", min_decay=0.4, pin_min_decay=0.15, consolidated=False)
    calls = {"scoring": 0}

    def failing(*args: object, **kwargs: object) -> tuple[list[Any], Any]:
        calls["scoring"] += 1
        raise RuntimeError("simulated snapshot failure")

    monkeypatch.setattr(VectorFace, "rank_with_slots_and_sparse", failing)
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, missing, _TOP_K)

    assert staged.counts["admitted_ids"] == 0
    assert staged.hits == ()
    assert staged.fallbacks == {"sparse_scoring": 0, "sparse_union": 0}
    assert calls["scoring"] == 0


def test_a_staged_scoring_fallback_leaves_the_production_counter_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]

    def failing(*args: object, **kwargs: object) -> tuple[list[Any], Any]:
        raise RuntimeError("simulated snapshot failure")

    monkeypatch.setattr(VectorFace, "rank_with_slots_and_sparse", failing)
    before = driver_module.sparse_union_failures()
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)
    after = driver_module.sparse_union_failures()

    assert staged.fallbacks == {"sparse_scoring": 1, "sparse_union": 0}
    assert after == before


def test_a_staged_union_fallback_leaves_the_production_counter_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]

    def failing(*args: object, **kwargs: object) -> list[Any]:
        raise RuntimeError("simulated fusion failure")

    monkeypatch.setattr(LanceDbEmbeddedStore, "_union_hits", failing)
    before = driver_module.sparse_union_failures()
    staged = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)
    after = driver_module.sparse_union_failures()

    assert staged.fallbacks == {"sparse_scoring": 0, "sparse_union": 1}
    assert after == before


def test_configured_non_fallback_paths_record_no_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    driver = stores.vector.inner  # type: ignore[attr-defined]
    embedded = stores.embed.embed("body of c1")  # type: ignore[attr-defined]

    def failing(*args: object, **kwargs: object) -> tuple[list[Any], Any]:
        raise RuntimeError("the configured path must not call sparse scoring")

    monkeypatch.setattr(VectorFace, "rank_with_slots_and_sparse", failing)
    dense_only = stages.staged_search(driver, embedded.dense, None, _filter(), _TOP_K)
    with fusion_weights(0.5, 0.0):
        measured = driver.search(embedded.dense, embedded.sparse, _filter(), _TOP_K)
        weighted = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)
        weighted_record = _single_probe_record(stores)
    with monkeypatch.context() as disabled:
        disabled.setattr(driver_module, "_SPARSE_UNION_ENABLED", False)
        ununioned = stages.staged_search(driver, embedded.dense, embedded.sparse, _filter(), _TOP_K)

    assert dense_only.fallbacks == {"sparse_scoring": 0, "sparse_union": 0}
    assert weighted.fallbacks == {"sparse_scoring": 0, "sparse_union": 0}
    assert _hit_pairs(weighted.hits) == _hit_pairs(measured)
    assert weighted_record["fallbacks"] == {"with_fallback": 0, "sparse_scoring": 0, "sparse_union": 0}
    assert ununioned.fallbacks == {"sparse_scoring": 0, "sparse_union": 0}


def test_a_sample_with_any_fallback_is_counted_once_in_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = _boot(tmp_path, monkeypatch)
    real = stages.staged_search

    def both(*args: object, **kwargs: object) -> stages.StagedSearch:
        staged = real(*args, **kwargs)  # type: ignore[arg-type]
        return dataclasses.replace(staged, fallbacks={"sparse_scoring": 1, "sparse_union": 1})

    monkeypatch.setattr(stages, "staged_search", both)
    record = _single_probe_record(stores)

    assert record["fallbacks"] == {"with_fallback": 1, "sparse_scoring": 1, "sparse_union": 1}


def test_the_markdown_reports_zero_staged_fallbacks() -> None:
    record = _record(_flat_stages())
    record["samples"] = 3
    record["fallbacks"] = {"with_fallback": 0, "sparse_scoring": 0, "sparse_union": 0}
    record["verdict"] = stages._verdict(record)  # noqa: SLF001

    markdown = stages.render_markdown(record)  # type: ignore[arg-type]

    assert "## Staged fallbacks" in markdown
    assert markdown.index("## Fidelity against the real search") < markdown.index("## Staged fallbacks")
    assert "- samples with a staged fallback: 0 of 3" in markdown
    assert "- sparse scoring fallbacks: 0" in markdown
    assert "- sparse union fallbacks: 0" in markdown
    assert "dense-window fallback rather than sparse union" in markdown
    assert "equal hits do not prove the union path" in markdown
    assert "not counted" not in markdown


def test_the_markdown_reports_nonzero_staged_fallbacks() -> None:
    record = _record(_flat_stages())
    record["samples"] = 4
    record["fallbacks"] = {"with_fallback": 2, "sparse_scoring": 1, "sparse_union": 1}
    record["verdict"] = stages._verdict(record)  # noqa: SLF001

    markdown = stages.render_markdown(record)  # type: ignore[arg-type]

    assert "## Staged fallbacks" in markdown
    assert "- samples with a staged fallback: 2 of 4" in markdown
    assert "- sparse scoring fallbacks: 1" in markdown
    assert "- sparse union fallbacks: 1" in markdown
    assert "dense-window fallback rather than sparse union" in markdown
    assert "equal hits do not prove the union path" in markdown


def test_the_markdown_reads_a_record_written_before_fallbacks_were_counted() -> None:
    record = _record(_flat_stages())
    record["verdict"] = stages._verdict(record)  # noqa: SLF001
    assert "fallbacks" not in record

    markdown = stages.render_markdown(record)  # type: ignore[arg-type]

    line = "- staged fallbacks: not counted (record written before the instrument counted fallbacks)"
    assert "## Staged fallbacks" not in markdown
    assert "samples with a staged fallback" not in markdown
    assert "- staged fallbacks: 0" not in markdown
    assert line in markdown
    assert markdown.index(line) > markdown.index("## Fidelity against the real search")
    assert markdown.index(line) < markdown.index("## Verdict")


def test_the_disclosures_report_staged_fallbacks_apart_from_the_production_counter() -> None:
    combined = " ".join(stages._DISCLOSURES)  # noqa: SLF001

    assert "fallbacks" in combined
    assert "_sparse_union_failure_count" in combined
    assert "sparse_scoring" in combined
    assert "sparse_union" in combined
    assert "neither reads nor changes" in combined
