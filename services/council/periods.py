"""Indian fiscal periods: the financial year runs April to March (FY26 = Apr 2025-Mar 2026)."""

import re
from calendar import monthrange
from datetime import date


def fy_of(d: date) -> int:
    """Indian financial year (April-March) that `d` falls in, as its ending year."""
    return d.year + 1 if d.month > 3 else d.year


def fy_label(period_end: date) -> str:
    return f"FY{fy_of(period_end) % 100:02d}"


def quarter_label(period_end: date) -> str:
    q = (period_end.month - 4) % 12 // 3 + 1
    return f"Q{q}FY{fy_of(period_end) % 100:02d}"


def month_end(year: int, month: int) -> date:
    return date(year, month, monthrange(year, month)[1])


def parse_period(label: str) -> tuple[str, list[date]] | None:
    """('FY'|'Q'|'H', quarter ends covered) for labels like FY26, FY2025-26, Q2FY26, H1 FY26."""
    s = re.sub(r"[\s']", "", label.upper())
    m = re.fullmatch(r"(?:(Q|H)([1-4])|([1-4])(Q|H))?FY(\d{2}|\d{4})(?:[-/](\d{2}|\d{4}))?", s)
    if not m:
        return None
    kind = m.group(1) or m.group(4)
    num = int(m.group(2) or m.group(3) or 0)
    first, second = m.group(5), m.group(6)
    year = int(second or first)
    if second and len(second) == 2:  # FY2025-26: the year ends in 2026
        year = int(first[:2] + second) if len(first) == 4 else 2000 + int(second)
    elif year < 100:
        year += 2000
    ends = [
        month_end(year - 1, 6),
        month_end(year - 1, 9),
        month_end(year - 1, 12),
        month_end(year, 3),
    ]
    if kind is None:
        return "FY", ends
    if kind == "Q":
        return "Q", [ends[num - 1]]
    if num not in (1, 2):
        return None
    return "H", ends[(num - 1) * 2 : num * 2]


def next_quarter_end(d: date) -> date:
    """The quarter end after quarter end `d`."""
    month = d.month + 3
    year = d.year + (month > 12)
    return month_end(year, (month - 1) % 12 + 1)
