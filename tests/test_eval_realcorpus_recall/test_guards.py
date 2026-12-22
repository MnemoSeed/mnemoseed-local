"""Guard checks for probe-set disjointness, custody and mechanical presence."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from mnemoseed_local.eval.realcorpus_recall import guards, normalize, probes
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.probes import (
    FamilyMember,
    Presence,
    Probe,
    ProbeSet,
    load_probe_set,
    validate_buckets,
)
from mnemoseed_local.storage.ports import DriverInfo, EmbeddingResult

_RULE = {
    "normalization": "mnemoseed-normalize/1",
    "ngram_n": 5,
    "unspaced": True,
    "neardup_jaccard": 0.85,
    "neardup_cosine": 0.9,
    "neardup_margin": 0.01,
    "absence_nn_threshold": 0.55,
    "absence_calibration_digest": "7" * 64,
    "stop_entities": "8" * 64,
    "stop_df_min": 20,
}

_SNAPSHOT_BLOCK = {
    "corpus_manifest_sha256": "1" * 64,
    "config_sha256": "2" * 64,
    "embedder_model_version": "stub@0000000000000000",
    "row_count": 52,
    "vector_sha256": "3" * 64,
    "score_sha256": "4" * 64,
    "model_sha256": "5" * 64,
    "semantic_root_sha256": "6" * 64,
}

_SIGNATURE = {
    "kind": "owner_chat_authorization",
    "verbatim": "synthetic fixture approval",
    "date": "2026-12-19",
    "provenance": "synthetic test fixture",
}

_TUNE_JSON = (
    '{"schema":"mnemoseed.probe-set/1","status":"FROZEN - synthetic fixture (test onl'
    'y)","signed":true,"owner_signature":{"kind":"owner_chat_authorization","verbatim'
    '":"synthetic fixture approval","date":"2026-12-19","provenance":"synthetic test '
    'fixture"},"frozen_at":"2026-12-19","frozen_sha256_algorithm":"sha256 of UTF-8 JS'
    "ON with frozen_sha256 removed (top and per-entry), sort_keys=True, ensure_ascii="
    'False, separators=(\',\', \':\')","phase":"tune","snapshot":{"corpus_manifest_sha256'
    '":"1111111111111111111111111111111111111111111111111111111111111111","config_sha'
    '256":"2222222222222222222222222222222222222222222222222222222222222222","embedde'
    'r_model_version":"stub@0000000000000000","row_count":52,"vector_sha256":"3333333'
    '333333333333333333333333333333333333333333333333333333333","score_sha256":"44444'
    '44444444444444444444444444444444444444444444444444444444444","model_sha256":"555'
    '5555555555555555555555555555555555555555555555555555555555555","semantic_root_sh'
    'a256":"6666666666666666666666666666666666666666666666666666666666666666"},"rule_'
    'digest":{"normalization":"mnemoseed-normalize/1","ngram_n":5,"unspaced":true,"ne'
    'ardup_jaccard":0.85,"neardup_cosine":0.9,"neardup_margin":0.01,"absence_nn_thres'
    'hold":0.55,"absence_calibration_digest":"777777777777777777777777777777777777777'
    '7777777777777777777777777","stop_entities":"888888888888888888888888888888888888'
    '8888888888888888888888888888","stop_df_min":20},"entries":[{"qid":"T-1","cue":"h'
    'ow should routing handle retries","lang":"en","kind":"positive","stratum":"cross'
    '_turn","source":{"origin":"synthetic","session_id":"s-1","turn_start":2,"turn_en'
    'd":2,"document_id":"doc-1"},"family":[{"chunk_id":"t1a","normalized_text_sha256"'
    ':"49bc22f3bd6faf617490709ac2489dc5e1743769944c6390c4e88380534400d1"}],"overlap":'
    '{"cue_in_target":false,"char5_jaccard":0.047619,"entity_overlap":0.0},"presence"'
    ':{"verified":true,"checked_at":"2026-12-19"},"absence":null,"author":"owner","da'
    'te":"2026-12-19","frozen_sha256":"ecec28a0abf0994bc254a48000dabda13f86b0641b8f1c'
    '22fa6339f7ea025727"},{"qid":"T-2","cue":"tune gamma prompt","lang":"en","kind":"'
    'positive","stratum":"self_cue","source":{"origin":"synthetic","session_id":"s-1"'
    ',"turn_start":6,"turn_end":6,"document_id":"doc-1"},"family":[{"chunk_id":"t2a",'
    '"normalized_text_sha256":"c1bd2335871ab6651ac27bd10546691a91408e2fe7a5b5456671e6'
    '606dbfbc0c"}],"overlap":{"cue_in_target":true,"char5_jaccard":0.407407,"entity_o'
    'verlap":0.0},"presence":{"verified":true,"checked_at":"2026-12-19"},"absence":nu'
    'll,"author":"owner","date":"2026-12-19","frozen_sha256":"0d5d715df9600d1afca7830'
    '565ee0d9110d445dde5f5374f13e1a97b253689ae"},{"qid":"T-3","cue":"absent niobium s'
    'pecimen","lang":"en","kind":"honest_empty","stratum":"owner_authored","source":{'
    '"origin":"synthetic","session_id":null,"turn_start":null,"turn_end":null,"docume'
    'nt_id":null},"family":[],"overlap":null,"presence":{"verified":false,"checked_at'
    '":"2026-12-19"},"absence":{"lexical_hits":0,"entity_hits":0,"nn_max_cosine":0.11'
    ',"nn_chunk_id":"t1a","attested_by":"owner","attested_at":"2026-12-19"},"author":'
    '"owner","date":"2026-12-19","frozen_sha256":"3b73b805835df642fbaef9f03cc2e3b6765'
    '9f8d0f7b74f7b79b3e87a3102c187"},{"qid":"T-4","cue":"what did we say about delta"'
    ',"lang":"en","kind":"miss_seed","stratum":"cross_turn","source":{"origin":"synth'
    'etic","session_id":"s-1","turn_start":9,"turn_end":9,"document_id":"doc-1"},"fam'
    'ily":[{"chunk_id":"t4a","normalized_text_sha256":"b64f1df742b161af8bf107dbaccb3a'
    '55822ee7b3a66972db64f2771d12785479"}],"overlap":{"cue_in_target":false,"char5_ja'
    'ccard":0.023256,"entity_overlap":0.0},"presence":{"verified":false,"checked_at":'
    '"2026-12-19"},"absence":null,"author":"owner","date":"2026-12-19","frozen_sha256'
    '":"019824a3daeebfb38f30d54fd5168f84a88ab3bf7663e079b0ab16560555e9d3"}],"frozen_s'
    'ha256":"2f1e1e8909d9d5ef5f152d3426823904a12c6e0f7eec0615113d4a403a48962b"}'
)

_JUDGE_JSON = (
    '{"schema":"mnemoseed.probe-set/1","status":"FROZEN - synthetic fixture (test onl'
    'y)","signed":true,"owner_signature":{"kind":"owner_chat_authorization","verbatim'
    '":"synthetic fixture approval","date":"2026-12-19","provenance":"synthetic test '
    'fixture"},"frozen_at":"2026-12-19","frozen_sha256_algorithm":"sha256 of UTF-8 JS'
    "ON with frozen_sha256 removed (top and per-entry), sort_keys=True, ensure_ascii="
    'False, separators=(\',\', \':\')","phase":"judge","snapshot":{"corpus_manifest_sha25'
    '6":"1111111111111111111111111111111111111111111111111111111111111111","config_sh'
    'a256":"2222222222222222222222222222222222222222222222222222222222222222","embedd'
    'er_model_version":"stub@0000000000000000","row_count":52,"vector_sha256":"333333'
    '3333333333333333333333333333333333333333333333333333333333","score_sha256":"4444'
    '444444444444444444444444444444444444444444444444444444444444","model_sha256":"55'
    '55555555555555555555555555555555555555555555555555555555555555","semantic_root_s'
    'ha256":"6666666666666666666666666666666666666666666666666666666666666666"},"rule'
    '_digest":{"normalization":"mnemoseed-normalize/1","ngram_n":5,"unspaced":true,"n'
    'eardup_jaccard":0.85,"neardup_cosine":0.9,"neardup_margin":0.01,"absence_nn_thre'
    'shold":0.55,"absence_calibration_digest":"77777777777777777777777777777777777777'
    '77777777777777777777777777","stop_entities":"88888888888888888888888888888888888'
    '88888888888888888888888888888","stop_df_min":20},"entries":[{"qid":"J-1","cue":"'
    'which pipeline records the recall result","lang":"en","kind":"miss_seed","stratu'
    'm":"cross_turn","source":{"origin":"synthetic","session_id":"s-2","turn_start":3'
    ',"turn_end":3,"document_id":"doc-2"},"family":[{"chunk_id":"j1a","normalized_tex'
    't_sha256":"7b2882ea7d40fe6ee5a933588b331603378ba45cf5bc6ac7f6d273d726e07dcb"}],"'
    'overlap":{"cue_in_target":false,"char5_jaccard":0.030303,"entity_overlap":0.0},"'
    'presence":{"verified":true,"checked_at":"2026-12-19"},"absence":null,"author":"o'
    'wner","date":"2026-12-19","frozen_sha256":"76845399bfd2476f8e5f389b9dc030ab235be'
    '1fda1c2337974e244128d1d5f7d"},{"qid":"J-2","cue":"judge two prompt","lang":"en",'
    '"kind":"positive","stratum":"self_cue","source":{"origin":"synthetic","session_i'
    'd":"s-2","turn_start":7,"turn_end":7,"document_id":"doc-2"},"family":[{"chunk_id'
    '":"j2a","normalized_text_sha256":"6ba20939ee10c3707507f5369fde9f18bd6d715b6b7a78'
    'ff7c3d196d830ff84a"}],"overlap":{"cue_in_target":true,"char5_jaccard":0.322581,"'
    'entity_overlap":0.0},"presence":{"verified":false,"checked_at":"2026-12-19"},"ab'
    'sence":null,"author":"owner","date":"2026-12-19","frozen_sha256":"d4d7fa0f8aa64c'
    '0a6abe7b349bc87a75f265cb68e23a1c8579eeb126c87639a2"},{"qid":"J-3","cue":"unknown'
    ' osmium inventory","lang":"en","kind":"honest_empty","stratum":"self_cue","sourc'
    'e":{"origin":"synthetic","session_id":null,"turn_start":null,"turn_end":null,"do'
    'cument_id":null},"family":[],"overlap":null,"presence":{"verified":false,"checke'
    'd_at":"2026-12-19"},"absence":{"lexical_hits":0,"entity_hits":0,"nn_max_cosine":'
    '0.13,"nn_chunk_id":"j1a","attested_by":"owner","attested_at":"2026-12-19"},"auth'
    'or":"owner","date":"2026-12-19","frozen_sha256":"5972e7356062a828912679b881e3261'
    '08c9ac52d5db1034b80d7e924d733eacf"},{"qid":"J-4","cue":"remind me about judge fo'
    'ur","lang":"en","kind":"miss_seed","stratum":"cross_turn","source":{"origin":"sy'
    'nthetic","session_id":"s-2","turn_start":11,"turn_end":11,"document_id":"doc-2"}'
    ',"family":[{"chunk_id":"j4a","normalized_text_sha256":"b34d9d9b6331297b775186e80'
    '42397b90f87c7ed5e81fd8914548bb3c342eb7a"}],"overlap":{"cue_in_target":false,"cha'
    'r5_jaccard":0.111111,"entity_overlap":0.0},"presence":{"verified":false,"checked'
    '_at":"2026-12-19"},"absence":null,"author":"owner","date":"2026-12-19","frozen_s'
    'ha256":"52312b9f5bf7202c0bb9b14a150fc7dc12b7a60c61161438971817930a59303f"}],"fro'
    'zen_sha256":"9cb29bd99ce4f8c3bfb742e49fec7b7c7631d38f2c15272d0088a8f5b11a71dc"}'
)

_ANCHOR_JSON = (
    '{"schema":"mnemoseed.probe-set-anchor/1","sets":[{"phase":"tune","digest":"2f1e1'
    'e8909d9d5ef5f152d3426823904a12c6e0f7eec0615113d4a403a48962b","entry_count":4,"qi'
    'ds":["T-1","T-2","T-3","T-4"],"signed":true,"owner_signature":{"kind":"owner_cha'
    't_authorization","verbatim":"synthetic fixture approval","date":"2026-12-19","pr'
    'ovenance":"synthetic test fixture"},"date":"2026-12-19"},{"phase":"judge","diges'
    't":"9cb29bd99ce4f8c3bfb742e49fec7b7c7631d38f2c15272d0088a8f5b11a71dc","entry_cou'
    'nt":4,"qids":["J-1","J-2","J-3","J-4"],"signed":true,"owner_signature":{"kind":"'
    'owner_chat_authorization","verbatim":"synthetic fixture approval","date":"2026-1'
    '2-19","provenance":"synthetic test fixture"},"date":"2026-12-19"}]}'
)

_T1A = "user: Tune alpha prompt about routing\nassistant: noted"
_T2A = "user: Tune gamma prompt\nassistant: yes"
_J1A = "user: Judge one target prompt\nassistant: recorded"


class StubEmbedder:
    info = DriverInfo(name="stub", capabilities=frozenset(), description="stub")
    dimension = 64

    def __init__(self, vectors: dict[str, list[float]] | None = None) -> None:
        self._provided = {
            normalize.normalize_text(key): list(values) for key, values in (vectors or {}).items()
        }
        self._dim = max([64, *(len(v) for v in self._provided.values())])
        self._assigned: dict[str, int] = {}
        self.calls: list[str] = []

    def capabilities(self) -> frozenset[object]:
        return frozenset()

    def _vector(self, text: str) -> list[float]:
        key = normalize.normalize_text(text)
        if key in self._provided:
            values = self._provided[key]
            return values + [0.0] * (self._dim - len(values))
        if key not in self._assigned:
            self._assigned[key] = 8 + len(self._assigned)
        vector = [0.0] * self._dim
        vector[self._assigned[key] % self._dim] = 1.0
        return vector

    def embed(self, text: str) -> EmbeddingResult:
        self.calls.append(normalize.normalize_text(text))
        return EmbeddingResult(dense=self._vector(text))

    def embed_batch(self, texts: list[str]) -> list[EmbeddingResult]:
        return [self.embed(text) for text in texts]


def _chunk(chunk_id: str, text: str, *, session_id: str = "s-1", turn: int = 1) -> guards.SnapshotChunk:
    return guards.SnapshotChunk(
        chunk_id=chunk_id,
        session_id=session_id,
        turn_start=turn,
        turn_end=turn,
        document_id="doc-1",
        text=text,
    )


def _snapshot(chunks: dict[str, str], **overrides: Any) -> guards.SnapshotFacts:
    values: dict[str, Any] = {
        "chunks": {key: _chunk(key, text) for key, text in chunks.items()},
        "row_count": _SNAPSHOT_BLOCK["row_count"],
        "vector_sha256": _SNAPSHOT_BLOCK["vector_sha256"],
        "score_sha256": _SNAPSHOT_BLOCK["score_sha256"],
        "corpus_manifest_sha256": _SNAPSHOT_BLOCK["corpus_manifest_sha256"],
        "config_sha256": _SNAPSHOT_BLOCK["config_sha256"],
        "model_sha256": _SNAPSHOT_BLOCK["model_sha256"],
        "semantic_root_sha256": _SNAPSHOT_BLOCK["semantic_root_sha256"],
        "embedder_model_version": _SNAPSHOT_BLOCK["embedder_model_version"],
    }
    values.update(overrides)
    return guards.SnapshotFacts(**values)


def _probe(
    qid: str,
    cue: str,
    *,
    kind: str = "positive",
    stratum: str = "cross_turn",
    session_id: str | None = "s-1",
    turn_start: int | None = 1,
    document_id: str | None = "doc-1",
    family: tuple[tuple[str, str], ...] = (),
    presence: bool = True,
    absence: dict[str, object] | None = None,
) -> Probe:
    honest = kind == "honest_empty"
    source = {
        "origin": "synthetic",
        "session_id": None if honest else session_id,
        "turn_start": None if honest else turn_start,
        "turn_end": None if honest else turn_start,
        "document_id": None if honest else document_id,
    }
    resolved_absence = absence
    if honest and resolved_absence is None:
        resolved_absence = {
            "lexical_hits": 0,
            "entity_hits": 0,
            "nn_max_cosine": 0.0,
            "nn_chunk_id": "",
            "attested_by": "owner",
            "attested_at": "2026-12-19",
        }
    return Probe(
        qid=qid,
        cue=cue,
        lang="en",
        kind=kind,
        stratum=stratum,
        source=source,
        family=tuple(FamilyMember(chunk_id=cid, normalized_text_sha256=sha) for cid, sha in family),
        overlap=None if honest else {"cue_in_target": False, "char5_jaccard": 0.0, "entity_overlap": 0.0},
        presence=Presence(verified=presence, checked_at="2026-12-19"),
        absence=resolved_absence if honest else None,
        competitor=None,
        author="owner",
        date="2026-12-19",
        frozen_sha256=hashlib.sha256(f"{qid}:{cue}".encode()).hexdigest(),
    )


def _probe_set(
    phase: str,
    entries: list[Probe],
    *,
    rule_digest: dict[str, object] | None = None,
    snapshot_block: dict[str, object] | None = None,
    frozen_sha256: str | None = None,
) -> ProbeSet:
    digest = (
        frozen_sha256
        or hashlib.sha256(
            f"{phase}:{','.join(entry.qid for entry in entries)}:{len(entries)}".encode()
        ).hexdigest()
    )
    return ProbeSet(
        schema=probes.PROBE_SET_SCHEMA,
        phase=phase,
        entries=tuple(entries),
        rule_digest=dict(rule_digest or _RULE),
        snapshot=dict(snapshot_block or _SNAPSHOT_BLOCK),
        status="FROZEN - synthetic fixture (test only)",
        signed=True,
        owner_signature=dict(_SIGNATURE),
        frozen_at="2026-12-19",
        frozen_sha256_algorithm=probes.FROZEN_SHA256_ALGORITHM,
        frozen_sha256=digest,
    )


def _manifest_doc(entries: list[dict[str, object]]) -> dict[str, object]:
    return {
        "schema": "mnemoseed.frozen-targets/1",
        "signed": True,
        "owner_signature": dict(_SIGNATURE),
        "date": "2026-12-19",
        "entries": entries,
    }


def _manifest_entry(qid: str, chunk_id: str, text: str) -> dict[str, object]:
    return {
        "qid": qid,
        "target_chunk_id": chunk_id,
        "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "source": "restore-01",
        "signed_by": "owner",
        "date": "2026-12-19",
    }


def _clean_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    product = root / "src" / "mnemoseed_local" / "product" / "mod.py"
    product.parent.mkdir(parents=True, exist_ok=True)
    product.write_text("def clean():\n    return 1\n", encoding="utf-8")
    (root / "docs").mkdir(parents=True, exist_ok=True)
    return root


def _write_manifest(root: Path, entries: list[dict[str, object]]) -> Path:
    path = root / "docs" / "zh" / "eval" / "realcorpus-recall" / "frozen-targets-manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_manifest_doc(entries)), encoding="utf-8")
    return path


def _repo_with_snapshot(tmp_path: Path, snapshot: guards.SnapshotFacts) -> Path:
    root = _clean_repo(tmp_path)
    entries = [
        _manifest_entry(f"Q-{chunk_id}", chunk_id, chunk.text)
        for chunk_id, chunk in sorted(snapshot.chunks.items())
    ]
    _write_manifest(root, entries)
    return root


def _params(root: Path, **overrides: Any) -> guards.GuardParams:
    values: dict[str, Any] = {
        "neardup_jaccard": 0.85,
        "neardup_cosine": 0.9,
        "absence_nn_threshold": 0.55,
        "custody_repo_root": root,
        "neardup_margin": 0.01,
        "stop_df_min": 20,
        "max_probe_df": 2,
        "max_corpus_df": 3,
    }
    values.update(overrides)
    return guards.GuardParams(**values)


def _result(report: guards.GuardReport, guard: str) -> guards.GuardResult:
    return next(item for item in report.results if item.guard == guard)


def _write_stop(
    path: Path,
    entries: list[dict[str, object]],
    *,
    schema: str = "mnemoseed.stop-entities/1",
) -> str:
    document: dict[str, object] = {
        "schema": schema,
        "signed": True,
        "owner_signature": dict(_SIGNATURE),
        "date": "2026-12-19",
        "entries": entries,
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    canonical = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _stop_entry(entity: str) -> dict[str, object]:
    return {
        "entity": entity,
        "rationale": "synthetic fixture stop entity",
        "added_by": "owner",
        "date": "2026-12-19",
    }


def _loaded_sets(tmp_path: Path) -> tuple[ProbeSet, ProbeSet, Path]:
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    tune_path = fixtures / "tune.json"
    judge_path = fixtures / "judge.json"
    anchor_path = fixtures / "anchor.json"
    tune_path.write_text(_TUNE_JSON, encoding="utf-8")
    judge_path.write_text(_JUDGE_JSON, encoding="utf-8")
    anchor_path.write_text(_ANCHOR_JSON, encoding="utf-8")
    tune = load_probe_set(tune_path, expected_phase="tune", anchor=anchor_path)
    judge = load_probe_set(judge_path, expected_phase="judge", anchor=anchor_path)
    return tune, judge, anchor_path


def _section_52_snapshot() -> guards.SnapshotFacts:
    return _snapshot({"t1a": _T1A, "t2a": _T2A, "j1a": _J1A})


def _section_52_repo(tmp_path: Path) -> Path:
    root = _clean_repo(tmp_path)
    _write_manifest(
        root,
        [
            _manifest_entry("T-1", "t1a", _T1A),
            _manifest_entry("T-2", "t2a", _T2A),
            _manifest_entry("J-1", "j1a", _J1A),
        ],
    )
    return root


def _section_52_report(tmp_path: Path) -> tuple[guards.GuardReport, ProbeSet, ProbeSet]:
    tune, judge, _ = _loaded_sets(tmp_path)
    root = _section_52_repo(tmp_path)
    params = guards.GuardParams.from_probe_sets([tune, judge], custody_repo_root=root)
    report = guards.run_guards(
        [tune, judge],
        snapshot=_section_52_snapshot(),
        params=params,
        embedder=StubEmbedder(),
    )
    return report, tune, judge


def _two_set_report(
    tmp_path: Path,
    tune_entries: list[Probe],
    judge_entries: list[Probe],
    snapshot: guards.SnapshotFacts,
    embedder: StubEmbedder | None = None,
    *,
    rule_digest: dict[str, object] | None = None,
    params: guards.GuardParams | None = None,
    snapshot_block: dict[str, object] | None = None,
    manifest_entries: list[dict[str, object]] | None = None,
    stop_entities_path: Path | None = None,
) -> guards.GuardReport:
    root = _clean_repo(tmp_path)
    if manifest_entries is None:
        manifest_entries = [
            _manifest_entry(f"Q-{chunk_id}", chunk_id, chunk.text)
            for chunk_id, chunk in sorted(snapshot.chunks.items())
        ]
    _write_manifest(root, manifest_entries)
    tune = _probe_set("tune", tune_entries, rule_digest=rule_digest, snapshot_block=snapshot_block)
    judge = _probe_set("judge", judge_entries, rule_digest=rule_digest, snapshot_block=snapshot_block)
    resolved_params = params or _params(root, stop_entities_path=stop_entities_path)
    return guards.run_guards(
        [tune, judge],
        snapshot=snapshot,
        params=resolved_params,
        embedder=embedder if embedder is not None else StubEmbedder(),
    )


def test_g1_fullwidth_cue_variant_rejected(tmp_path: Path) -> None:
    snapshot = _snapshot({"t1a": "user: tune only\nassistant: ok", "j1a": "user: judge only\nassistant: ok"})
    tune = [
        _probe("T-1", "ＡＢＣ", family=(("t1a", normalize.text_sha256("user: tune only\nassistant: ok")),))
    ]
    judge = [
        _probe(
            "J-1",
            "abc",
            family=(("j1a", normalize.text_sha256("user: judge only\nassistant: ok")),),
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot)
    assert _result(report, "G1").passed is False
    assert _result(report, "G1").violations


def test_g2_same_text_new_id_rejected(tmp_path: Path) -> None:
    text_hash = normalize.text_sha256("user: shared text\nassistant: ok")
    snapshot = _snapshot(
        {"t1a": "user: shared text\nassistant: ok", "j1a": "user: shared text\nassistant: ok"}
    )
    tune = [_probe("T-1", "tune cue", family=(("t1a", text_hash),))]
    judge = [
        _probe(
            "J-1",
            "judge cue",
            family=(("j1a", text_hash),),
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot)
    assert _result(report, "G2").passed is False


def test_g3_synonym_paraphrase_clustered(tmp_path: Path) -> None:
    tune_cue = "abcdefghij"
    judge_cue = "klmnopqrst"
    snapshot = _snapshot(
        {"t1a": "user: tune target zebra\nassistant: ok", "j1a": "user: judge target quartz\nassistant: ok"}
    )
    embedder = StubEmbedder({tune_cue: [1.0, 0.0], judge_cue: [1.0, 0.1]})
    tune = [
        _probe(
            "T-1",
            tune_cue,
            family=(("t1a", normalize.text_sha256("user: tune target zebra\nassistant: ok")),),
        )
    ]
    judge = [
        _probe(
            "J-1",
            judge_cue,
            family=(("j1a", normalize.text_sha256("user: judge target quartz\nassistant: ok")),),
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot, embedder)
    assert _result(report, "G3").passed is False
    assert "cue_cue" in _result(report, "G3").numbers["populations"]


def test_g3_cross_language_clustered(tmp_path: Path) -> None:
    tune_cue = "如何设置路由"
    judge_cue = "separate question here"
    tune_target = "user: unrelated target text\nassistant: ok"
    judge_target = "user: configure routing retry policy\nassistant: ok"
    snapshot = _snapshot({"t1a": tune_target, "j1a": judge_target})
    embedder = StubEmbedder({tune_cue: [1.0, 0.0], judge_target: [1.0, 0.05]})
    tune = [_probe("T-1", tune_cue, family=(("t1a", normalize.text_sha256(tune_target)),))]
    judge = [
        _probe(
            "J-1",
            judge_cue,
            family=(("j1a", normalize.text_sha256(judge_target)),),
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot, embedder)
    g3 = _result(report, "G3")
    assert g3.passed is False
    assert "cue_target" in g3.numbers["populations"]


def _population_report(tmp_path: Path, *, label: str) -> guards.GuardResult:
    tune_entry: Probe
    judge_entry: Probe
    embedder = StubEmbedder()
    if label == "cue_cue":
        tune_text = "shared alpha"
        judge_text = "shared alpha"
        tune_entry = _probe(
            "T-1", tune_text, family=(("t1a", normalize.text_sha256("user: target one\nassistant: ok")),)
        )
        judge_entry = _probe(
            "J-1",
            judge_text,
            family=(("j1a", normalize.text_sha256("user: target two\nassistant: ok")),),
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
        )
        snapshot = _snapshot(
            {"t1a": "user: target one\nassistant: ok", "j1a": "user: target two\nassistant: ok"}
        )
    elif label == "target_target":
        tune_text = "user: shared target text alpha\nassistant: ok"
        judge_text = "user: shared target text alpha\nassistant: ok"
        tune_entry = _probe("T-1", "tune cue alpha", family=(("t1a", normalize.text_sha256(tune_text)),))
        judge_entry = _probe(
            "J-1",
            "judge cue beta",
            family=(("j1a", normalize.text_sha256(judge_text)),),
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
        )
        snapshot = _snapshot({"t1a": tune_text, "j1a": judge_text})
    else:
        tune_text = "shared cue alpha"
        judge_text = "user: separate judge target\nassistant: ok"
        tune_entry = _probe("T-1", "tune unrelated cue", family=(("t1a", normalize.text_sha256(tune_text)),))
        judge_entry = _probe(
            "J-1",
            "shared cue alpha",
            family=(("j1a", normalize.text_sha256(judge_text)),),
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
        )
        snapshot = _snapshot({"t1a": tune_text, "j1a": judge_text})
    report = _two_set_report(tmp_path, [tune_entry], [judge_entry], snapshot, embedder)
    return _result(report, "G3")


def test_g3_three_populations_checked(tmp_path: Path) -> None:
    snapshot = _snapshot({"t1a": "shared cue alpha", "j1a": "shared cue alpha"})
    tune = [_probe("T-1", "shared cue alpha", family=(("t1a", normalize.text_sha256("shared cue alpha")),))]
    judge = [
        _probe(
            "J-1",
            "shared cue alpha",
            family=(("j1a", normalize.text_sha256("shared cue alpha")),),
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
        )
    ]
    combined = _result(_two_set_report(tmp_path / "combined", tune, judge, snapshot), "G3")
    assert combined.numbers["populations"] == ["cue_cue", "target_target", "cue_target"]

    for label in ("cue_cue", "target_target", "cue_target"):
        result = _population_report(tmp_path / label, label=label)
        assert result.passed is False
        assert result.numbers["populations"] == [label]


def test_g3_margin_boundary_not_clustered(tmp_path: Path) -> None:
    tune_cue = "abcdefghij"
    judge_cue = "klmnopqrst"
    snapshot = _snapshot(
        {"t1a": "user: tune target zebra\nassistant: ok", "j1a": "user: judge target quartz\nassistant: ok"}
    )
    tune = [
        _probe(
            "T-1",
            tune_cue,
            family=(("t1a", normalize.text_sha256("user: tune target zebra\nassistant: ok")),),
        )
    ]
    judge = [
        _probe(
            "J-1",
            judge_cue,
            family=(("j1a", normalize.text_sha256("user: judge target quartz\nassistant: ok")),),
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
        )
    ]
    at_base = StubEmbedder({tune_cue: [1.0, 0.0], judge_cue: [0.9, 0.4358898943540673]})
    report = _two_set_report(tmp_path / "base", tune, judge, snapshot, at_base)
    g3 = _result(report, "G3")
    assert g3.passed is True
    assert "cue_cue" not in g3.numbers["populations"]

    at_edge = StubEmbedder({tune_cue: [1.0, 0.0], judge_cue: [0.92, 0.39191835884530846]})
    edge_report = _two_set_report(tmp_path / "edge", tune, judge, snapshot, at_edge)
    assert _result(edge_report, "G3").passed is False


def test_g4_split_session_rejected(tmp_path: Path) -> None:
    snapshot = _snapshot(
        {"t1a": "user: tune target\nassistant: ok", "j1a": "user: judge target\nassistant: ok"}
    )
    tune = [
        _probe(
            "T-1",
            "tune cue",
            session_id="shared-session",
            family=(("t1a", normalize.text_sha256("user: tune target\nassistant: ok")),),
        )
    ]
    judge = [
        _probe(
            "J-1",
            "judge cue",
            session_id="shared-session",
            turn_start=20,
            document_id="doc-2",
            family=(("j1a", normalize.text_sha256("user: judge target\nassistant: ok")),),
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot)
    assert _result(report, "G4").passed is False


def test_g4_document_and_turn_neighbour_rejected(tmp_path: Path) -> None:
    snapshot = _snapshot(
        {"t1a": "user: tune target\nassistant: ok", "j1a": "user: judge target\nassistant: ok"}
    )
    tune = [
        _probe(
            "T-1",
            "tune cue",
            session_id="s-1",
            document_id="shared-doc",
            family=(("t1a", normalize.text_sha256("user: tune target\nassistant: ok")),),
        )
    ]
    judge = [
        _probe(
            "J-1",
            "judge cue",
            session_id="s-2",
            document_id="shared-doc",
            turn_start=10,
            family=(("j1a", normalize.text_sha256("user: judge target\nassistant: ok")),),
        )
    ]
    assert _result(_two_set_report(tmp_path / "doc", tune, judge, snapshot), "G4").passed is False

    tune2 = [
        _probe(
            "T-1",
            "tune cue",
            session_id="s-1",
            turn_start=4,
            document_id="doc-1",
            family=(("t1a", normalize.text_sha256("user: tune target\nassistant: ok")),),
        )
    ]
    judge2 = [
        _probe(
            "J-1",
            "judge cue",
            session_id="s-1",
            turn_start=5,
            document_id="doc-2",
            family=(("j1a", normalize.text_sha256("user: judge target\nassistant: ok")),),
        )
    ]
    assert _result(_two_set_report(tmp_path / "turn", tune2, judge2, snapshot), "G4").passed is False


def test_g5_direct_entity_clone_rejected(tmp_path: Path) -> None:
    snapshot = _snapshot(
        {"t1a": "user: tune target\nassistant: ok", "j1a": "user: judge target\nassistant: ok"}
    )
    tune = [
        _probe(
            "T-1",
            "please fix `generate_notes` now",
            family=(("t1a", normalize.text_sha256("user: tune target\nassistant: ok")),),
        )
    ]
    judge = [
        _probe(
            "J-1",
            "we changed `generate_notes` today",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256("user: judge target\nassistant: ok")),),
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot)
    assert _result(report, "G5").passed is False


def test_g5_clean_sets_pass(tmp_path: Path) -> None:
    report, _, _ = _section_52_report(tmp_path)
    assert _result(report, "G5").passed is True
    assert report.verdict == "pass"
    assert [item.guard for item in report.results] == [f"G{index}" for index in range(1, 10)]
    assert all(item.passed is True for item in report.results)


def test_g5_stop_entity_exempts_shared_entity(tmp_path: Path) -> None:
    entity = "generate_notes"
    stop_path = tmp_path / "stop.json"
    stop_digest = _write_stop(stop_path, [_stop_entry(entity)])
    rule = {**_RULE, "stop_entities": stop_digest}
    chunks = {f"c{index}": f"user: mention {entity} item {index}\nassistant: ok" for index in range(20)}
    chunks["t1a"] = "user: tune target\nassistant: ok"
    chunks["j1a"] = "user: judge target\nassistant: ok"
    snapshot = _snapshot(chunks)
    tune = [
        _probe(
            "T-1", "please fix `generate_notes` now", family=(("t1a", normalize.text_sha256(chunks["t1a"])),)
        )
    ]
    judge = [
        _probe(
            "J-1",
            "we changed `generate_notes` today",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(chunks["j1a"])),),
        )
    ]
    report = _two_set_report(
        tmp_path / "stop",
        tune,
        judge,
        snapshot,
        rule_digest=rule,
        stop_entities_path=stop_path,
    )
    assert _result(report, "G5").passed is True


def test_g5_stop_entry_low_df_rejected(tmp_path: Path) -> None:
    entity = "generate_notes"
    stop_path = tmp_path / "stop.json"
    stop_digest = _write_stop(stop_path, [_stop_entry(entity)])
    rule = {**_RULE, "stop_entities": stop_digest}
    chunks = {"t1a": "user: tune target\nassistant: ok", "j1a": "user: judge target\nassistant: ok"}
    snapshot = _snapshot(chunks)
    tune = [
        _probe(
            "T-1", "please fix `generate_notes` now", family=(("t1a", normalize.text_sha256(chunks["t1a"])),)
        )
    ]
    judge = [
        _probe(
            "J-1",
            "we changed `generate_notes` today",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(chunks["j1a"])),),
        )
    ]
    with pytest.raises(InvalidRun):
        _two_set_report(tmp_path, tune, judge, snapshot, rule_digest=rule, stop_entities_path=stop_path)


def test_g5_stop_entry_target_entity_rejected(tmp_path: Path) -> None:
    entity = "generate_notes"
    stop_path = tmp_path / "stop.json"
    stop_digest = _write_stop(stop_path, [_stop_entry(entity)])
    rule = {**_RULE, "stop_entities": stop_digest}
    chunks = {f"c{index}": f"user: mention {entity} item {index}\nassistant: ok" for index in range(20)}
    chunks["t1a"] = f"user: tune target `{entity}`\nassistant: ok"
    chunks["j1a"] = "user: judge target\nassistant: ok"
    snapshot = _snapshot(chunks)
    tune = [
        _probe(
            "T-1", "please fix `generate_notes` now", family=(("t1a", normalize.text_sha256(chunks["t1a"])),)
        )
    ]
    judge = [
        _probe(
            "J-1",
            "we changed `generate_notes` today",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(chunks["j1a"])),),
        )
    ]
    with pytest.raises(InvalidRun):
        _two_set_report(tmp_path, tune, judge, snapshot, rule_digest=rule, stop_entities_path=stop_path)


def test_g5_growth_attempt_rejected(tmp_path: Path) -> None:
    stop_path = tmp_path / "stop.json"
    signed_digest = _write_stop(stop_path, [_stop_entry("generate_notes")])
    _write_stop(stop_path, [_stop_entry("generate_notes"), _stop_entry("other_entity")])
    rule = {**_RULE, "stop_entities": signed_digest}
    snapshot = _snapshot(
        {"t1a": "user: tune target\nassistant: ok", "j1a": "user: judge target\nassistant: ok"}
    )
    tune = [
        _probe(
            "T-1", "tune cue", family=(("t1a", normalize.text_sha256("user: tune target\nassistant: ok")),)
        )
    ]
    judge = [
        _probe(
            "J-1",
            "judge cue",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256("user: judge target\nassistant: ok")),),
        )
    ]
    with pytest.raises(InvalidRun):
        _two_set_report(tmp_path, tune, judge, snapshot, rule_digest=rule, stop_entities_path=stop_path)


def test_g6_cue_inside_tune_target_rejected(tmp_path: Path) -> None:
    cue = "routing retry policy window"
    tune_text = f"user: note about {cue} here\nassistant: ok"
    judge_text = "user: separate judge target\nassistant: ok"
    snapshot = _snapshot({"t1a": tune_text, "j1a": judge_text})
    tune = [_probe("T-1", "tune unrelated cue", family=(("t1a", normalize.text_sha256(tune_text)),))]
    judge = [
        _probe(
            "J-1",
            cue,
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(judge_text)),),
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot)
    assert _result(report, "G6").passed is False


def test_g7_synonym_rewrite_rejected(tmp_path: Path) -> None:
    target = "alpha beta gamma"
    rewrite = "alpha delta gamma"
    snapshot = _snapshot({"t1a": target, "j1a": rewrite})
    embedder = StubEmbedder({target: [1.0, 0.0], rewrite: [1.0, 0.1]})
    entries = [
        _manifest_entry("T-1", "t1a", target),
        _manifest_entry("J-1", "j1a", rewrite),
    ]
    tune = [_probe("T-1", "tune cue", family=(("t1a", normalize.text_sha256(target)),))]
    judge = [
        _probe(
            "J-1",
            "judge cue",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(rewrite)),),
        )
    ]
    root = _clean_repo(tmp_path)
    _write_manifest(root, entries)
    params = _params(root)
    tune_set = _probe_set("tune", tune)
    judge_set = _probe_set("judge", judge)
    report = guards.run_guards([tune_set, judge_set], snapshot=snapshot, params=params, embedder=embedder)
    assert _result(report, "G7").passed is False


def test_g7_manifest_missing_hash_schema_invalid(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    document = _manifest_doc(
        [
            {
                "qid": "T-1",
                "target_chunk_id": "t1a",
                "source": "restore-01",
                "signed_by": "owner",
                "date": "2026-12-19",
            }
        ]
    )
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(InvalidRun):
        guards.load_target_manifest(path)


def test_g7_manifest_wrong_schema_or_hash_invalid(tmp_path: Path) -> None:
    bad_schema = tmp_path / "bad_schema.json"
    document = _manifest_doc([_manifest_entry("T-1", "t1a", "alpha")])
    document["schema"] = "wrong"
    bad_schema.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(InvalidRun):
        guards.load_target_manifest(bad_schema)

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(_manifest_doc([_manifest_entry("T-1", "t1a", "alpha")])), encoding="utf-8"
    )
    manifest = guards.load_target_manifest(manifest_path)
    snapshot = _snapshot({"t1a": "mutated text"})
    with pytest.raises(InvalidRun):
        guards.target_manifest_check(
            manifest, snapshot, embedder=StubEmbedder(), params=_params(_clean_repo(tmp_path))
        )


def test_g8_missing_member_rejected(tmp_path: Path) -> None:
    snapshot = _snapshot({"j1a": "user: judge target\nassistant: ok"})
    tune = [
        _probe(
            "T-1",
            "tune cue",
            presence=True,
            family=(("t1a", normalize.text_sha256("user: tune target\nassistant: ok")),),
        )
    ]
    judge = [
        _probe(
            "J-1",
            "judge cue",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256("user: judge target\nassistant: ok")),),
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot)
    assert _result(report, "G8").passed is False
    assert report.computed_presence["T-1"] is False


def test_g8_authored_verified_disagrees_rejected(tmp_path: Path) -> None:
    tune_text = "user: tune target\nassistant: ok"
    judge_text = "user: judge target\nassistant: ok"
    snapshot = _snapshot({"t1a": tune_text, "j1a": judge_text})
    tune = [_probe("T-1", "tune cue", presence=False, family=(("t1a", normalize.text_sha256(tune_text)),))]
    judge = [
        _probe(
            "J-1",
            "judge cue",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(judge_text)),),
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot)
    assert _result(report, "G8").passed is False
    assert report.computed_presence["T-1"] is True


def test_g8_presence_recomputed_from_snapshot(tmp_path: Path) -> None:
    text = "user: tune target\nassistant: ok"
    other = "user: judge target\nassistant: ok"
    family_hash = normalize.text_sha256(text)
    snapshot_bad = _snapshot({"t1a": "user: different text\nassistant: ok", "j1a": other})
    tune = [_probe("T-1", "tune cue", presence=True, family=(("t1a", family_hash),))]
    judge = [
        _probe(
            "J-1",
            "judge cue",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(other)),),
        )
    ]
    root_bad = _clean_repo(tmp_path / "bad")
    _write_manifest(
        root_bad,
        [_manifest_entry(f"Q-{cid}", cid, chunk.text) for cid, chunk in sorted(snapshot_bad.chunks.items())],
    )
    tune_set = _probe_set("tune", tune)
    judge_set = _probe_set("judge", judge)
    bad_report = guards.run_guards(
        [tune_set, judge_set],
        snapshot=snapshot_bad,
        params=_params(root_bad),
        embedder=StubEmbedder(),
    )
    assert _result(bad_report, "G8").passed is False
    assert bad_report.computed_presence["T-1"] is False
    assert validate_buckets(tune_set, verified=bad_report.computed_presence).buckets["T-1"] == "unavailable"

    snapshot_good = _snapshot({"t1a": text, "j1a": other})
    root_good = _clean_repo(tmp_path / "good")
    _write_manifest(
        root_good,
        [_manifest_entry(f"Q-{cid}", cid, chunk.text) for cid, chunk in sorted(snapshot_good.chunks.items())],
    )
    good_report = guards.run_guards(
        [tune_set, judge_set],
        snapshot=snapshot_good,
        params=_params(root_good),
        embedder=StubEmbedder(),
    )
    assert good_report.computed_presence["T-1"] is True
    assert validate_buckets(tune_set, verified=good_report.computed_presence).buckets["T-1"] == "primary"


def test_g8_absent_requires_attestation(tmp_path: Path) -> None:
    snapshot = _snapshot(
        {"t1a": "user: tune target\nassistant: ok", "j1a": "user: judge target\nassistant: ok"}
    )
    absence = {
        "lexical_hits": 0,
        "entity_hits": 0,
        "nn_max_cosine": 0.0,
        "nn_chunk_id": "",
        "attested_by": "",
        "attested_at": "2026-12-19",
    }
    tune = [
        _probe(
            "T-1", "tune cue", family=(("t1a", normalize.text_sha256("user: tune target\nassistant: ok")),)
        )
    ]
    judge = [
        _probe(
            "J-1", "judge cue", family=(("j1a", normalize.text_sha256("user: judge target\nassistant: ok")),)
        ),
        _probe(
            "J-2", "absent quartz specimen", kind="honest_empty", stratum="owner_authored", absence=absence
        ),
    ]
    root = _clean_repo(tmp_path)
    snapshot_facts = snapshot
    _write_manifest(
        root,
        [
            _manifest_entry(f"Q-{cid}", cid, chunk.text)
            for cid, chunk in sorted(snapshot_facts.chunks.items())
        ],
    )
    with pytest.raises(InvalidRun):
        guards.run_guards(
            [_probe_set("tune", tune), _probe_set("judge", judge)],
            snapshot=snapshot_facts,
            params=_params(root),
            embedder=StubEmbedder(),
        )


def test_g8_absence_hits_and_nearest_neighbour_rejected(tmp_path: Path) -> None:
    chunks = {
        "t1a": "user: tune target contains quartz sample\nassistant: ok",
        "j1a": "user: judge target has `generate_notes`\nassistant: ok",
    }
    snapshot = _snapshot(chunks)
    tune = [_probe("T-1", "tune cue", family=(("t1a", normalize.text_sha256(chunks["t1a"])),))]
    judge = [
        _probe(
            "J-1",
            "judge cue",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(chunks["j1a"])),),
        ),
        _probe("J-2", "quartz sample probe", kind="honest_empty", stratum="owner_authored"),
        _probe("J-3", "please fix `generate_notes`", kind="honest_empty", stratum="owner_authored"),
        _probe("J-4", "unrelated absent topic", kind="honest_empty", stratum="owner_authored"),
    ]
    embedder = StubEmbedder({"unrelated absent topic": [1.0, 0.0], chunks["t1a"]: [1.0, 0.1]})
    report = _two_set_report(tmp_path, tune, judge, snapshot, embedder)
    g8 = _result(report, "G8")
    assert g8.passed is False
    assert any("absence" in item for item in g8.violations)


def test_g8_snapshot_block_mismatch_rejected(tmp_path: Path) -> None:
    chunks = {"t1a": "user: tune target\nassistant: ok", "j1a": "user: judge target\nassistant: ok"}
    snapshot = _snapshot(chunks, row_count=99)
    tune = [_probe("T-1", "tune cue", family=(("t1a", normalize.text_sha256(chunks["t1a"])),))]
    judge = [
        _probe(
            "J-1",
            "judge cue",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(chunks["j1a"])),),
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot)
    assert _result(report, "G8").passed is False


def test_embedder_none_fails_closed(tmp_path: Path) -> None:
    tune, judge, _ = _loaded_sets(tmp_path)
    snapshot = _section_52_snapshot()
    root = _section_52_repo(tmp_path)
    params = guards.GuardParams.from_probe_sets([tune, judge], custody_repo_root=root)
    with pytest.raises(InvalidRun):
        guards.run_guards([tune, judge], snapshot=snapshot, params=params, embedder=None)
    manifest_path = root / "docs" / "zh" / "eval" / "realcorpus-recall" / "frozen-targets-manifest.json"
    manifest = guards.load_target_manifest(manifest_path)
    with pytest.raises(InvalidRun):
        guards.target_manifest_check(manifest, snapshot, embedder=None, params=params)
    with pytest.raises(InvalidRun):
        guards.absence_scan("q", snapshot, None, 0.5)


def test_computed_presence_map_serves_both_partitions(tmp_path: Path) -> None:
    report, tune, judge = _section_52_report(tmp_path)
    assert len(report.computed_presence) == 8
    assert report.computed_presence == {
        "T-1": True,
        "T-2": True,
        "T-3": False,
        "T-4": False,
        "J-1": True,
        "J-2": False,
        "J-3": False,
        "J-4": False,
    }
    rt = validate_buckets(tune, verified=report.computed_presence)
    rj = validate_buckets(judge, verified=report.computed_presence)
    assert (rj.primary, rj.self_cue, rj.honest_empty, rj.unavailable) == (1, 1, 1, 1)
    assert (rt.primary, rt.self_cue, rt.honest_empty, rt.unavailable) == (1, 1, 1, 1)
    assert (rj.buckets["J-1"], rj.buckets["J-2"], rj.buckets["J-3"], rj.buckets["J-4"]) == (
        "primary",
        "self_cue",
        "honest_empty",
        "unavailable",
    )
    flipped = {**report.computed_presence, "J-1": False}
    rf = validate_buckets(judge, verified=flipped)
    assert rf.buckets["J-1"] == "unavailable"
    assert (rf.primary, rf.unavailable) == (0, 2)
    missing = {key: value for key, value in report.computed_presence.items() if key != "J-1"}
    with pytest.raises(InvalidRun):
        validate_buckets(judge, verified=missing)


def test_report_to_dict_is_json_serializable(tmp_path: Path) -> None:
    report, _, _ = _section_52_report(tmp_path)
    payload = report.to_dict()
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["schema"] == "mnemoseed.guard-report/1"
    assert decoded["verdict"] == "pass"
    assert decoded["rules_sha256"] == "fdba7d165889b75d73cf23241d2959b1c1286ba5852685f28384c9488a475815"
    assert [item["guard"] for item in decoded["results"]] == [f"G{index}" for index in range(1, 10)]
    assert decoded["probe_set_digests"] == {
        "tune": "2f1e1e8909d9d5ef5f152d3426823904a12c6e0f7eec0615113d4a403a48962b",
        "judge": "9cb29bd99ce4f8c3bfb742e49fec7b7c7631d38f2c15272d0088a8f5b11a71dc",
    }
    assert decoded["manifest_sha256"] == report.manifest_sha256
    assert isinstance(report.manifest_sha256, str) and len(report.manifest_sha256) == 64


def test_g9_custody_guard_end_to_end(tmp_path: Path) -> None:
    tune, judge, _ = _loaded_sets(tmp_path)
    root = _section_52_repo(tmp_path)
    product = root / "src" / "mnemoseed_local" / "product" / "leak.py"
    product.parent.mkdir(parents=True, exist_ok=True)
    product.write_text("VALUE = 'tune gamma prompt'\n", encoding="utf-8")
    params = guards.GuardParams.from_probe_sets([tune, judge], custody_repo_root=root)
    report = guards.run_guards(
        [tune, judge], snapshot=_section_52_snapshot(), params=params, embedder=StubEmbedder()
    )
    g9 = _result(report, "G9")
    assert g9.passed is False
    assert report.verdict == "fail"


def test_from_probe_sets_reads_signed_thresholds(tmp_path: Path) -> None:
    rule = {
        **_RULE,
        "neardup_jaccard": 0.7,
        "neardup_cosine": 0.8,
        "neardup_margin": 0.05,
        "absence_nn_threshold": 0.4,
        "stop_df_min": 7,
    }
    tune = _probe_set("tune", [_probe("T-1", "tune cue")], rule_digest=rule)
    judge = _probe_set(
        "judge",
        [_probe("J-1", "judge cue", session_id="s-2", document_id="doc-2", turn_start=5)],
        rule_digest=rule,
    )
    params = guards.GuardParams.from_probe_sets([tune, judge], custody_repo_root=tmp_path)
    assert params.neardup_jaccard == 0.7
    assert params.neardup_cosine == 0.8
    assert params.neardup_margin == 0.05
    assert params.absence_nn_threshold == 0.4
    assert params.stop_df_min == 7


def test_from_probe_sets_requires_equal_rule_digest(tmp_path: Path) -> None:
    tune = _probe_set("tune", [_probe("T-1", "tune cue")])
    judge = _probe_set(
        "judge",
        [_probe("J-1", "judge cue", session_id="s-2", document_id="doc-2", turn_start=5)],
        rule_digest={**_RULE, "neardup_jaccard": 0.5},
    )
    with pytest.raises(InvalidRun):
        guards.GuardParams.from_probe_sets([tune, judge], custody_repo_root=tmp_path)


def test_guard_params_rejects_invalid_values(tmp_path: Path) -> None:
    with pytest.raises(InvalidRun):
        _params(tmp_path, neardup_jaccard=1.5)
    with pytest.raises(InvalidRun):
        _params(tmp_path, neardup_jaccard=True)
    with pytest.raises(InvalidRun):
        _params(tmp_path, neardup_cosine=-1.5)
    with pytest.raises(InvalidRun):
        _params(tmp_path, neardup_margin=-0.1)
    with pytest.raises(InvalidRun):
        _params(tmp_path, absence_nn_threshold=float("nan"))
    with pytest.raises(InvalidRun):
        _params(tmp_path, stop_df_min=0)
    with pytest.raises(InvalidRun):
        _params(tmp_path, max_probe_df=-1)
    with pytest.raises(InvalidRun):
        _params(tmp_path, custody_repo_root="not-a-path")


def test_run_guards_rejects_invalid_probe_set_inputs(tmp_path: Path) -> None:
    root = _clean_repo(tmp_path)
    snapshot = _snapshot({"t1a": "user: tune target\nassistant: ok"})
    tune = _probe_set("tune", [_probe("T-1", "tune cue")])
    with pytest.raises(InvalidRun):
        guards.run_guards([], snapshot=snapshot, params=_params(root), embedder=StubEmbedder())
    with pytest.raises(InvalidRun):
        guards.run_guards([tune, tune], snapshot=snapshot, params=_params(root), embedder=StubEmbedder())
    duplicate_phase = _probe_set("tune", [_probe("T-2", "other cue")], frozen_sha256="a" * 64)
    with pytest.raises(InvalidRun):
        guards.run_guards(
            [tune, duplicate_phase], snapshot=snapshot, params=_params(root), embedder=StubEmbedder()
        )


def test_embed_cached_deduplicates_and_rejects_malformed_cache(tmp_path: Path) -> None:
    embedder = StubEmbedder()
    vectors = guards.embed_cached(["Alpha", "alpha", "beta"], embedder, None)
    keys = {
        hashlib.sha256(normalize.normalize_text(text).encode("utf-8")).hexdigest()
        for text in ("Alpha", "beta")
    }
    assert set(vectors) == keys
    assert len(vectors[hashlib.sha256(b"alpha").hexdigest()]) == embedder.dimension
    assert len(embedder.calls) == 2

    cache = tmp_path / "embed-cache.json"
    cache.write_text("{not-json", encoding="utf-8")
    with pytest.raises(InvalidRun):
        guards.embed_cached(["alpha"], StubEmbedder(), cache)
    cache.write_text(json.dumps({"not-a-sha": [1.0]}), encoding="utf-8")
    with pytest.raises(InvalidRun):
        guards.embed_cached(["alpha"], StubEmbedder(), cache)


def test_embed_cached_persists_and_reuses(tmp_path: Path) -> None:
    cache = tmp_path / "embed-cache.json"
    first = StubEmbedder()
    vectors = guards.embed_cached(["alpha"], first, cache)
    assert cache.exists()
    second = StubEmbedder()
    reused = guards.embed_cached(["alpha"], second, cache)
    assert reused == vectors
    assert second.calls == []


def test_load_stop_entities_validation(tmp_path: Path) -> None:
    path = tmp_path / "stop.json"
    digest = _write_stop(path, [_stop_entry("generate_notes")])
    rules = guards.load_stop_entities(path, expected_sha256=digest)
    assert rules == (
        guards.StopEntityRule("generate_notes", "synthetic fixture stop entity", "owner", "2026-12-19"),
    )
    with pytest.raises(InvalidRun):
        guards.load_stop_entities(path, expected_sha256="0" * 64)

    duplicate = tmp_path / "duplicate.json"
    duplicate_digest = _write_stop(duplicate, [_stop_entry("x"), _stop_entry("x")])
    with pytest.raises(InvalidRun):
        guards.load_stop_entities(duplicate, expected_sha256=duplicate_digest)

    empty_audit = tmp_path / "empty_audit.json"
    empty_digest = _write_stop(
        empty_audit,
        [{"entity": "x", "rationale": "", "added_by": "owner", "date": "2026-12-19"}],
    )
    with pytest.raises(InvalidRun):
        guards.load_stop_entities(empty_audit, expected_sha256=empty_digest)

    bad_schema = tmp_path / "bad_schema.json"
    bad_digest = _write_stop(bad_schema, [_stop_entry("x")], schema="wrong")
    with pytest.raises(InvalidRun):
        guards.load_stop_entities(bad_schema, expected_sha256=bad_digest)


def test_absence_scan_reports_recomputed_facts(tmp_path: Path) -> None:
    chunks = {"t1a": "user: tonic water note\nassistant: ok"}
    snapshot = _snapshot(chunks)
    clean = guards.absence_scan("quartz specimen", snapshot, StubEmbedder(), 0.55)
    assert clean.lexical_hits == 0
    assert clean.entity_hits == 0
    assert clean.nn_max_cosine is not None
    assert clean.passes is True
    hit = guards.absence_scan("tonic water note", snapshot, StubEmbedder(), 0.55)
    assert hit.lexical_hits > 0
    assert hit.passes is False


def test_g6_missing_target_authored_present_rejected(tmp_path: Path) -> None:
    judge_text = "user: judge target\nassistant: ok"
    snapshot = _snapshot({"j1a": judge_text})
    tune = [
        _probe(
            "T-1",
            "tune cue",
            presence=True,
            family=(("t1a", normalize.text_sha256("user: tune target\nassistant: ok")),),
        )
    ]
    judge = [
        _probe(
            "J-1",
            "judge cue long enough",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(judge_text)),),
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot)
    g6 = _result(report, "G6")
    assert g6.passed is False
    assert any(item.startswith("missing_target:") for item in g6.violations)
    assert _result(report, "G8").passed is False


def test_g6_missing_target_authored_absent_defers_to_g8(tmp_path: Path) -> None:
    tune_text = "user: tune target\nassistant: ok"
    judge_text = "user: judge target\nassistant: ok"
    snapshot = _snapshot({"t1a": tune_text, "j1a": judge_text})
    tune = [
        _probe("T-1", "tune cue", family=(("t1a", normalize.text_sha256(tune_text)),)),
        _probe(
            "T-2",
            "tune missing cue",
            presence=False,
            family=(("t4a", normalize.text_sha256("user: missing target\nassistant: ok")),),
        ),
    ]
    judge = [
        _probe(
            "J-1",
            "judge cue long enough",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(judge_text)),),
        )
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot)
    assert _result(report, "G6").passed is True
    assert _result(report, "G8").passed is True
    assert report.computed_presence["T-2"] is False


def _g7_check(
    tmp_path: Path,
    target: str,
    other: str,
    *,
    embedder: StubEmbedder | None = None,
) -> guards.GuardResult:
    snapshot = _snapshot({"t1a": target, "j1a": other})
    root = _clean_repo(tmp_path)
    path = _write_manifest(root, [_manifest_entry("T-1", "t1a", target)])
    manifest = guards.load_target_manifest(path)
    return guards.target_manifest_check(
        manifest,
        snapshot,
        embedder=embedder if embedder is not None else StubEmbedder(),
        params=_params(root),
    )


def test_g7_window24_arm_isolated(tmp_path: Path) -> None:
    shared = "abcdefghijklmnopqrstuvwx"
    target = f"zzzz{shared}tttt"
    other = f"qqqq{shared}pppp"
    result = _g7_check(tmp_path, target, other)
    assert result.passed is False
    assert any(":window24" in item for item in result.violations)
    assert all("jaccard" not in item and "cosine" not in item for item in result.violations)


def test_g7_jaccard_arm_isolated(tmp_path: Path) -> None:
    target = (
        "aababbbbaababbabbaabaaaababaabbabaabbabaababbabbbbababbabbabaabbbababbb"
        "aaaaaabbbbbabaababbabbbbbabbaaaaabaaaabababaabbaaa"
    )
    other = (
        "babbbbbbaabbbbabababaaabaaabbabaabbbabaaabaabbabbaaaabaababaabababbb"
        "abbbaaababbababbbaaaaaaaabbbbbbababaabababaababaaabb"
    )
    result = _g7_check(tmp_path, target, other)
    assert result.passed is False
    assert any(":jaccard" in item for item in result.violations)
    assert all("window24" not in item and "cosine" not in item for item in result.violations)


def _g8_absent_result(
    tmp_path: Path,
    chunks: dict[str, str],
    cue: str,
    *,
    embedder: StubEmbedder | None = None,
) -> guards.GuardResult:
    snapshot = _snapshot(chunks)
    tune = [
        _probe(
            "T-1",
            "tune unrelated cue",
            family=(("t1a", normalize.text_sha256(chunks["t1a"])),),
        )
    ]
    judge = [
        _probe(
            "J-1",
            "judge unrelated cue",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(chunks["j1a"])),),
        ),
        _probe(
            "J-2",
            cue,
            kind="honest_empty",
            stratum="owner_authored",
            presence=False,
        ),
    ]
    report = _two_set_report(tmp_path, tune, judge, snapshot, embedder)
    return _result(report, "G8")


def test_g8_absence_lexical_arm_isolated(tmp_path: Path) -> None:
    cue = "sample probe"
    hit_chunks = {
        "t1a": "user: zeta sample probe here\nassistant: ok",
        "j1a": "user: judge target\nassistant: ok",
    }
    hit = _g8_absent_result(tmp_path / "hit", hit_chunks, cue)
    assert hit.passed is False
    assert any(item.startswith("absence_lexical:") for item in hit.violations)
    assert not any(item.startswith("absence_entity:") for item in hit.violations)
    assert not any(item.startswith("absence_nn:") for item in hit.violations)
    clean_chunks = {
        "t1a": "user: tune target\nassistant: ok",
        "j1a": "user: judge target\nassistant: ok",
    }
    clean = _g8_absent_result(tmp_path / "clean", clean_chunks, cue)
    assert clean.passed is True


def test_g8_absence_entity_arm_isolated(tmp_path: Path) -> None:
    cue = "please fix `generate_notes` now"
    hit_chunks = {
        "t1a": "user: fix generate_notes item\nassistant: ok",
        "j1a": "user: judge target\nassistant: ok",
    }
    hit = _g8_absent_result(tmp_path / "hit", hit_chunks, cue)
    assert hit.passed is False
    assert any(item.startswith("absence_entity:") for item in hit.violations)
    assert not any(item.startswith("absence_nn:") for item in hit.violations)
    clean_chunks = {
        "t1a": "user: unrelated tune target\nassistant: ok",
        "j1a": "user: unrelated judge target\nassistant: ok",
    }
    clean = _g8_absent_result(tmp_path / "clean", clean_chunks, cue)
    assert clean.passed is True


def test_g8_absence_nn_arm_isolated(tmp_path: Path) -> None:
    cue = "unrelated absent topic"
    chunks = {
        "t1a": "user: tune target\nassistant: ok",
        "j1a": "user: judge target\nassistant: ok",
    }
    embedder = StubEmbedder({cue: [1.0, 0.0], chunks["t1a"]: [1.0, 0.2]})
    hit = _g8_absent_result(tmp_path / "hit", chunks, cue, embedder=embedder)
    assert hit.passed is False
    assert any(item.startswith("absence_nn:") for item in hit.violations)
    assert not any(item.startswith("absence_lexical:") for item in hit.violations)
    assert not any(item.startswith("absence_entity:") for item in hit.violations)
    clean = _g8_absent_result(tmp_path / "clean", chunks, cue)
    assert clean.passed is True


def _g9_result(
    tmp_path: Path,
    tune: list[Probe],
    judge: list[Probe],
    snapshot: guards.SnapshotFacts,
    leak_text: str,
    **overrides: Any,
) -> guards.GuardResult:
    root = _clean_repo(tmp_path)
    leak = root / "src" / "mnemoseed_local" / "product" / "leak.py"
    leak.write_text(leak_text, encoding="utf-8")
    _write_manifest(
        root,
        [
            _manifest_entry(f"Q-{chunk_id}", chunk_id, chunk.text)
            for chunk_id, chunk in sorted(snapshot.chunks.items())
        ],
    )
    report = guards.run_guards(
        [_probe_set("tune", tune), _probe_set("judge", judge)],
        snapshot=snapshot,
        params=_params(root, **overrides),
        embedder=StubEmbedder(),
    )
    return _result(report, "G9")


def test_g9_max_probe_df_override_changes_result(tmp_path: Path) -> None:
    chunks = {
        "t1a": "user: alpha target\nassistant: ok",
        "t2a": "user: bravo target\nassistant: ok",
        "j1a": "user: charlie target\nassistant: ok",
    }
    snapshot = _snapshot(chunks)
    tune = [
        _probe("T-1", "alpha zzzzz", family=(("t1a", normalize.text_sha256(chunks["t1a"])),)),
        _probe("T-2", "bravo zzzzz", family=(("t2a", normalize.text_sha256(chunks["t2a"])),)),
    ]
    judge = [
        _probe(
            "J-1",
            "charlie zzzzz",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(chunks["j1a"])),),
        )
    ]
    default = _g9_result(tmp_path, tune, judge, snapshot, "zzzzz\n")
    assert default.passed is True
    override = _g9_result(tmp_path, tune, judge, snapshot, "zzzzz\n", max_probe_df=3)
    assert override.passed is False
    assert any(hit["kind"] == "ngram" for hit in override.numbers["hits"])


def test_g9_max_corpus_df_override_changes_result(tmp_path: Path) -> None:
    chunks = {
        "t1a": "user: quartz alpha\nassistant: ok",
        "c2": "user: quartz bravo\nassistant: ok",
        "c3": "user: quartz charlie\nassistant: ok",
        "c4": "user: quartz delta\nassistant: ok",
        "c5": "user: quartz echo\nassistant: ok",
        "j1a": "user: judge target\nassistant: ok",
    }
    snapshot = _snapshot(chunks)
    tune = [_probe("T-1", "quartz specimen", family=(("t1a", normalize.text_sha256(chunks["t1a"])),))]
    judge = [
        _probe(
            "J-1",
            "judge different cue",
            session_id="s-2",
            document_id="doc-2",
            turn_start=5,
            family=(("j1a", normalize.text_sha256(chunks["j1a"])),),
        )
    ]
    default = _g9_result(tmp_path, tune, judge, snapshot, "VALUE = 'quartz'\n")
    assert default.passed is True
    override = _g9_result(tmp_path, tune, judge, snapshot, "VALUE = 'quartz'\n", max_corpus_df=5)
    assert override.passed is False
    assert any(hit["kind"] == "ngram" for hit in override.numbers["hits"])


def test_g9_requires_product_scan_root(tmp_path: Path) -> None:
    tune, judge, _ = _loaded_sets(tmp_path)
    snapshot = _section_52_snapshot()
    root = tmp_path / "repo"
    root.mkdir()
    _write_manifest(
        root,
        [
            _manifest_entry(f"Q-{chunk_id}", chunk_id, chunk.text)
            for chunk_id, chunk in sorted(snapshot.chunks.items())
        ],
    )
    params = guards.GuardParams.from_probe_sets([tune, judge], custody_repo_root=root)
    with pytest.raises(InvalidRun):
        guards.run_guards([tune, judge], snapshot=snapshot, params=params, embedder=StubEmbedder())
