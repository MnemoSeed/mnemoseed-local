"""Probe-set document loader, anchor verification and bucket assignment."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mnemoseed_local.eval.realcorpus_recall import normalize, probes
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun
from mnemoseed_local.eval.realcorpus_recall.probes import (
    ANCHOR_SCHEMA,
    BUCKETS,
    FROZEN_SHA256_ALGORITHM,
    KINDS,
    PHASES,
    PROBE_SET_SCHEMA,
    STRATA,
    BucketReport,
    FamilyMember,
    Presence,
    Probe,
    ProbeSet,
    frozen_digest,
    load_probe_set,
    probe_set_digest,
    rules_sha256,
    validate_buckets,
)

_TUNE_JSON = (
    r"""{"schema":"mnemoseed.probe-set/1","status":"FROZEN - synthetic fixture (test only)","signed"""
    r"""":true,"owner_signature":{"kind":"owner_chat_authorization","verbatim":"synthetic fixture ap"""
    r"""proval","date":"2026-12-19","provenance":"synthetic test fixture"},"frozen_at":"2026-12-19","""
    r""""frozen_sha256_algorithm":"sha256 of UTF-8 JSON with frozen_sha256 removed (top and per-entr"""
    r"""y), sort_keys=True, ensure_ascii=False, separators=(',', ':')","phase":"tune","snapshot":{"c"""
    r"""orpus_manifest_sha256":"1111111111111111111111111111111111111111111111111111111111111111","c"""
    r"""onfig_sha256":"2222222222222222222222222222222222222222222222222222222222222222","embedder_m"""
    r"""odel_version":"stub@0000000000000000","row_count":52,"vector_sha256":"3333333333333333333333"""
    r"""333333333333333333333333333333333333333333","score_sha256":"44444444444444444444444444444444"""
    r"""44444444444444444444444444444444","model_sha256":"555555555555555555555555555555555555555555"""
    r"""5555555555555555555555","semantic_root_sha256":"66666666666666666666666666666666666666666666"""
    r"""66666666666666666666"},"rule_digest":{"normalization":"mnemoseed-normalize/1","ngram_n":5,"u"""
    r"""nspaced":true,"neardup_jaccard":0.85,"neardup_cosine":0.9,"neardup_margin":0.01,"absence_nn_"""
    r"""threshold":0.55,"absence_calibration_digest":"7777777777777777777777777777777777777777777777"""
    r"""777777777777777777","stop_entities":"8888888888888888888888888888888888888888888888888888888"""
    r"""888888888","stop_df_min":20},"entries":[{"qid":"T-1","cue":"how should routing handle retrie"""
    r"""s","lang":"en","kind":"positive","stratum":"cross_turn","source":{"origin":"synthetic","sess"""
    r"""ion_id":"s-1","turn_start":2,"turn_end":2,"document_id":"doc-1"},"family":[{"chunk_id":"t1a"""
    r"""","normalized_text_sha256":"49bc22f3bd6faf617490709ac2489dc5e1743769944c6390c4e88380534400d1"""
    r""""}],"overlap":{"cue_in_target":false,"char5_jaccard":0.047619,"entity_overlap":0.0},"presenc"""
    r"""e":{"verified":true,"checked_at":"2026-12-19"},"absence":null,"author":"owner","date":"2026-"""
    r"""12-19","frozen_sha256":"ecec28a0abf0994bc254a48000dabda13f86b0641b8f1c22fa6339f7ea025727"},{"""
    r""""qid":"T-2","cue":"tune gamma prompt","lang":"en","kind":"positive","stratum":"self_cue","so"""
    r"""urce":{"origin":"synthetic","session_id":"s-1","turn_start":6,"turn_end":6,"document_id":"do"""
    r"""c-1"},"family":[{"chunk_id":"t2a","normalized_text_sha256":"c1bd2335871ab6651ac27bd10546691a"""
    r"""91408e2fe7a5b5456671e6606dbfbc0c"}],"overlap":{"cue_in_target":true,"char5_jaccard":0.407407"""
    r""","entity_overlap":0.0},"presence":{"verified":true,"checked_at":"2026-12-19"},"absence":null"""
    r""","author":"owner","date":"2026-12-19","frozen_sha256":"0d5d715df9600d1afca7830565ee0d9110d44"""
    r"""5dde5f5374f13e1a97b253689ae"},{"qid":"T-3","cue":"absent niobium specimen","lang":"en","kind"""
    r"""":"honest_empty","stratum":"owner_authored","source":{"origin":"synthetic","session_id":null"""
    r""","turn_start":null,"turn_end":null,"document_id":null},"family":[],"overlap":null,"presence"""
    r"""":{"verified":false,"checked_at":"2026-12-19"},"absence":{"lexical_hits":0,"entity_hits":0,"""
    r""""nn_max_cosine":0.11,"nn_chunk_id":"t1a","attested_by":"owner","attested_at":"2026-12-19"},"""
    r""""author":"owner","date":"2026-12-19","frozen_sha256":"3b73b805835df642fbaef9f03cc2e3b67659f8"""
    r"""d0f7b74f7b79b3e87a3102c187"},{"qid":"T-4","cue":"what did we say about delta","lang":"en","k"""
    r"""ind":"miss_seed","stratum":"cross_turn","source":{"origin":"synthetic","session_id":"s-1","t"""
    r"""urn_start":9,"turn_end":9,"document_id":"doc-1"},"family":[{"chunk_id":"t4a","normalized_tex"""
    r"""t_sha256":"b64f1df742b161af8bf107dbaccb3a55822ee7b3a66972db64f2771d12785479"}],"overlap":{"c"""
    r"""ue_in_target":false,"char5_jaccard":0.023256,"entity_overlap":0.0},"presence":{"verified":fa"""
    r"""lse,"checked_at":"2026-12-19"},"absence":null,"author":"owner","date":"2026-12-19","frozen_s"""
    r"""ha256":"019824a3daeebfb38f30d54fd5168f84a88ab3bf7663e079b0ab16560555e9d3"}],"frozen_sha256":"""
    r""""2f1e1e8909d9d5ef5f152d3426823904a12c6e0f7eec0615113d4a403a48962b"}"""
)

