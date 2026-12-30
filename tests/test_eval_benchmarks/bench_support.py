from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from mnemoseed_local.eval.realcorpus_recall.neutral import MODEL_FILE_NAMES
from mnemoseed_local.storage.ports import Capability, DriverInfo, EmbeddingResult, SparseVector
from mnemoseed_local.storage.registry import EMBED_DRIVERS


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def leave_item_journal_lines(out: Path) -> list[dict[str, Any]]:
    lines = [line for line in read_jsonl(out) if line.get("record") == "item"]
    out.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return lines


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class FakeEmbedder:
    info = DriverInfo(name="fake_embedder", capabilities=frozenset(), description="deterministic fixture")
    dimension = 4
    max_length = 64

    def __init__(
        self,
        vectors: dict[str, Sequence[float]] | None = None,
        *,
        sparse: bool = False,
        fail_on: str | None = None,
        strict_vectors: bool = False,
    ) -> None:
        self.vectors = {key: [float(value) for value in value] for key, value in (vectors or {}).items()}
        self.sparse = sparse
        self.fail_on = fail_on
        self.strict_vectors = strict_vectors
        self.calls: list[list[str]] = []

    def capabilities(self) -> frozenset[Any]:
        return frozenset()

    def embed(self, text: str) -> EmbeddingResult:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: Sequence[str]) -> list[EmbeddingResult]:
        batch = list(texts)
        self.calls.append(batch)
        if self.fail_on is not None and any(self.fail_on in text for text in batch):
            raise RuntimeError(f"fake embedder failure: {self.fail_on}")
        return [self._result(text) for text in batch]

    def texts_seen(self) -> list[str]:
        return [text for batch in self.calls for text in batch]

    def _vector(self, text: str) -> list[float]:
        if text in self.vectors:
            return self.vectors[text]
        if self.strict_vectors:
            raise KeyError(text)
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [round(digest[index] / 255.0, 6) for index in range(4)]

    def _result(self, text: str) -> EmbeddingResult:
        dense = self._vector(text)
        if not self.sparse:
            return EmbeddingResult(dense=dense)
        return EmbeddingResult(
            dense=dense,
            sparse=SparseVector(indices=(1, 3), values=(0.25, 0.75)),
        )


def make_provider(
    embedder: Any,
    *,
    driver: str = "fake_embedder",
    pooling: str = "mean",
    dtype: str = "float32",
    tokenizer_identity: str = "fake-tokenizer-v1",
    truncation: bool = False,
    max_length: int = 64,
    task_prefix: str = "",
) -> Any:
    from mnemoseed_local.eval.benchmarks.models import EmbedderIdentity

    def provider(home: Any) -> tuple[Any, Any]:
        identity = EmbedderIdentity(
            embedder_model_version=f"{driver}@{home.seed.model_tree_sha256[:16]}",
            driver=driver,
            pooling=pooling,
            dtype=dtype,
            tokenizer_identity=tokenizer_identity,
            truncation=truncation,
            max_length=max_length,
            task_prefix=task_prefix,
        )
        return embedder, identity

    return provider


