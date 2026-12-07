"""Timestamped JSON + Markdown artifacts under the eval report directory.

The eval records this repository keeps (``eval/<UTC-stamp>-<name>.json`` and its
Markdown summary) share one naming and one write discipline; the renderer stays
with the harness that knows what its numbers mean.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

__all__ = ["write_record"]


def write_record(record: Mapping[str, Any], out_dir: Path, *, name: str, markdown: str) -> tuple[Path, Path]:
    """Write ``record`` as timestamped JSON and its Markdown summary."""
    out_dir.mkdir(parents=True, exist_ok=True)
    base = f"{record['generated_at']}-{name}"
    json_path = out_dir / f"{base}.json"
    markdown_path = out_dir / f"{base}.md"
    json_path.write_text(json.dumps(dict(record), ensure_ascii=False, indent=2), encoding="utf-8")
    markdown_path.write_text(markdown, encoding="utf-8")
    return json_path, markdown_path