_JUDGE_JSON = (
    r"""{"schema":"mnemoseed.probe-set/1","status":"FROZEN - synthetic fixture (test only)","signed"""
    r"""":true,"owner_signature":{"kind":"owner_chat_authorization","verbatim":"synthetic fixture ap"""
    r"""proval","date":"2026-12-19","provenance":"synthetic test fixture"},"frozen_at":"2026-12-19","""
    r""""frozen_sha256_algorithm":"sha256 of UTF-8 JSON with frozen_sha256 removed (top and per-entr"""
    r"""y), sort_keys=True, ensure_ascii=False, separators=(',', ':')","phase":"judge","snapshot":{"""
    r""""corpus_manifest_sha256":"1111111111111111111111111111111111111111111111111111111111111111","""
    r""""config_sha256":"2222222222222222222222222222222222222222222222222222222222222222","embedder"""
    r"""_model_version":"stub@0000000000000000","row_count":52,"vector_sha256":"33333333333333333333"""
    r"""33333333333333333333333333333333333333333333","score_sha256":"444444444444444444444444444444"""
    r"""4444444444444444444444444444444444","model_sha256":"5555555555555555555555555555555555555555"""
    r"""555555555555555555555555","semantic_root_sha256":"666666666666666666666666666666666666666666"""
    r"""6666666666666666666666"},"rule_digest":{"normalization":"mnemoseed-normalize/1","ngram_n":5,"""
    r""""unspaced":true,"neardup_jaccard":0.85,"neardup_cosine":0.9,"neardup_margin":0.01,"absence_n"""
    r"""n_threshold":0.55,"absence_calibration_digest":"77777777777777777777777777777777777777777777"""
    r"""77777777777777777777","stop_entities":"88888888888888888888888888888888888888888888888888888"""
    r"""88888888888","stop_df_min":20},"entries":[{"qid":"J-1","cue":"which pipeline records the rec"""
    r"""all result","lang":"en","kind":"miss_seed","stratum":"cross_turn","source":{"origin":"synthe"""
    r"""tic","session_id":"s-2","turn_start":3,"turn_end":3,"document_id":"doc-2"},"family":[{"chunk"""
    r"""_id":"j1a","normalized_text_sha256":"7b2882ea7d40fe6ee5a933588b331603378ba45cf5bc6ac7f6d273d"""
    r"""726e07dcb"}],"overlap":{"cue_in_target":false,"char5_jaccard":0.030303,"entity_overlap":0.0}"""
    r""","presence":{"verified":true,"checked_at":"2026-12-19"},"absence":null,"author":"owner","dat"""
    r"""e":"2026-12-19","frozen_sha256":"76845399bfd2476f8e5f389b9dc030ab235be1fda1c2337974e244128d1"""
    r"""d5f7d"},{"qid":"J-2","cue":"judge two prompt","lang":"en","kind":"positive","stratum":"self_"""
    r"""cue","source":{"origin":"synthetic","session_id":"s-2","turn_start":7,"turn_end":7,"document"""
    r"""_id":"doc-2"},"family":[{"chunk_id":"j2a","normalized_text_sha256":"6ba20939ee10c3707507f536"""
    r"""9fde9f18bd6d715b6b7a78ff7c3d196d830ff84a"}],"overlap":{"cue_in_target":true,"char5_jaccard":"""
    r"""0.322581,"entity_overlap":0.0},"presence":{"verified":false,"checked_at":"2026-12-19"},"abse"""
    r"""nce":null,"author":"owner","date":"2026-12-19","frozen_sha256":"d4d7fa0f8aa64c0a6abe7b349bc8"""
    r"""7a75f265cb68e23a1c8579eeb126c87639a2"},{"qid":"J-3","cue":"unknown osmium inventory","lang":"""
    r""""en","kind":"honest_empty","stratum":"self_cue","source":{"origin":"synthetic","session_id":"""
    r"""null,"turn_start":null,"turn_end":null,"document_id":null},"family":[],"overlap":null,"prese"""
    r"""nce":{"verified":false,"checked_at":"2026-12-19"},"absence":{"lexical_hits":0,"entity_hits":"""
    r"""0,"nn_max_cosine":0.13,"nn_chunk_id":"j1a","attested_by":"owner","attested_at":"2026-12-19"}"""
    r""","author":"owner","date":"2026-12-19","frozen_sha256":"5972e7356062a828912679b881e326108c9ac"""
    r"""52d5db1034b80d7e924d733eacf"},{"qid":"J-4","cue":"remind me about judge four","lang":"en","k"""
    r"""ind":"miss_seed","stratum":"cross_turn","source":{"origin":"synthetic","session_id":"s-2","t"""
    r"""urn_start":11,"turn_end":11,"document_id":"doc-2"},"family":[{"chunk_id":"j4a","normalized_t"""
    r"""ext_sha256":"b34d9d9b6331297b775186e8042397b90f87c7ed5e81fd8914548bb3c342eb7a"}],"overlap":{"""
    r""""cue_in_target":false,"char5_jaccard":0.111111,"entity_overlap":0.0},"presence":{"verified":"""
    r"""false,"checked_at":"2026-12-19"},"absence":null,"author":"owner","date":"2026-12-19","frozen"""
    r"""_sha256":"52312b9f5bf7202c0bb9b14a150fc7dc12b7a60c61161438971817930a59303f"}],"frozen_sha256"""
    r"""":"9cb29bd99ce4f8c3bfb742e49fec7b7c7631d38f2c15272d0088a8f5b11a71dc"}"""
)

