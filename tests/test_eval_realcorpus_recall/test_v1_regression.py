"""The frozen v1 query set and the shared digest helper stay compatible."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

from mnemoseed_local.eval.realcorpus_recall import inputs, probes
from mnemoseed_local.eval.realcorpus_recall.cli import DEFAULT_QUERIES_PATH
from mnemoseed_local.eval.realcorpus_recall.inputs import load_queries


def test_v1_loads_unchanged() -> None:
    qs = load_queries(DEFAULT_QUERIES_PATH)
    assert len(qs) == 4
    document = json.loads(Path(DEFAULT_QUERIES_PATH).read_text(encoding="utf-8"))
    assert (
        inputs._frozen_digest(document) == "a43e94cb3460aa41fc0084297b8e683d08b4a3895176c410d001e67597028172"
    )
    assert {q.qid: q.frozen_sha256 for q in qs}[
        "Q-001"
    ] == "1ba4388393970416c72d78ccf6a9f686e46292d5c0eecf31818a74a2459fe7f7"
    assert "realcorpus_recall.inputs" not in inspect.getsource(probes)
