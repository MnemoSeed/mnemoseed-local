"""Benchmark harness error types."""

from __future__ import annotations


class BenchmarkError(Exception):
    """Base failure for a benchmark run that cannot proceed."""


class DatasetError(BenchmarkError):
    """Malformed or unusable dataset manifest, split, or payload."""


class DatasetRefused(DatasetError):
    """The manifest entry is not pinned, so the dataset cannot be used."""


class DatasetVerificationError(DatasetError):
    """The dataset bytes do not match the pinned manifest entry."""


class IsolationError(BenchmarkError):
    """A benchmark path violates the isolated temp-home boundary."""


class ModelCacheError(IsolationError):
    """The explicit local model cache is missing a required file."""


class CacheError(BenchmarkError):
    """The evaluation embedding cache record is malformed."""


class ResultSchemaError(BenchmarkError):
    """A benchmark result document violates the result schema."""


class UnsupportedBenchmarkError(BenchmarkError):
    """The requested benchmark, mode, or arm is not implemented here."""