_ANCHOR_JSON = (
    r"""{"schema":"mnemoseed.probe-set-anchor/1","sets":[{"phase":"tune","digest":"2f1e1e8909d9d5ef5"""
    r"""f152d3426823904a12c6e0f7eec0615113d4a403a48962b","entry_count":4,"qids":["T-1","T-2","T-3","""
    r""""T-4"],"signed":true,"owner_signature":{"kind":"owner_chat_authorization","verbatim":"synthe"""
    r"""tic fixture approval","date":"2026-12-19","provenance":"synthetic test fixture"},"date":"202"""
    r"""6-12-19"},{"phase":"judge","digest":"9cb29bd99ce4f8c3bfb742e49fec7b7c7631d38f2c15272d0088a8f"""
    r"""5b11a71dc","entry_count":4,"qids":["J-1","J-2","J-3","J-4"],"signed":true,"owner_signature":"""
    r"""{"kind":"owner_chat_authorization","verbatim":"synthetic fixture approval","date":"2026-12-1"""
    r"""9","provenance":"synthetic test fixture"},"date":"2026-12-19"}]}"""
)

_TUNE_DIGEST = "2f1e1e8909d9d5ef5f152d3426823904a12c6e0f7eec0615113d4a403a48962b"
_JUDGE_DIGEST = "9cb29bd99ce4f8c3bfb742e49fec7b7c7631d38f2c15272d0088a8f5b11a71dc"
_RULES_SHA256 = "fdba7d165889b75d73cf23241d2959b1c1286ba5852685f28384c9488a475815"