def write_model_cache(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for index, filename in enumerate(MODEL_FILE_NAMES):
        (root / filename).write_bytes(f"model-bytes-{index}-".encode("ascii") * 8)
    return root


def make_entry(
    qid: str,
    question: str,
    sessions: list[tuple[str, list[tuple[str, str]]]],
    answer_session_ids: Sequence[str],
    *,
    question_type: str = "single-session-user",
    question_date: str = "2023/05/20 (Sat) 02:21",
    dates: Sequence[str | None] | None = None,
) -> dict[str, Any]:
    return {
        "question_id": qid,
        "question_type": question_type,
        "question": question,
        "answer": "synthetic answer",
        "answer_session_ids": list(answer_session_ids),
        "question_date": question_date,
        "haystack_sessions": [
            [{"role": role, "content": content} for role, content in turns] for _, turns in sessions
        ],
        "haystack_session_ids": [session_id for session_id, _ in sessions],
        "haystack_dates": (list(dates) if dates is not None else ["2023/05/10 (Wed) 10:00"] * len(sessions)),
    }


DEFAULT_SPLIT: dict[str, Any] = {
    "dev": ["cc06de0d", "f9e8c073"],
    "held_out": ["d6233ab6", "gpt4_15e38248"],
    "seed": 42,
    "dev_size": 2,
}


def write_manifest(
    root: Path,
    *,
    dataset_id: str = "longmemeval",
    dataset_bytes: bytes | None = None,
    entries: list[dict[str, Any]] | None = None,
    split: dict[str, Any] | None = None,
    pinned: bool = True,
    revision: str = "rev-test",
    license_name: str = "MIT",
    access_date: str = "2026-12-26",
    split_source: str = "synthetic unit fixture",
    manifest_name: str = "datasets.lock.json",
    split_name: str | None = None,
    extra_entry: dict[str, Any] | None = None,
) -> SimpleNamespace:
    root.mkdir(parents=True, exist_ok=True)
    dataset_path = root / f"{dataset_id}.json"
    if entries is not None:
        data = json.dumps(entries, ensure_ascii=False).encode("utf-8")
    else:
        data = dataset_bytes if dataset_bytes is not None else b"[]"
    dataset_path.write_bytes(data)
    split_doc = dict(DEFAULT_SPLIT if split is None else split)
    relative = Path("splits") / (split_name or f"{dataset_id}-split.json")
    split_path = root / relative
    split_path.parent.mkdir(parents=True, exist_ok=True)
    split_text = json.dumps(split_doc, ensure_ascii=False)
    split_path.write_text(split_text, encoding="utf-8")
    entry: dict[str, Any] = {
        "id": dataset_id,
        "url": "https://example.invalid/dataset",
        "repo": "example/dataset",
        "file": dataset_path.name,
        "revision": revision if pinned else None,
        "bytes": len(data) if pinned else None,
        "sha256": sha256_bytes(data) if pinned else None,
        "license": license_name if pinned else None,
        "access_date": access_date if pinned else None,
        "pinned": pinned,
        "split_file": relative.as_posix(),
        "split_sha256": sha256_bytes(split_text.encode("utf-8")),
        "split_source": split_source,
    }
    datasets = [entry]
    if extra_entry is not None:
        datasets.append(extra_entry)
    manifest = {"schema": "mnemoseed.bench-datasets/1", "datasets": datasets}
    manifest_path = root / manifest_name
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return SimpleNamespace(
        root=root,
        manifest_path=manifest_path,
        dataset_path=dataset_path,
        split_path=split_path,
        entry=entry,
        data=data,
    )


def e2e_vectors() -> dict[str, list[float]]:
    return {
        "where is alpha": [1.0, 0.0, 0.0],
        "alpha is here": [1.0, 0.0, 0.0],
        "beta stuff": [0.0, 1.0, 0.0],
        "where is gamma": [1.0, 0.0, 0.0],
        "gamma noise one": [1.0, 0.0, 0.0],
        "gamma noise two": [0.9, 0.1, 0.0],
        "gamma answer": [0.5, 0.5, 0.0],
        "gamma noise four": [0.0, 1.0, 0.0],
        "gamma noise five": [0.0, 0.0, 1.0],
        "where is delta": [1.0, 0.0],
        "delta noise one": [1.0, 0.0],
        "delta noise two": [0.9, 0.1],
        "delta noise three": [0.8, 0.2],
        "delta noise four": [0.7, 0.3],
        "delta noise five": [0.6, 0.4],
        "delta answer": [0.1, 0.9],
        "what is abs": [1.0, 0.0, 0.0],
        "abs answer": [1.0, 0.0, 0.0],
        "abs noise": [0.0, 1.0, 0.0],
    }


def e2e_entries() -> list[dict[str, Any]]:
    return [
        make_entry(
            "cc06de0d",
            "where is alpha",
            [
                ("s1", [("user", "alpha is here")]),
                ("s2", [("user", "beta stuff")]),
                ("s3", [("assistant", "assistant only turn")]),
            ],
            ["s1"],
            question_type="single-session-user",
        ),
        make_entry(
            "f9e8c073",
            "where is gamma",
            [
                ("g1", [("user", "gamma noise one")]),
                ("g2", [("user", "gamma noise two")]),
                ("g3", [("user", "gamma answer")]),
                ("g4", [("user", "gamma noise four")]),
                ("g5", [("user", "gamma noise five")]),
            ],
            ["g3"],
            question_type="multi-session",
        ),
        make_entry(
            "b320f3f8",
            "where is delta",
            [
                ("d1", [("user", "delta noise one")]),
                ("d2", [("user", "delta noise two")]),
                ("d3", [("user", "delta noise three")]),
                ("d4", [("user", "delta noise four")]),
                ("d5", [("user", "delta noise five")]),
                ("d6", [("user", "delta answer")]),
            ],
            ["d6"],
            question_type="temporal-reasoning",
        ),
        make_entry(
            "6456829e_abs",
            "what is abs",
            [
                ("a1", [("user", "abs answer")]),
                ("a2", [("user", "abs noise")]),
            ],
            ["a1"],
            question_type="single-session-preference",
        ),
    ]


def run_fake(
    tmp_path: Path,
    *,
    entries: list[dict[str, Any]] | None = None,
    vectors: dict[str, list[float]] | None = None,
    split_doc: dict[str, Any] | None = None,
    embedder: Any = None,
    **overrides: Any,
) -> SimpleNamespace:
    from mnemoseed_local.eval.benchmarks import runner

    model_cache = overrides.pop("model_cache_dir", write_model_cache(tmp_path / "model-cache"))
    fixture = write_manifest(
        overrides.pop("workspace", tmp_path / "workspace"),
        entries=e2e_entries() if entries is None else entries,
        split=e2e_split() if split_doc is None else split_doc,
    )
    used_embedder = embedder or FakeEmbedder(vectors or e2e_vectors(), strict_vectors=True)
    provider = overrides.pop("embedder_provider", make_provider(used_embedder))
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=overrides.pop("out_path", tmp_path / "out.jsonl"),
        manifest_path=fixture.manifest_path,
        temp_root=overrides.pop("temp_root", tmp_path / "temp"),
        model_cache_dir=model_cache,
        cache_dir=overrides.pop("cache_dir", tmp_path / "cache"),
        **overrides,
    )
    result = runner.run_retrieval(request, embedder_provider=provider)
    return SimpleNamespace(
        result=result,
        out=request.out_path,
        fixture=fixture,
        embedder=used_embedder,
        request=request,
        model_cache=model_cache,
    )


