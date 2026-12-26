from __future__ import annotations

from collections.abc import Iterator

import pytest
from bench_support import release_product_fake


@pytest.fixture(autouse=True)
def _release_fake_product_embedder() -> Iterator[None]:
    yield
    release_product_fake()
