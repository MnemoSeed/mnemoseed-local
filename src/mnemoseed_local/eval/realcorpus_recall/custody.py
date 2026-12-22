"""Custody scanner for probe cues, target identifiers and distinctive n-grams."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from mnemoseed_local.eval.realcorpus_recall import normalize
from mnemoseed_local.eval.realcorpus_recall.manifest import InvalidRun, is_sha256
from mnemoseed_local.eval.realcorpus_recall.probes import ProbeSet

DEFAULT_EXEMPT = ("src/mnemoseed_local/eval", "docs/zh/eval")
_SCAN_ROOTS = ("src/mnemoseed_local", "docs")


@dataclass(frozen=True)
class AllowlistEntry:
    path: str
    needle_sha256: str
    rationale: str
    added_by: str
    date: str


@dataclass(frozen=True)
class CustodyHit:
    path: str
    line: int | None
    kind: str
    needle_sha256: str


@dataclass(frozen=True)
class CustodyReport:
    schema: str = "mnemoseed.custody-report/1"
    files_scanned: int = 0
    hits: tuple[CustodyHit, ...] = ()
    verdict: str = "pass"
    scanned_roots: tuple[str, ...] = ()


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def distinctive_ngrams(
    probe_sets: Iterable[ProbeSet],
    snapshot_df: Mapping[str, int],
    *,
    max_probe_df: int = 2,
    max_corpus_df: int = 3,
) -> frozenset[str]:
    if not _is_int(max_probe_df) or max_probe_df < 0:
        raise InvalidRun("invalid max_probe_df")
    if not _is_int(max_corpus_df) or max_corpus_df < 0:
        raise InvalidRun("invalid max_corpus_df")
    if not isinstance(snapshot_df, Mapping):
        raise InvalidRun("invalid snapshot_df")
    counts: dict[str, int] = {}
    for probe_set in probe_sets:
        for entry in probe_set.entries:
            for ngram in normalize.char_ngrams(entry.cue):
                counts[ngram] = counts.get(ngram, 0) + 1
    result: set[str] = set()
    for ngram, probe_df in counts.items():
        if probe_df > max_probe_df:
            continue
        raw_df = snapshot_df.get(ngram, 0)
        if not _is_int(raw_df) or raw_df < 0:
            raise InvalidRun("invalid snapshot_df value")
        if raw_df <= max_corpus_df:
            result.add(ngram)
    return frozenset(result)


def default_scan_roots(repo_root: Path) -> tuple[Path, ...]:
    root = Path(repo_root)
    if not root.is_dir():
        raise InvalidRun(f"missing custody repo root: {root}")
    roots: list[Path] = []
    for relative in _SCAN_ROOTS:
        path = root / relative
        if not path.is_dir():
            raise InvalidRun(f"missing custody scan root: {path}")
        roots.append(path)
    return tuple(roots)


def _is_generated_bytecode(path: Path) -> bool:
    return path.suffix == ".pyc" and "__pycache__" in path.parts


def _is_exempt(relative: str, exempt: Sequence[str]) -> bool:
    return any(relative == prefix or relative.startswith(prefix + "/") for prefix in exempt)


def _relative_posix(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _validate_allowlist(allowlist: Iterable[AllowlistEntry]) -> set[tuple[str, str]]:
    allowed: set[tuple[str, str]] = set()
    for entry in allowlist:
        if not isinstance(entry, AllowlistEntry):
            raise InvalidRun("invalid allowlist entry")
        fields = (entry.path, entry.needle_sha256, entry.rationale, entry.added_by, entry.date)
        if any(not isinstance(value, str) or not value.strip() for value in fields):
            raise InvalidRun("allowlist entry requires audit fields")
        if not is_sha256(entry.needle_sha256):
            raise InvalidRun("allowlist entry requires a sha256 needle")
        allowed.add((entry.path, entry.needle_sha256))
    return allowed


def _needles(
    probe_sets: Sequence[ProbeSet],
    snapshot_df: Mapping[str, int],
    *,
    max_probe_df: int = 2,
    max_corpus_df: int = 3,
) -> dict[tuple[str, str, str], str]:
    needles: dict[tuple[str, str, str], str] = {}
    for probe_set in probe_sets:
        for entry in probe_set.entries:
            for member in entry.family:
                raw = member.chunk_id
                if raw:
                    needles[("target_id", raw, "raw")] = _sha256_text(raw)
                normalized = normalize.normalize_text(raw)
                if normalized:
                    needles[("target_id", normalized, "text")] = _sha256_text(normalized)
            normalized_cue = normalize.normalize_text(entry.cue)
            if len(normalized_cue) >= 3:
                needles[("cue", normalized_cue, "text")] = _sha256_text(normalized_cue)
    for ngram in distinctive_ngrams(
        probe_sets,
        snapshot_df,
        max_probe_df=max_probe_df,
        max_corpus_df=max_corpus_df,
    ):
        needles[("ngram", ngram, "unspaced")] = _sha256_text(ngram)
    return needles


def _line_for(text: str, needle: str, mode: str) -> int | None:
    for index, line in enumerate(text.splitlines(), start=1):
        if mode == "raw" and needle in line:
            return index
        if mode == "text" and needle in normalize.normalize_text(line):
            return index
        if mode == "unspaced" and needle in normalize.normalize_text(line).replace(" ", ""):
            return index
    return None


def custody_scan(
    roots: Iterable[Path],
    probe_sets: Iterable[ProbeSet],
    *,
    allowlist: Sequence[AllowlistEntry],
    snapshot_df: Mapping[str, int],
    base: Path,
    exempt: Sequence[str] = DEFAULT_EXEMPT,
    max_probe_df: int = 2,
    max_corpus_df: int = 3,
) -> CustodyReport:
    allowed = _validate_allowlist(allowlist)
    probe_list = list(probe_sets)
    needles = _needles(
        probe_list,
        snapshot_df,
        max_probe_df=max_probe_df,
        max_corpus_df=max_corpus_df,
    )
    base_path = Path(base)
    root_list = [Path(root) for root in roots]
    for root in root_list:
        if not root.exists():
            raise InvalidRun(f"missing custody scan root: {root}")

    files: list[Path] = []
    for root in root_list:
        if root.is_file():
            if not _is_generated_bytecode(root):
                files.append(root)
        else:
            files.extend(
                sorted(
                    path for path in root.rglob("*") if path.is_file() and not _is_generated_bytecode(path)
                )
            )

    hits: list[CustodyHit] = []
    seen: set[tuple[str, str, str]] = set()
    files_scanned = 0
    for path in files:
        relative = _relative_posix(path, base_path)
        if _is_exempt(relative, exempt):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise InvalidRun(f"custody file unreadable: {relative}") from exc
        files_scanned += 1
        normalized_text = normalize.normalize_text(text)
        unspaced = normalized_text.replace(" ", "")
        for (kind, needle, mode), sha in sorted(needles.items()):
            if (relative, sha) in allowed:
                continue
            matched = (
                needle in text
                if mode == "raw"
                else needle in unspaced
                if mode == "unspaced"
                else needle in normalized_text
            )
            if not matched:
                continue
            marker = (relative, kind, sha)
            if marker in seen:
                continue
            seen.add(marker)
            hits.append(
                CustodyHit(
                    path=relative,
                    line=_line_for(text, needle, mode),
                    kind=kind,
                    needle_sha256=sha,
                )
            )

    ordered = tuple(sorted(hits, key=lambda hit: (hit.path, hit.line or 0, hit.kind, hit.needle_sha256)))
    scanned = tuple(_relative_posix(root, base_path) for root in root_list)
    return CustodyReport(
        schema="mnemoseed.custody-report/1",
        files_scanned=files_scanned,
        hits=ordered,
        verdict="fail" if ordered else "pass",
        scanned_roots=scanned,
    )