def e2e_split() -> dict[str, Any]:
    return {
        "dev": ["cc06de0d", "f9e8c073"],
        "held_out": ["d6233ab6", "gpt4_15e38248"],
        "seed": 42,
        "dev_size": 2,
    }


# ------------------------------------------------------- product arm fixtures

PRODUCT_EMBEDDER_NAME = "bench_fake_product_embedder"


class _ProductFixtureState:
    def __init__(self) -> None:
        self.vectors: dict[str, list[float]] = {}
        self.dimension = 8
        self.fail_on: str | None = None
        self.calls: list[str] = []

    def reset(
        self,
        vectors: dict[str, list[float]],
        *,
        dimension: int = 8,
        fail_on: str | None = None,
    ) -> None:
        self.vectors = {key: [float(value) for value in values] for key, values in vectors.items()}
        self.dimension = dimension
        self.fail_on = fail_on
        self.calls = []


PRODUCT_STATE = _ProductFixtureState()


class FakeProductEmbedder:
    info = DriverInfo(
        name=PRODUCT_EMBEDDER_NAME,
        capabilities=frozenset({Capability.EMBED_LOCAL_INFERENCE, Capability.EMBED_BATCH}),
        description="deterministic product-arm fixture",
    )

    def __init__(self, dimension: int | None = None, **kwargs: Any) -> None:
        self.dimension = int(dimension if dimension is not None else PRODUCT_STATE.dimension)
        self.params = dict(kwargs)

    def capabilities(self) -> frozenset[Capability]:
        return self.info.capabilities

    def embed(self, text: str) -> EmbeddingResult:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: Sequence[str]) -> list[EmbeddingResult]:
        batch = list(texts)
        for text in batch:
            PRODUCT_STATE.calls.append(text)
        if PRODUCT_STATE.fail_on is not None and any(PRODUCT_STATE.fail_on in text for text in batch):
            raise RuntimeError(f"fixture embedder failure: {PRODUCT_STATE.fail_on}")
        return [EmbeddingResult(dense=self._vector(text)) for text in batch]

    def _vector(self, text: str) -> list[float]:
        known = PRODUCT_STATE.vectors.get(text)
        if known is not None:
            return list(known)
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        values = [
            (digest[index % len(digest)] / 255.0) * 2.0 - 1.0 for index in range(PRODUCT_STATE.dimension)
        ]
        norm = sum(value * value for value in values) ** 0.5 or 1.0
        return [value / norm for value in values]


