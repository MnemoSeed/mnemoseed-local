"""Tombstone counts rendered with the scope they were counted in."""

__all__ = ["format_tombstones"]

Count = int | None
Figure = Count | tuple[Count, Count]


def _count_text(value: Count) -> str:
    """A count with thousands separators, or ``unknown`` when nobody read it."""
    return "unknown" if value is None else f"{int(value):,}"


def _figure_text(value: Figure) -> str:
    """One figure, or a ``before -> after`` pair of them."""
    if isinstance(value, tuple):
        return " -> ".join(_count_text(part) for part in value)
    return _count_text(value)


def _known(value: Figure) -> bool:
    """Whether every part of the figure was read."""
    return None not in value if isinstance(value, tuple) else value is not None


def format_tombstones(served: Figure, all_files: Figure, *, noun: str = "") -> str:
    """The served scope's figure, with the all-files figure beside it when it differs."""
    scope = f" {noun}" if noun else ""
    text = f"{_figure_text(served)}{scope} in served fragments"
    if all_files != served and _known(all_files):
        text += f" ({_figure_text(all_files)} in all deletion files on disk)"
    return text