_ENTRY_DIGESTS = {
    "T-1": "ecec28a0abf0994bc254a48000dabda13f86b0641b8f1c22fa6339f7ea025727",
    "T-2": "0d5d715df9600d1afca7830565ee0d9110d445dde5f5374f13e1a97b253689ae",
    "T-3": "3b73b805835df642fbaef9f03cc2e3b67659f8d0f7b74f7b79b3e87a3102c187",
    "T-4": "019824a3daeebfb38f30d54fd5168f84a88ab3bf7663e079b0ab16560555e9d3",
    "J-1": "76845399bfd2476f8e5f389b9dc030ab235be1fda1c2337974e244128d1d5f7d",
    "J-2": "d4d7fa0f8aa64c0a6abe7b349bc87a75f265cb68e23a1c8579eeb126c87639a2",
    "J-3": "5972e7356062a828912679b881e326108c9ac52d5db1034b80d7e924d733eacf",
    "J-4": "52312b9f5bf7202c0bb9b14a150fc7dc12b7a60c61161438971817930a59303f",
}

_AUTHORED_PRESENCE = {
    "T-1": True,
    "T-2": True,
    "T-3": False,
    "T-4": False,
    "J-1": True,
    "J-2": False,
    "J-3": False,
    "J-4": False,
}


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _fixture(
    tmp_path: Path,
    *,
    tune: str = _TUNE_JSON,
    judge: str = _JUDGE_JSON,
    anchor: str = _ANCHOR_JSON,
) -> tuple[Path, Path, Path]:
    return (
        _write(tmp_path, "tune.json", tune),
        _write(tmp_path, "judge.json", judge),
        _write(tmp_path, "anchor.json", anchor),
    )


def _dump(document: dict[str, Any]) -> str:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"))


def _refreeze_entry(document: dict[str, Any], index: int) -> None:
    entry = document["entries"][index]
    entry["frozen_sha256"] = frozen_digest(entry)


def _refreeze(document: dict[str, Any]) -> None:
    document["frozen_sha256"] = frozen_digest(document)


def _tune_doc() -> dict[str, Any]:
    return json.loads(_TUNE_JSON)


def _judge_doc() -> dict[str, Any]:
    return json.loads(_JUDGE_JSON)


def _anchor_doc() -> dict[str, Any]:
    return json.loads(_ANCHOR_JSON)


def _load_judge(tmp_path: Path, **overrides: str) -> ProbeSet:
    _, judge_path, anchor_path = _fixture(tmp_path, **overrides)
    return load_probe_set(judge_path, expected_phase="judge", anchor=anchor_path)


def _load_tune(tmp_path: Path, **overrides: str) -> ProbeSet:
    tune_path, _, anchor_path = _fixture(tmp_path, **overrides)
    return load_probe_set(tune_path, expected_phase="tune", anchor=anchor_path)


def test_literals_reproduce_digests() -> None:
    assert frozen_digest(_tune_doc()) == _TUNE_DIGEST
    assert frozen_digest(_judge_doc()) == _JUDGE_DIGEST
    for document in (_tune_doc(), _judge_doc()):
        for entry in document["entries"]:
            assert frozen_digest(entry) == entry["frozen_sha256"]
            assert entry["frozen_sha256"] == _ENTRY_DIGESTS[entry["qid"]]


def test_loader_returns_binding_attributes(tmp_path: Path) -> None:
    judge = _load_judge(tmp_path)
    assert isinstance(judge, ProbeSet)
    assert judge.schema == PROBE_SET_SCHEMA
    assert judge.phase == "judge"
    assert judge.frozen_sha256 == _JUDGE_DIGEST
    assert probe_set_digest(judge) == _JUDGE_DIGEST
    assert rules_sha256(judge) == _RULES_SHA256
    assert judge.status.startswith("FROZEN")
    assert judge.signed is True
    assert set(judge.owner_signature) == {"kind", "verbatim", "date", "provenance"}
    assert judge.frozen_sha256_algorithm == FROZEN_SHA256_ALGORITHM
    assert judge.rule_digest["normalization"] == normalize.NORMALIZATION_ID
    assert len(judge.entries) == 4
    first = judge.entries[0]
    assert isinstance(first, Probe)
    assert first.qid == "J-1"
    assert first.cue == "which pipeline records the recall result"
    assert first.lang == "en"
    assert first.kind == "miss_seed"
    assert first.stratum == "cross_turn"
    assert set(first.source) == {"origin", "session_id", "turn_start", "turn_end", "document_id"}
    assert first.family == (
        FamilyMember(
            chunk_id="j1a",
            normalized_text_sha256="7b2882ea7d40fe6ee5a933588b331603378ba45cf5bc6ac7f6d273d726e07dcb",
        ),
    )
    assert first.overlap is not None and first.overlap["cue_in_target"] is False
    assert isinstance(first.presence, Presence)
    assert first.presence == Presence(verified=True, checked_at="2026-12-19")
    assert first.absence is None
    assert first.competitor is None
    assert first.author == "owner"
    assert first.date == "2026-12-19"
    assert first.frozen_sha256 == _ENTRY_DIGESTS["J-1"]
    empty = judge.entries[2]
    assert empty.qid == "J-3"
    assert empty.family == ()
    assert empty.overlap is None
    assert empty.absence is not None and empty.absence["lexical_hits"] == 0