def ensure_product_fake_registered() -> None:
    if not EMBED_DRIVERS.contains(PRODUCT_EMBEDDER_NAME):
        EMBED_DRIVERS.add(FakeProductEmbedder)


def release_product_fake() -> None:
    EMBED_DRIVERS.discard(PRODUCT_EMBEDDER_NAME)


def product_embed_override(
    vectors: dict[str, list[float]] | None = None,
    *,
    dimension: int = 8,
    identity_suffix: str = "fixture",
    fail_on: str | None = None,
) -> Any:
    from mnemoseed_local.eval.benchmarks.models import EmbedderIdentity
    from mnemoseed_local.eval.benchmarks.product_arm import EmbedOverride

    ensure_product_fake_registered()
    PRODUCT_STATE.reset(
        vectors if vectors is not None else r2_vectors(),
        dimension=dimension,
        fail_on=fail_on,
    )
    identity = EmbedderIdentity(
        embedder_model_version=f"{PRODUCT_EMBEDDER_NAME}@{identity_suffix}",
        driver=PRODUCT_EMBEDDER_NAME,
        pooling="mean",
        dtype="float32",
        tokenizer_identity="fixture-tokenizer",
        truncation=False,
        max_length=64,
    )
    return EmbedOverride(
        section=f'driver = "{PRODUCT_EMBEDDER_NAME}"\ndimension = {dimension}\n',
        identity=identity,
        vector_dimensions=dimension,
    )


def r2_entries() -> list[dict[str, Any]]:
    return [
        make_entry(
            "cc06de0d",
            "where is alpha",
            [
                ("s1", [("user", "alpha answer"), ("assistant", "alpha noted")]),
                ("s2", [("user", "beta noise")]),
                ("s3", [("assistant", "assistant only noise")]),
            ],
            ["s1"],
            question_type="single-session-user",
            question_date="2023/05/20 (Sat) 02:21",
            dates=[
                "2023/05/10 (Wed) 10:00",
                "2023/05/11 (Thu) 11:00",
                "2023/05/12 (Fri) 12:00",
            ],
        ),
        make_entry(
            "f9e8c073",
            "where is gamma",
            [
                ("g1", [("user", "gamma top noise")]),
                ("g2", [("user", "gamma mid noise")]),
                ("g3", [("user", "gamma answer")]),
                ("g4", [("user", "gamma floor noise")]),
            ],
            ["g3"],
            question_type="multi-session",
            question_date="2023/05/21 (Sun) 03:00",
            dates=[
                "2023/05/13 (Sat) 10:00",
                "2023/05/14 (Sun) 10:00",
                "2023/05/15 (Mon) 10:00",
                "2023/05/16 (Tue) 10:00",
            ],
        ),
        make_entry(
            "b320f3f8",
            "where is delta",
            [("d1", [("user", "delta answer")])],
            ["d1"],
            question_type="temporal-reasoning",
        ),
        make_entry(
            "6456829e_abs",
            "what is abs",
            [("a1", [("user", "abs answer")])],
            ["a1"],
            question_type="single-session-preference",
        ),
    ]


