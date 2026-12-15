"""Code checks on every guidance row (SPEC section 6; Phase 1b).

A row is QUOTE_VERIFIED only if (1) its quote appears verbatim in the stored
PDF text and (2) its stated target number(s) appear in that quote. Matching
ignores case, whitespace and line breaks, and treats typographic quotes and
dashes as plain ones, because PDF text breaks lines and words unpredictably.
Rows that fail stay EXTRACTED with a flag saying why.
"""

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

# Typographic quotes, dashes, minus and no-break space -> ASCII (by code point).
_TRANSLATE = str.maketrans(
    {
        0x2018: "'",
        0x2019: "'",
        0x201C: '"',
        0x201D: '"',
        0x2013: "-",
        0x2014: "-",
        0x2212: "-",
        0x00A0: " ",
    }
)
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")

# Stated unit -> (canonical unit, multiplier)
_CANONICAL: dict[str, tuple[str, Decimal]] = {
    "percent": ("percent", Decimal(1)),
    "inr_crore": ("paise", Decimal(10_000_000) * 100),
    "inr_lakh": ("paise", Decimal(100_000) * 100),
    "inr": ("paise", Decimal(100)),
    "times": ("ratio", Decimal(1)),
}


def canonical(value: Decimal, unit_stated: str) -> tuple[Decimal, str]:
    """A stated value in canonical units: percent, paise or ratio."""
    unit, factor = _CANONICAL[unit_stated]
    return value * factor, unit


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_TRANSLATE).lower()
    return re.sub(r"\s+", "", text)


# A number, an optional range end, and the unit word that follows. Numbers that
# are part of a label (FY27, Q3, H1) are skipped by the look-behind.
_QUANTITY = re.compile(
    r"(?P<pre>(?:rs\.?|inr|\u20b9)\s*)?"
    r"(?<![a-z0-9.])(?P<a>\d[\d,]*(?:\.\d+)?)"
    r"(?:\s*(?:-|to)\s*(?:rs\.?\s*|\u20b9\s*)?(?P<b>\d[\d,]*(?:\.\d+)?))?"
    r"\s*(?P<unit>%|per\s?cent|percent|lakh\s+crores?|lakhs?\s+cr\b|crores?|cr\b|lakhs?|lacs?|x\b|times)?",
    re.IGNORECASE,
)
_UNIT_WORDS = {
    "percent": ("%", "percent", "per cent", "percent"),
    "inr_crore": ("crore", "crores", "cr"),
    "inr_lakh": ("lakh", "lakhs", "lac", "lacs"),
    "times": ("x", "times"),
}


def quantities_in(text: str) -> list[tuple[set[Decimal], str | None, bool]]:
    """(numbers, unit word, currency prefix) for each quantity in the text."""
    norm = unicodedata.normalize("NFKC", text).translate(_TRANSLATE).lower()
    out: list[tuple[set[Decimal], str | None, bool]] = []
    for m in _QUANTITY.finditer(norm):
        nums = {Decimal(g.replace(",", "")) for g in (m.group("a"), m.group("b")) if g}
        unit = re.sub(r"\s+", " ", m.group("unit")).strip() if m.group("unit") else None
        out.append((nums, unit, bool(m.group("pre"))))
    return out


def stated_with_unit(quote: str, target: Decimal, unit_stated: str) -> bool:
    """True if the quote states `target` with the expected unit next to it."""
    for nums, unit, currency in quantities_in(quote):
        if target not in nums:
            continue
        if unit_stated == "inr":
            if (currency and unit is None) or unit in ("rupees",):
                return True
        elif unit is not None and unit in _UNIT_WORDS.get(unit_stated, ()):
            return True
    return False


def numbers_in(text: str) -> set[Decimal]:
    out: set[Decimal] = set()
    for raw in _NUMBER.findall(unicodedata.normalize("NFKC", text)):
        try:
            out.add(Decimal(raw.replace(",", "")))
        except InvalidOperation:
            continue
    return out


@dataclass(frozen=True)
class CheckResult:
    verified: bool
    page_no: int | None
    flag: str | None


def check_quote(
    quote: str,
    pages: list[str],
    targets: list[Decimal],
    *,
    claimed_page: int | None = None,
    unit_stated: str | None = None,
) -> CheckResult:
    """Verify one row against the document's page texts (page 1 is pages[0])."""
    needle = normalise(quote)
    if len(needle) < 12:
        return CheckResult(False, claimed_page, "quote too short to verify")
    found = next((i for i, p in enumerate(pages, start=1) if needle in normalise(p)), None)
    if found is None:
        # A quote can straddle a page break.
        if needle in normalise(" ".join(pages)):
            found = claimed_page
        else:
            return CheckResult(False, claimed_page, "quote not found in document")
    in_quote = numbers_in(quote)
    missing = [t for t in targets if t not in in_quote]
    if missing:
        listed = ", ".join(str(m) for m in missing)
        return CheckResult(False, found, f"target {listed} not in quote")
    if unit_stated is not None:
        wrong = [t for t in targets if not stated_with_unit(quote, t, unit_stated)]
        if wrong:
            listed = ", ".join(str(m) for m in wrong)
            return CheckResult(
                False, found, f"target {listed} is not stated as {unit_stated} in the quote"
            )
    note = None
    if claimed_page is not None and found is not None and found != claimed_page:
        note = f"page corrected from {claimed_page} to {found}"
    return CheckResult(True, found, note)
