"""Validator for agent outputs (SPEC section 6, rules 1-5; CLAUDE.md rule 2).

Rule 1: every number in a key point's claim, or in the thesis, must match
within 0.5% a value the agent can point to:
  - a data-pack field cited in that point's evidence (a subtree cites every
    number under it; a text field cites the numbers written in it);
  - a cited calc result from this response;
  - text from a web search or web fetch result in this response, for a URL
    the point cites.
The thesis may use any evidence cited anywhere in the output, any calc result
and any retrieved source text. Rebuttals (Round 2) follow the key-point rule.

Rule 2 exemptions: calendar years 1990-2035 and dates, fiscal-period labels
(FY24, Q2FY26, H1FY25, 9MFY26), durations with a unit (12 months, 3-5 years),
and the output's own score, confidence and horizon_months.

Matching compares magnitudes, so "fell 12%" matches a pct_change of -12. Signs
and meaning are the verifier's job (Phase 5). Search snippets come back
encrypted, so only titles, citations and fetched pages count as source text:
an agent that wants to cite a web number must fetch the page.

Rules 3-5: the stance must match the score band; at most 6 key points, with at
least one risk and one "would change my mind"; the Deep Reasoner's scenario
probabilities must sum to 1 (DCF numbers must come from the dcf tool, Phase 4).

Do not loosen these checks to make an output pass (CLAUDE.md rule 2).
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import urldefrag

from services.council.schemas import (
    MAX_KEY_POINTS,
    CalcEvidence,
    DataEvidence,
    OpinionOut,
    UrlEvidence,
    stance_for,
)

TOLERANCE = 0.005
YEAR_RANGE = (1990, 2035)
_MONTHS = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?:\.|\b)"
)
_NUM = r"\d+(?:\.\d+)?"

# Masked before numbers are read: these are exempt or are not quantities.
_MASKS = [
    re.compile(r"https?://\S+", re.I),
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),  # ISO dates
    re.compile(rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTHS}(?:,?\s+\d{{4}})?", re.I),  # 18 Nov 2026
    re.compile(rf"\b{_MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}\b", re.I),  # Nov 18, 2026
    # Fiscal-period labels: FY24, FY2024, FY24-25, FY2025-26, Q2FY26, Q2 FY26, H1FY25,
    # 2QFY26, 9MFY26, Q3, H2.
    re.compile(
        r"(?<![A-Za-z0-9])(?:[QH][1-4]\s?|[1-4][QH]\s?|\d{1,2}M\s?)?FY\s?'?\d{2,4}"
        r"(?:\s?[-\u2013/]\s?'?\d{2,4})?(?![A-Za-z0-9])",
        re.I,
    ),
    re.compile(r"(?<![A-Za-z0-9])(?:Q[1-4]|H[12])(?![A-Za-z0-9])", re.I),
    # Index names: Nifty 50, Nifty 500, Nifty Midcap 150, BSE 500.
    re.compile(
        r"\b(?:nifty|s&p\s+bse|bse)(?:\s+(?:midcap|smallcap|largemidcap|microcap|next|largecap))?"
        r"\s+\d{2,3}\b(?!\s*%)",
        re.I,
    ),
    # Durations with a unit: 12 months, 3-5 years, 3 to 5 years, 90-day, 2 quarters.
    re.compile(
        rf"(?<![\w.]){_NUM}(?:\s*(?:-|\u2013|to)\s*{_NUM})?\s*-?\s*"
        r"(?:years?|yrs?|months?|quarters?|weeks?|days?)\b",
        re.I,
    ),
]

_CURRENCY = re.compile(r"(?:₹|\bRs\.?|\bINR)\s*", re.I)
_NUMBER = re.compile(
    r"(?P<cur>₹ )?"
    r"(?<![\w.])(?P<num>\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)"
    r"(?P<pct>\s*(?:%|per\s?cent\b|percent\b|pp\b|percentage points?\b|bps\b))?"
    r"(?P<scale>\s*(?:lakh\s+crore|lakh\s+cr|crores?|cr\b|lakhs?|billion|bn\b|million|mn\b))?",
    re.I,
)
# Money in the pack is in crore. Scale words convert a stated amount to crore.
_TO_CRORE = {
    "lakhcrore": 100_000.0,
    "lakhcr": 100_000.0,
    "crore": 1.0,
    "crores": 1.0,
    "cr": 1.0,
    "lakh": 0.01,
    "lakhs": 0.01,
    "billion": 100.0,
    "bn": 100.0,
    "million": 0.1,
    "mn": 0.1,
}


@dataclass(frozen=True)
class Mention:
    text: str
    candidates: tuple[float, ...]  # magnitudes this mention may legitimately equal


def _mask(text: str) -> str:
    text = _CURRENCY.sub("₹ ", text)  # Rs.500, Rs500 and INR 500 all read as ₹ 500
    for pattern in _MASKS:
        text = pattern.sub(lambda m: " " * len(m.group(0)), text)
    return text


def find_numbers(text: str) -> list[Mention]:
    """Numbers in `text` that need support, after the rule-2 exemptions."""
    out: list[Mention] = []
    for m in _NUMBER.finditer(_mask(text)):
        raw = m.group("num")
        value = float(raw.replace(",", ""))
        pct = bool(m.group("pct"))
        scale = (m.group("scale") or "").strip().lower().replace(" ", "")
        is_year = (
            "," not in raw
            and "." not in raw
            and YEAR_RANGE[0] <= value <= YEAR_RANGE[1]
            and not pct
            and not scale
            and not m.group("cur")
        )
        if is_year:
            continue
        candidates = {value}
        if scale in _TO_CRORE:
            candidates.add(value * _TO_CRORE[scale])
        if pct:
            candidates.add(value / 100)  # a percentage may restate a fraction
        out.append(Mention(m.group(0).strip(), tuple(sorted(candidates))))
    return out


def matches(candidates: Iterable[float], support: Iterable[float]) -> bool:
    supp = [abs(s) for s in support]
    for c in candidates:
        c = abs(c)
        for s in supp:
            if s == 0:
                if c == 0:
                    return True
            elif abs(c - s) <= TOLERANCE * s:
                return True
    return False


def norm_url(url: str) -> str:
    return urldefrag(url.strip())[0].rstrip("/").lower()


@dataclass(frozen=True)
class PackIndex:
    """The pack's leaves: numbers by path, and text fields by path."""

    numbers: Mapping[str, float]
    texts: Mapping[str, str]
    urls: frozenset[str]  # normalised URLs listed in the pack

    def field_values(self, path: str) -> list[float] | None:
        """Numbers a cited field supports, or None if the path doesn't exist."""
        if path in self.numbers:
            return [self.numbers[path]]
        if path in self.texts:
            return [c for m in find_numbers(self.texts[path]) for c in m.candidates]
        prefix = path + "."
        sub = [v for k, v in self.numbers.items() if k.startswith(prefix)]
        sub += [
            c
            for k, t in self.texts.items()
            if k.startswith(prefix)
            for m in find_numbers(t)
            for c in m.candidates
        ]
        if sub or any(k.startswith(prefix) for k in self.texts):
            return sub
        return None