def r2_split() -> dict[str, Any]:
    return {
        "dev": ["cc06de0d", "f9e8c073"],
        "held_out": ["b320f3f8", "6456829e_abs"],
        "seed": 42,
        "dev_size": 2,
    }


def r2_vectors() -> dict[str, list[float]]:
    return {
        "where is alpha": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: alpha answer\nassistant: alpha noted": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: beta noise": [0.2, 0.9797958971, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "assistant: assistant only noise": [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "where is gamma": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: gamma top noise": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: gamma answer": [0.8, 0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: gamma mid noise": [0.6, 0.0, 0.8, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: gamma floor noise": [0.3, 0.0, 0.0, 0.9539392014, 0.0, 0.0, 0.0, 0.0],
        "where is delta": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: delta answer": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "what is abs": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: abs answer": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    }


# ---------------------------------------------------------------- locomo fixtures


def make_locomo_qa(
    question: str,
    evidence: Sequence[str] | None,
    *,
    category: int = 1,
    answer: str = "synthetic answer",
) -> dict[str, Any]:
    item: dict[str, Any] = {"question": question, "answer": answer, "category": category}
    if evidence is not None:
        item["evidence"] = list(evidence)
    return item


def make_locomo_sample(
    sample_id: str,
    sessions: Sequence[tuple[str, Sequence[tuple[str, str, str]]]],
    qa: Sequence[dict[str, Any]],
    *,
    speaker_a: str = "Alice",
    speaker_b: str = "Bob",
) -> dict[str, Any]:
    conversation: dict[str, Any] = {"speaker_a": speaker_a, "speaker_b": speaker_b}
    for index, (date_time, dialogs) in enumerate(sessions, start=1):
        conversation[f"session_{index}"] = [
            {"speaker": speaker, "dia_id": dia_id, "text": text} for speaker, dia_id, text in dialogs
        ]
        conversation[f"session_{index}_date_time"] = date_time
    return {"sample_id": sample_id, "conversation": conversation, "qa": list(qa)}


def locomo_r1_sample() -> dict[str, Any]:
    sessions = [
        (
            "1:56 pm on 8 May, 2023",
            [
                ("Alice", "D1:1", "alpha session line"),
                ("Bob", "D1:2", "beta reply"),
            ],
        ),
        (
            "10:00 am on 9 May, 2023",
            [
                ("Alice", "D2:1", "gamma session line"),
                ("Bob", "D2:2", "delta reply"),
            ],
        ),
        (
            "11:00 am on 10 May, 2023",
            [("Alice", "D3:1", "epsilon session line")],
        ),
    ]
    qa = [
        make_locomo_qa("find alpha", ["D1:1"], category=1),
        make_locomo_qa("find gamma and epsilon", ["D2:1", "D9:1"], category=4),
        make_locomo_qa("no evidence question", [], category=3),
        make_locomo_qa("compound evidence", ["D1:1; D2:1"], category=2),
    ]
    return make_locomo_sample("conv-t1", sessions, qa)


def locomo_r1_vectors() -> dict[str, list[float]]:
    return {
        "find alpha": [1.0, 0.0, 0.0],
        "find gamma and epsilon": [0.0, 1.0, 1.0],
        "no evidence question": [0.2, 0.3, 0.9],
        "compound evidence": [0.0, 0.0, 1.0],
        'Alice said, "alpha session line"\nBob said, "beta reply"': [1.0, 0.0, 0.0],
        'Alice said, "gamma session line"\nBob said, "delta reply"': [0.0, 1.0, 0.0],
        'Alice said, "epsilon session line"': [0.0, 0.0, 1.0],
        'Alice said, "alpha session line"': [1.0, 0.0, 0.0],
        'Bob said, "beta reply"': [0.9, 0.1, 0.0],
        'Alice said, "gamma session line"': [0.0, 1.0, 0.0],
        'Bob said, "delta reply"': [0.8, 0.2, 0.0],
    }


def locomo_r1_split() -> dict[str, Any]:
    return {
        "dev": ["conv-t1:q0", "conv-t1:q1", "conv-t1:q2", "conv-t1:q3"],
        "held_out": ["conv-t2:q0"],
        "seed": 0,
        "dev_size": 4,
    }


def run_locomo_r1_fake(tmp_path: Path, **overrides: Any) -> SimpleNamespace:
    from mnemoseed_local.eval.benchmarks import locomo_runner, runner

    model_cache = overrides.pop("model_cache_dir", write_model_cache(tmp_path / "model-cache"))
    samples = overrides.pop("samples", None) or [locomo_r1_sample()]
    fixture = write_manifest(
        overrides.pop("workspace", tmp_path / "workspace"),
        dataset_id="locomo",
        entries=samples,
        split=overrides.pop("split_doc", None) or locomo_r1_split(),
    )
    embedder = overrides.pop("embedder", None) or FakeEmbedder(
        overrides.pop("vectors", None) or locomo_r1_vectors(), strict_vectors=True
    )
    provider = overrides.pop("embedder_provider", make_provider(embedder))
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=overrides.pop("out_path", tmp_path / "out.jsonl"),
        manifest_path=fixture.manifest_path,
        temp_root=overrides.pop("temp_root", tmp_path / "temp"),
        model_cache_dir=model_cache,
        cache_dir=overrides.pop("cache_dir", tmp_path / "cache"),
        benchmark="locomo",
        **overrides,
    )
    result = locomo_runner.run_locomo_retrieval(request, embedder_provider=provider)
    return SimpleNamespace(
        result=result,
        out=request.out_path,
        fixture=fixture,
        embedder=embedder,
        request=request,
        model_cache=model_cache,
    )


def locomo_product_sample() -> dict[str, Any]:
    sessions = [
        (
            "1:56 pm on 8 May, 2023",
            [
                ("Alice", "D1:1", "alpha evidence"),
                ("Bob", "D1:2", "alpha support"),
            ],
        ),
        ("10:00 am on 9 May, 2023", [("Alice", "D2:1", "beta noise")]),
        ("11:00 am on 10 May, 2023", [("Alice", "D3:1", "gamma noise")]),
        ("12:00 pm on 11 May, 2023", [("Alice", "D4:1", "delta floor")]),
    ]
    qa = [
        make_locomo_qa("where is alpha", ["D1:1"], category=1),
        make_locomo_qa("where is beta", ["D2:1"], category=2),
        make_locomo_qa("empty evidence question", None, category=3),
        make_locomo_qa("missing evidence question", ["D9:1"], category=4),
    ]
    return make_locomo_sample("conv-p1", sessions, qa)


def locomo_product_vectors() -> dict[str, list[float]]:
    return {
        "where is alpha": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "where is beta": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "empty evidence question": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "missing evidence question": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: Alice: alpha evidence\nassistant: Bob: alpha support": [
            1.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
        ],
        "user: Alice: beta noise": [0.7, 0.7141428429, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: Alice: gamma noise": [0.5, 0.0, 0.8660254038, 0.0, 0.0, 0.0, 0.0, 0.0],
        "user: Alice: delta floor": [0.4, 0.0, 0.0, 0.9165151390, 0.0, 0.0, 0.0, 0.0],
    }


def locomo_product_split() -> dict[str, Any]:
    return {
        "dev": ["conv-p1:q0", "conv-p1:q1", "conv-p1:q2", "conv-p1:q3"],
        "held_out": ["conv-p2:q0"],
        "seed": 0,
        "dev_size": 4,
    }


def run_locomo_product_fake(tmp_path: Path, **overrides: Any) -> SimpleNamespace:
    from mnemoseed_local.eval.benchmarks import locomo_product, runner

    model_cache = overrides.pop("model_cache_dir", write_model_cache(tmp_path / "model-cache"))
    samples = overrides.pop("samples", None) or [locomo_product_sample()]
    fixture = write_manifest(
        overrides.pop("workspace", tmp_path / "workspace"),
        dataset_id="locomo",
        entries=samples,
        split=overrides.pop("split_doc", None) or locomo_product_split(),
    )
    override = overrides.pop("embed_override", None) or product_embed_override(
        overrides.pop("vectors", None) or locomo_product_vectors()
    )
    overrides.setdefault("arm", "r2-default")
    overrides.setdefault("benchmark", "locomo")
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=overrides.pop("out_path", tmp_path / "out.jsonl"),
        manifest_path=fixture.manifest_path,
        temp_root=overrides.pop("temp_root", tmp_path / "temp"),
        model_cache_dir=model_cache,
        **overrides,
    )
    result = locomo_product.run_locomo_product(request, embed_override=override)
    return SimpleNamespace(
        result=result,
        out=request.out_path,
        fixture=fixture,
        request=request,
        model_cache=model_cache,
        override=override,
    )


def locomo_matched_k_sample() -> dict[str, Any]:
    sessions: list[tuple[str, list[tuple[str, str, str]]]] = []
    for index in range(12):
        text = f"item {index}"
        sessions.append(
            ("10:00 am on 9 May, 2023", [("Alice", f"D{index + 1}:1", text)]),
        )
    qa = [make_locomo_qa("find the item", ["D10:1"], category=1)]
    return make_locomo_sample("conv-mk", sessions, qa)


def locomo_matched_k_vectors() -> dict[str, list[float]]:
    sims = [round(0.80 - 0.03 * index, 2) for index in range(12)]
    vectors: dict[str, list[float]] = {"find the item": [1.0, *([0.0] * 12)]}
    for index, sim in enumerate(sims):
        vector = [0.0] * 13
        vector[0] = sim
        vector[index + 1] = math.sqrt(1.0 - sim * sim)
        vectors[f"user: Alice: item {index}"] = vector
    return vectors


def run_product_fake(tmp_path: Path, **overrides: Any) -> SimpleNamespace:
    from mnemoseed_local.eval.benchmarks import product_arm, runner

    model_cache = overrides.pop("model_cache_dir", write_model_cache(tmp_path / "model-cache"))
    fixture = write_manifest(
        overrides.pop("workspace", tmp_path / "workspace"),
        entries=overrides.pop("entries", None) or r2_entries(),
        split=overrides.pop("split_doc", None) or r2_split(),
    )
    override = overrides.pop("embed_override", None) or product_embed_override(
        overrides.pop("vectors", None) or r2_vectors()
    )
    overrides.setdefault("arm", "r2-default")
    request = runner.RunRequest(
        dataset_path=fixture.dataset_path,
        out_path=overrides.pop("out_path", tmp_path / "out.jsonl"),
        manifest_path=fixture.manifest_path,
        temp_root=overrides.pop("temp_root", tmp_path / "temp"),
        model_cache_dir=model_cache,
        **overrides,
    )
    result = product_arm.run_product(request, embed_override=override)
    return SimpleNamespace(
        result=result,
        out=request.out_path,
        fixture=fixture,
        request=request,
        model_cache=model_cache,
        override=override,
    )
