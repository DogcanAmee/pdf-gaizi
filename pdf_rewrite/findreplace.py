"""Find & replace: every occurrence of a word, each one an ordinary replacement.

A hit is an occurrence inside one run (one table cell / line piece). Replacing
it means editing that run to its text with the occurrence swapped, through the
same engine as a hand edit: character-level diff (untouched characters keep
their exact positions), exact fonts only, available width. So
every hit is checked on its own, and one that does not fit or needs a missing
font is reported, not applied, while the others go ahead.

Text split across runs (a word broken over two cells or lines) is not found.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .engine import Run


@dataclass
class Hit:
    page: int
    bbox: tuple[float, float, float, float]     # the run's: its identity, as in /runs
    start: int                                  # offsets into the run's text
    end: int
    run: Run = field(repr=False, compare=False)

    def rect(self) -> tuple[float, float, float, float]:
        """The matched characters' box (for highlighting), from rawdict char bboxes."""
        boxes = [b for sp in self.run.spans for _, _, b in sp.chars][self.start:self.end]
        return (min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes))


def pattern(query: str, ignore_case: bool = False) -> re.Pattern:
    return re.compile(re.escape(query), re.IGNORECASE if ignore_case else 0)


def find(runs: list[Run], query: str, ignore_case: bool = False) -> list[Hit]:
    """Non-overlapping occurrences, in reading order of the runs."""
    if not query:
        return []
    pat = pattern(query, ignore_case)
    return [Hit(r.page, r.bbox, m.start(), m.end(), r)
            for r in runs for m in pat.finditer(r.text)]


def replaced(text: str, spans: list[tuple[int, int]], replacement: str) -> str:
    """text with each (start, end) swapped for replacement. Spans must not overlap."""
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def matches(text: str, start: int, end: int, query: str, ignore_case: bool = False) -> bool:
    """The run still has the query at [start, end) (it may have been edited since /find)."""
    return pattern(query, ignore_case).fullmatch(text[start:end]) is not None


def context(text: str, start: int, end: int, n: int = 10) -> tuple[str, str, str]:
    before = text[max(0, start - n):start]
    after = text[end:end + n]
    return (("…" if start > n else "") + before, text[start:end],
            after + ("…" if len(text) - end > n else ""))