@dataclass
class Sources:
    """Readable text from web search and web fetch results, by normalised URL."""

    texts: dict[str, list[str]] = field(default_factory=dict)

    def add(self, url: str, text: str | None) -> None:
        bucket = self.texts.setdefault(norm_url(url), [])
        if text:
            bucket.append(text)

    def numbers(self, url: str | None = None) -> list[float]:
        keys = [norm_url(url)] if url is not None else list(self.texts)
        return [
            c
            for k in keys
            for t in self.texts.get(k, [])
            for m in find_numbers(t)
            for c in m.candidates
        ]


@dataclass
class Validation:
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _evidence_support(
    evidence: list[DataEvidence | CalcEvidence | UrlEvidence],
    where: str,
    pack: PackIndex,
    calcs: Mapping[str, float | Sequence[float]],
    sources: Sources,
    errors: list[str],
) -> list[float]:
    support: list[float] = []
    for ev in evidence:
        if isinstance(ev, DataEvidence):
            values = pack.field_values(ev.field)
            if values is None:
                errors.append(f"{where}: cites unknown pack field {ev.field!r}")
            else:
                support += values
        elif isinstance(ev, CalcEvidence):
            if ev.id not in calcs:
                errors.append(f"{where}: cites calc id {ev.id!r}, which was not returned")
            else:
                support += _numbers(calcs[ev.id])
        else:
            url = norm_url(ev.url)
            if url not in sources.texts and url not in pack.urls:
                errors.append(
                    f"{where}: cites {ev.url}, which is neither in the data pack nor a "
                    "search or fetch result in this response"
                )
            support += sources.numbers(ev.url)
    return support


def _check_text(
    text: str, support: list[float], exempt: list[float], where: str, errors: list[str]
) -> None:
    for mention in find_numbers(text):
        if matches(mention.candidates, exempt):
            continue
        if not matches(mention.candidates, support):
            errors.append(
                f"{where}: the number {mention.text!r} matches no cited pack field, calc "
                "result or fetched source within 0.5%"
            )


def _numbers(value: float | Sequence[float]) -> list[float]:
    return [float(value)] if isinstance(value, int | float) else [float(x) for x in value]


