"""R25 exit: an eval rig declares a decay weight in ONE store only.

The rigs used to write the declared weight into the vector column as well as the
score store, because the storage-side floor still read that column. That double
write is gone with the floor: a second copy would keep a frozen weight alive and
let a healthy candidate pool hide a stale storage filter.
"""

from __future__ import annotations

from pathlib import Path

_EVAL_ROOT = Path(__file__).resolve().parents[1] / "src" / "mnemoseed_local" / "eval"


def _offending_lines() -> list[str]:
    found: list[str] = []
    for path in sorted(_EVAL_ROOT.rglob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "update_weights(" in line:
                found.append(f"{path.relative_to(_EVAL_ROOT)}:{number}: {line.strip()}")
    return found


def test_no_eval_rig_writes_chunk_weights_to_the_vector_table() -> None:
    assert _offending_lines() == []


def test_the_recall_rig_declares_its_weights_on_the_score_store() -> None:
    source = (_EVAL_ROOT / "recall_harness.py").read_text(encoding="utf-8")

    assert "ScoreUpdate.from_weight_update" in source
    assert "stores.scores.apply" in source