def test_constants() -> None:
    assert PROBE_SET_SCHEMA == "mnemoseed.probe-set/1"
    assert ANCHOR_SCHEMA == "mnemoseed.probe-set-anchor/1"
    assert PHASES == ("tune", "judge")
    assert STRATA == frozenset({"self_cue", "cross_turn", "owner_authored"})
    assert KINDS == frozenset({"positive", "miss_seed", "honest_empty"})
    assert BUCKETS == ("primary", "self_cue", "honest_empty", "unavailable")
    assert probes.DEFAULT_ANCHOR_PATH == Path(
        "docs/zh/eval/realcorpus-recall/probe-sets/probe-set-anchor.json"
    )
    assert FROZEN_SHA256_ALGORITHM == (
        "sha256 of UTF-8 JSON with frozen_sha256 removed (top and per-entry), "
        "sort_keys=True, ensure_ascii=False, separators=(',', ':')"
    )


def test_duplicate_qid_rejected(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["entries"][1]["qid"] = "J-1"
    with pytest.raises(InvalidRun, match="duplicate qid"):
        _load_judge(tmp_path, judge=_dump(judge))


def test_duplicate_qid_rejected_even_with_valid_digests(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["entries"][1]["qid"] = "J-1"
    _refreeze_entry(judge, 1)
    _refreeze(judge)
    with pytest.raises(InvalidRun, match="duplicate qid"):
        _load_judge(tmp_path, judge=_dump(judge))


def test_unknown_stratum_rejected(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["entries"][0]["stratum"] = "bogus"
    with pytest.raises(InvalidRun, match="stratum"):
        _load_judge(tmp_path, judge=_dump(judge))


def test_unknown_kind_rejected(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["entries"][0]["kind"] = "nonsense"
    with pytest.raises(InvalidRun, match="kind"):
        _load_judge(tmp_path, judge=_dump(judge))


def test_absence_must_be_present_null_or_object(tmp_path: Path) -> None:
    judge = _judge_doc()
    del judge["entries"][0]["absence"]
    with pytest.raises(InvalidRun, match="malformed"):
        _load_judge(tmp_path, judge=_dump(judge))
    judge = _judge_doc()
    judge["entries"][0]["absence"] = {}
    with pytest.raises(InvalidRun, match="malformed"):
        _load_judge(tmp_path, judge=_dump(judge))


def test_absence_missing_fields_rejected(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["entries"][2]["absence"] = {"lexical_hits": 0}
    with pytest.raises(InvalidRun):
        _load_judge(tmp_path, judge=_dump(judge))


def test_digest_tamper_rejected(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["entries"][0]["cue"] = "which pipeline records the recall output"
    with pytest.raises(InvalidRun, match="digest mismatch"):
        _load_judge(tmp_path, judge=_dump(judge))
    judge = _judge_doc()
    judge["status"] = "FROZEN - altered"
    with pytest.raises(InvalidRun, match="digest mismatch"):
        _load_judge(tmp_path, judge=_dump(judge))


def test_unknown_top_level_key_rejected(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["extra"] = 1
    with pytest.raises(InvalidRun, match="malformed"):
        _load_judge(tmp_path, judge=_dump(judge))


def test_phase_mismatch_rejected(tmp_path: Path) -> None:
    with pytest.raises(InvalidRun, match="phase"):
        _load_judge(tmp_path, judge=_TUNE_JSON)


def test_unsigned_document_rejected(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["signed"] = False
    _refreeze(judge)
    with pytest.raises(InvalidRun):
        _load_judge(tmp_path, judge=_dump(judge))
    judge = _judge_doc()
    judge["owner_signature"]["provenance"] = ""
    _refreeze(judge)
    with pytest.raises(InvalidRun):
        _load_judge(tmp_path, judge=_dump(judge))


def test_algorithm_mismatch_rejected(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["frozen_sha256_algorithm"] = "sha256"
    _refreeze(judge)
    with pytest.raises(InvalidRun):
        _load_judge(tmp_path, judge=_dump(judge))


def test_rule_digest_checks(tmp_path: Path) -> None:
    for key, value in (
        ("normalization", "other"),
        ("ngram_n", 4),
        ("unspaced", False),
        ("neardup_jaccard", 1.5),
        ("neardup_cosine", -1.5),
        ("neardup_margin", -0.1),
        ("absence_nn_threshold", 1.1),
        ("absence_calibration_digest", "xyz"),
        ("stop_entities", "xyz"),
        ("stop_df_min", 0),
        ("neardup_jaccard", True),
        ("stop_df_min", True),
    ):
        judge = _judge_doc()
        judge["rule_digest"][key] = value
        _refreeze(judge)
        with pytest.raises(InvalidRun):
            _load_judge(tmp_path, judge=_dump(judge))


def test_snapshot_checks(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["snapshot"]["vector_sha256"] = "0" * 63
    _refreeze(judge)
    with pytest.raises(InvalidRun):
        _load_judge(tmp_path, judge=_dump(judge))
    judge = _judge_doc()
    judge["snapshot"]["row_count"] = -1
    _refreeze(judge)
    with pytest.raises(InvalidRun):
        _load_judge(tmp_path, judge=_dump(judge))
    judge = _judge_doc()
    judge["snapshot"]["embedder_model_version"] = ""
    _refreeze(judge)
    with pytest.raises(InvalidRun):
        _load_judge(tmp_path, judge=_dump(judge))


def test_entry_shape_checks(tmp_path: Path) -> None:
    def rejected(mutate: Any, pattern: str | None = None) -> None:
        judge = _judge_doc()
        mutate(judge)
        with pytest.raises(InvalidRun, match=pattern):
            _load_judge(tmp_path, judge=_dump(judge))

    rejected(lambda doc: doc["entries"][2]["family"].append(doc["entries"][0]["family"][0]))
    rejected(lambda doc: doc["entries"][0]["family"].clear())
    rejected(lambda doc: doc["entries"][2].__setitem__("overlap", {"cue_in_target": False}))
    rejected(lambda doc: doc["entries"][0].__setitem__("overlap", None))
    rejected(lambda doc: doc["entries"][2].__setitem__("absence", None))
    rejected(lambda doc: doc["entries"][0].__setitem__("absence", {}))
    rejected(lambda doc: doc["entries"][0].__setitem__("competitor", {"chunk_id": "x"}))
    rejected(lambda doc: doc["entries"][0].__setitem__("writer", "extra"))
    rejected(lambda doc: doc["entries"][0].__setitem__("date", "2026-1-9"))
    rejected(lambda doc: doc["entries"][0].__setitem__("author", ""))
    rejected(lambda doc: doc["entries"][0].__setitem__("qid", ""))
    rejected(lambda doc: doc["entries"][0]["source"].__setitem__("origin", ""))
    rejected(lambda doc: doc["entries"][0]["source"].__setitem__("turn_start", True))
    rejected(lambda doc: doc["entries"][0]["presence"].__setitem__("verified", "yes"))
    rejected(lambda doc: doc["entries"][0].__setitem__("cue", ""))
    for key in ("kind", "stratum"):
        for value in (["positive"], {"value": "positive"}):
            rejected(lambda doc, k=key, v=value: doc["entries"][0].__setitem__(k, v), key)


def test_presence_checked_at_is_str_allowing_empty(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["entries"][0]["presence"]["checked_at"] = ""
    _refreeze_entry(judge, 0)
    _refreeze(judge)
    anchor = _anchor_doc()
    anchor["sets"][1]["digest"] = judge["frozen_sha256"]
    loaded = _load_judge(tmp_path, judge=_dump(judge), anchor=_dump(anchor))
    assert loaded.entries[0].presence.checked_at == ""

    for value in (20261219, ["2026-12-19"], None):
        judge = _judge_doc()
        judge["entries"][0]["presence"]["checked_at"] = value
        _refreeze_entry(judge, 0)
        _refreeze(judge)
        anchor = _anchor_doc()
        anchor["sets"][1]["digest"] = judge["frozen_sha256"]
        with pytest.raises(InvalidRun, match="presence: checked_at"):
            _load_judge(tmp_path, judge=_dump(judge), anchor=_dump(anchor))


def test_absence_nn_chunk_id_is_str_allowing_empty(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["entries"][2]["absence"]["nn_chunk_id"] = ""
    _refreeze_entry(judge, 2)
    _refreeze(judge)
    anchor = _anchor_doc()
    anchor["sets"][1]["digest"] = judge["frozen_sha256"]
    loaded = _load_judge(tmp_path, judge=_dump(judge), anchor=_dump(anchor))
    assert loaded.entries[2].absence is not None
    assert loaded.entries[2].absence["nn_chunk_id"] == ""

    for value in (123, ["t1a"], None):
        judge = _judge_doc()
        judge["entries"][2]["absence"]["nn_chunk_id"] = value
        _refreeze_entry(judge, 2)
        _refreeze(judge)
        anchor = _anchor_doc()
        anchor["sets"][1]["digest"] = judge["frozen_sha256"]
        with pytest.raises(InvalidRun, match="absence: nn_chunk_id"):
            _load_judge(tmp_path, judge=_dump(judge), anchor=_dump(anchor))


def test_competitor_optional_shape(tmp_path: Path) -> None:
    judge = _judge_doc()
    judge["entries"][0]["competitor"] = {"chunk_id": "j1b", "reason": "near duplicate"}
    _refreeze_entry(judge, 0)
    _refreeze(judge)
    anchor = _anchor_doc()
    anchor["sets"][1]["digest"] = judge["frozen_sha256"]
    loaded = _load_judge(tmp_path, judge=_dump(judge), anchor=_dump(anchor))
    assert loaded.entries[0].competitor == {"chunk_id": "j1b", "reason": "near duplicate"}
    judge = _judge_doc()
    judge["entries"][0]["competitor"] = None
    _refreeze_entry(judge, 0)
    _refreeze(judge)
    anchor = _anchor_doc()
    anchor["sets"][1]["digest"] = judge["frozen_sha256"]
    loaded = _load_judge(tmp_path, judge=_dump(judge), anchor=_dump(anchor))
    assert loaded.entries[0].competitor is None


def test_anchor_digest_mismatch_rejected(tmp_path: Path) -> None:
    anchor = _anchor_doc()
    anchor["sets"][1]["digest"] = "0" * 64
    with pytest.raises(InvalidRun, match="anchor"):
        _load_judge(tmp_path, anchor=_dump(anchor))


def test_anchor_count_mismatch_rejected(tmp_path: Path) -> None:
    anchor = _anchor_doc()
    anchor["sets"][1]["entry_count"] = 3
    with pytest.raises(InvalidRun, match="anchor"):
        _load_judge(tmp_path, anchor=_dump(anchor))


def test_anchor_qid_mismatch_rejected(tmp_path: Path) -> None:
    anchor = _anchor_doc()
    anchor["sets"][1]["qids"] = ["J-1", "J-2", "J-3", "J-9"]
    with pytest.raises(InvalidRun, match="anchor"):
        _load_judge(tmp_path, anchor=_dump(anchor))


def test_anchor_qid_overlap_rejected(tmp_path: Path) -> None:
    anchor = _anchor_doc()
    anchor["sets"][1]["qids"] = ["J-1", "J-2", "J-3", "T-1"]
    with pytest.raises(InvalidRun, match="anchor"):
        _load_judge(tmp_path, anchor=_dump(anchor))


def test_anchor_missing_file_refused(tmp_path: Path) -> None:
    _, judge_path, _ = _fixture(tmp_path)
    with pytest.raises(InvalidRun, match="anchor"):
        load_probe_set(judge_path, expected_phase="judge", anchor=tmp_path / "missing.json")


def test_anchor_schema_rejected(tmp_path: Path) -> None:
    anchor = _anchor_doc()
    anchor["schema"] = "wrong"
    with pytest.raises(InvalidRun, match="anchor"):
        _load_judge(tmp_path, anchor=_dump(anchor))
    anchor = _anchor_doc()
    anchor["sets"][0]["signed"] = False
    with pytest.raises(InvalidRun, match="anchor"):
        _load_judge(tmp_path, anchor=_dump(anchor))
    anchor = _anchor_doc()
    anchor["sets"][0]["qids"] = ["T-1", "T-1", "T-3", "T-4"]
    with pytest.raises(InvalidRun, match="anchor"):
        _load_judge(tmp_path, anchor=_dump(anchor))
    anchor = _anchor_doc()
    anchor["sets"] = [anchor["sets"][0]]
    with pytest.raises(InvalidRun, match="anchor"):
        _load_judge(tmp_path, anchor=_dump(anchor))


def test_loaded_presence_is_authored_flag(tmp_path: Path) -> None:
    judge = _load_judge(tmp_path)
    assert {entry.qid: entry.presence.verified for entry in judge.entries} == {
        qid: _AUTHORED_PRESENCE[qid] for qid in ("J-1", "J-2", "J-3", "J-4")
    }


def test_bucket_honest_empty_wins(tmp_path: Path) -> None:
    report = validate_buckets(_load_judge(tmp_path))
    assert isinstance(report, BucketReport)
    assert report.buckets["J-3"] == "honest_empty"


def test_bucket_self_cue_wins_over_unavailable(tmp_path: Path) -> None:
    report = validate_buckets(_load_judge(tmp_path))
    assert report.buckets["J-2"] == "self_cue"


def test_bucket_unavailable_when_not_verified(tmp_path: Path) -> None:
    report = validate_buckets(_load_judge(tmp_path))
    assert report.buckets["J-4"] == "unavailable"


def test_bucket_primary(tmp_path: Path) -> None:
    report = validate_buckets(_load_judge(tmp_path))
    assert report.buckets["J-1"] == "primary"


def test_bucket_counts_sum_to_entry_count(tmp_path: Path) -> None:
    r = validate_buckets(_load_judge(tmp_path))
    assert (r.primary, r.self_cue, r.honest_empty, r.unavailable, r.entry_count) == (1, 1, 1, 1, 4)
    assert sum((r.primary, r.self_cue, r.honest_empty, r.unavailable)) == r.entry_count


def test_verified_superset_extra_qids_ignored(tmp_path: Path) -> None:
    judge = _load_judge(tmp_path)
    judge_presence = {qid: _AUTHORED_PRESENCE[qid] for qid in ("J-1", "J-2", "J-3", "J-4")}
    vmap = {**judge_presence, "J-1": False, "T-4": True}
    r = validate_buckets(judge, verified=vmap)
    assert r.buckets["J-1"] == "unavailable"
    assert (r.primary, r.self_cue, r.honest_empty, r.unavailable) == (0, 1, 1, 2)
    assert validate_buckets(judge, verified={**judge_presence, "T-1": True}).buckets["J-1"] == "primary"
    r = validate_buckets(judge, verified={**judge_presence, "T-1": True})
    assert (r.primary, r.self_cue, r.honest_empty, r.unavailable) == (1, 1, 1, 1)


def test_verified_missing_qid_or_non_bool_rejected(tmp_path: Path) -> None:
    judge = _load_judge(tmp_path)
    judge_presence = {qid: _AUTHORED_PRESENCE[qid] for qid in ("J-1", "J-2", "J-3", "J-4")}
    missing = dict(judge_presence)
    del missing["J-1"]
    with pytest.raises(InvalidRun):
        validate_buckets(judge, verified=missing)
    with pytest.raises(InvalidRun):
        validate_buckets(judge, verified={**judge_presence, "J-1": 1})


def test_two_partition_map_passed_unchanged(tmp_path: Path) -> None:
    tune = _load_tune(tmp_path)
    judge = _load_judge(tmp_path)
    computed = {qid: _AUTHORED_PRESENCE[qid] for qid in _AUTHORED_PRESENCE}
    rj = validate_buckets(judge, verified=computed)
    assert rj.buckets == {
        "J-1": "primary",
        "J-2": "self_cue",
        "J-3": "honest_empty",
        "J-4": "unavailable",
    }
    assert (rj.primary, rj.self_cue, rj.honest_empty, rj.unavailable) == (1, 1, 1, 1)
    rt = validate_buckets(tune, verified=computed)
    assert rt.buckets == {
        "T-1": "primary",
        "T-2": "self_cue",
        "T-3": "honest_empty",
        "T-4": "unavailable",
    }
    assert (rt.primary, rt.self_cue, rt.honest_empty, rt.unavailable) == (1, 1, 1, 1)


def test_computed_presence_false_moves_primary_to_unavailable(tmp_path: Path) -> None:
    judge = _load_judge(tmp_path)
    computed = {qid: _AUTHORED_PRESENCE[qid] for qid in _AUTHORED_PRESENCE}
    computed["J-1"] = False
    r = validate_buckets(judge, verified=computed)
    assert r.buckets["J-1"] == "unavailable"
    assert (r.primary, r.self_cue, r.honest_empty, r.unavailable) == (0, 1, 1, 2)