_DCF_BASE = re.compile(r"financials\.annual\.FY\d{2}\.(?:fcf_cr|pat_cr)")


def dcf_possible(pack: PackIndex) -> bool:
    """Whether the pack holds what a valuation tool needs: a market value and a positive
    annual cash flow or profit, or P/B and ROE for a lender."""
    numbers = pack.numbers
    if numbers.get("factors.values.pb", 0) > 0 and "factors.values.roe" in numbers:
        return True
    return numbers.get("price.mcap_cr", 0) > 0 and any(
        v > 0 for k, v in numbers.items() if _DCF_BASE.fullmatch(k)
    )


def validate(
    out: OpinionOut,
    *,
    agent_id: str,
    pack: PackIndex,
    calcs: Mapping[str, float | Sequence[float]],
    sources: Sources,
    round_no: int = 1,
    prior_score: int | None = None,
) -> Validation:
    """Rules 1-5. In Rounds 2 and 3 the score-change reason is required and number-checked
    like the thesis; the agent's previous score is exempt there."""
    v = Validation()
    exempt = [float(out.score), out.confidence, out.confidence * 100, float(out.horizon_months)]
    if prior_score is not None:
        exempt += [float(prior_score), float(abs(out.score - prior_score))]
    for sc in out.scenarios or []:
        exempt += [sc.probability, sc.probability * 100]

    # Rule 1, per key point.
    all_support: list[float] = [x for c in calcs.values() for x in _numbers(c)]
    all_support += sources.numbers()
    for i, kp in enumerate(out.key_points, start=1):
        where = f"key point {i}"
        support = _evidence_support(kp.evidence, where, pack, calcs, sources, v.errors)
        all_support += support
        _check_text(kp.claim, support, exempt, where, v.errors)
    for i, rb in enumerate(out.rebuttals or [], start=1):
        where = f"rebuttal {i}"
        support = _evidence_support(rb.evidence, where, pack, calcs, sources, v.errors)
        all_support += support
        _check_text(rb.rebuttal, support, exempt, where, v.errors)
    # Rule 1, thesis and scenario theses: anything the output cites, any calc or valuation
    # result, any retrieved source.
    _check_text(out.thesis, all_support, exempt, "thesis", v.errors)
    for sc in out.scenarios or []:
        _check_text(sc.thesis, all_support, exempt, f"{sc.name} scenario", v.errors)
    if round_no >= 2:
        reason = (out.score_change_reason or "").strip()
        if not reason:
            v.errors.append(
                "score_change_reason is required from Round 2: say why you kept or changed "
                "your score"
            )
        _check_text(reason, all_support, exempt, "score_change_reason", v.errors)
    elif out.rebuttals or out.score_change_reason:
        v.errors.append("Round 1 is blind: no rebuttals and no score change")

    # Rule 3.
    band = stance_for(out.score)
    if out.stance != band:
        v.errors.append(f"stance {out.stance} does not match score {out.score} (band {band})")

    # Rule 4.
    if len(out.key_points) > MAX_KEY_POINTS:
        v.errors.append(f"{len(out.key_points)} key points; at most {MAX_KEY_POINTS}")
    if not any(r.strip() for r in out.risks):
        v.errors.append("at least one risk is required")
    if not any(w.strip() for w in out.would_change_my_mind):
        v.errors.append('at least one "would change my mind" is required')
    if out.rebuttals is not None and len(out.rebuttals) > 2:
        v.errors.append(f"{len(out.rebuttals)} rebuttals; at most 2")

    # Rule 5.
    if agent_id == "deep_reasoner":
        names = sorted(s.name for s in out.scenarios or [])
        if names != ["base", "bear", "bull"]:
            v.errors.append("the Deep Reasoner needs exactly one bull, base and bear scenario")
        total = sum(s.probability for s in out.scenarios or [])
        if abs(total - 1) > 0.001 or any(not 0 <= s.probability <= 1 for s in out.scenarios or []):
            v.errors.append(f"scenario probabilities sum to {total:.4f}, not 1")
        evidence = [ev for kp in out.key_points for ev in kp.evidence]
        evidence += [ev for rb in out.rebuttals or [] for ev in rb.evidence]
        cited = {
            ev.id
            for ev in evidence
            if isinstance(ev, CalcEvidence) and ev.id.startswith("dcf_") and ev.id in calcs
        }
        if not cited and dcf_possible(pack):
            v.errors.append(
                "the Deep Reasoner must cite a valuation-tool result (dcf_N): DCF numbers "
                "come only from the reverse_dcf, dcf_scenarios or reverse_pb tools"
            )
    elif out.scenarios:
        v.errors.append("only the Deep Reasoner writes scenarios")
    return v
