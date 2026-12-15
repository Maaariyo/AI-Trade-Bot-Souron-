"""Council output schemas (SPEC section 6, "Output schema").

The model writes only the judgement fields (`OpinionOut`), constrained by
structured outputs (`output_config.format`, never a forced tool call). Code
adds who, what and when (`agent_id`, `isin`, `as_of`, `round`) and derives
`rating_0_10`, so the model can't get those wrong. Structured outputs can't
express numeric ranges, so the Pydantic models check them after parsing.
"""

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

AgentId = Literal[
    "risk_on",
    "capital_preserver",
    "deep_reasoner",
    "news_catalyst",
    "company_peers",
    "industry_macro",
    "management_governance",
]
ANALYSTS: tuple[AgentId, ...] = (
    "deep_reasoner",
    "news_catalyst",
    "company_peers",
    "industry_macro",
    "management_governance",
)
ADVOCATES: tuple[AgentId, ...] = ("risk_on", "capital_preserver")
# CLAUDE.md rule 9: every verdict view shows this, word for word.
DISCLAIMER = (
    "Personal research output. Not investment advice. Not from a SEBI-registered "
    "Research Analyst or Investment Adviser."
)
AGENT_NAMES: dict[str, str] = {
    "risk_on": "Risk-On Advocate",
    "capital_preserver": "Capital Preserver",
    "deep_reasoner": "Deep Reasoner",
    "news_catalyst": "News & Catalyst",
    "company_peers": "Company & Peers",
    "industry_macro": "Industry & Macro",
    "management_governance": "Management & Governance",
}

Stance = Literal["BUY", "ACCUMULATE", "HOLD", "REDUCE", "AVOID"]
Action = Literal[
    "BUY", "ACCUMULATE", "HOLD", "REDUCE", "AVOID", "NO CONSENSUS", "INSUFFICIENT EVIDENCE"
]
PeerLabel = Literal["A", "B", "C", "D", "E", "F"]
MAX_KEY_POINTS = 6
MAX_REBUTTALS = 2


def stance_for(score: int) -> Stance:
    """Per-agent stance bands (SPEC section 6)."""
    if score >= 40:
        return "BUY"
    if score >= 15:
        return "ACCUMULATE"
    if score >= -14:
        return "HOLD"
    if score >= -39:
        return "REDUCE"
    return "AVOID"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DataEvidence(_Strict):
    type: Literal["data"]
    field: str


class CalcEvidence(_Strict):
    type: Literal["calc"]
    id: str


class UrlEvidence(_Strict):
    type: Literal["url"]
    url: str


Evidence = Annotated[DataEvidence | CalcEvidence | UrlEvidence, Field(discriminator="type")]


class KeyPoint(_Strict):
    claim: str
    direction: Literal["+", "-", "0"]
    evidence: list[Evidence]


class Scenario(_Strict):
    """Deep Reasoner only (Phase 4): bull, base and bear, probabilities summing to 1."""

    name: Literal["bull", "base", "bear"]
    probability: float
    thesis: str


class Rebuttal(_Strict):
    """Rounds 2 and 3: an attack on one peer's Round 1 key point, peers anonymised as A to
    F. The point is referenced by number, so code knows exactly which claim was attacked
    and no unchecked restatement of it is stored."""

    target: PeerLabel
    point: int = Field(ge=1, le=MAX_KEY_POINTS)
    rebuttal: str
    evidence: list[Evidence]


class OpinionOut(_Strict):
    """What the model writes. Ranges are checked here because the API schema can't."""

    score: int = Field(ge=-100, le=100)
    stance: Stance
    confidence: float = Field(ge=0, le=1)
    horizon_months: int = Field(ge=1, le=60)
    thesis: str
    key_points: list[KeyPoint]
    risks: list[str]
    would_change_my_mind: list[str]
    data_gaps: list[str]
    scenarios: list[Scenario] | None = None
    rebuttals: list[Rebuttal] | None = None
    score_change_reason: str | None = None

    @field_validator("thesis")
    @classmethod
    def _thesis_words(cls, v: str) -> str:
        if len(v.split()) > 120:
            raise ValueError("thesis is over 120 words")
        return v


class AgentOpinion(OpinionOut):
    """The stored opinion: the model's fields plus code-set identity."""

    agent_id: AgentId
    isin: str
    as_of: date
    round: int = Field(ge=1, le=3)

    @property
    def rating_0_10(self) -> float:
        return (self.score + 100) / 20

    def to_record(self) -> dict[str, Any]:
        out = self.model_dump(mode="json", exclude_none=True)
        out["rating_0_10"] = self.rating_0_10
        return out


class Verdict(_Strict):
    """The code-computed verdict (SPEC section 7). Built only by aggregate.py."""

    isin: str
    as_of: date
    action: Action
    conviction: float | None  # C
    dispersion: float | None  # D
    consensus: float | None  # K
    confidence: float | None  # Q
    allocation_pct: float  # A, personal mode only; 0 below ACCUMULATE
    advocate_gap: float | None  # G, display only
    analysts_counted: int  # analysts with v > 0
    weights_used: dict[str, float]  # v per analyst


# --- JSON schema sent as output_config.format --------------------------------------------

_STR = {"type": "string"}
_STR_LIST = {"type": "array", "items": _STR}


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


EVIDENCE_SCHEMA: dict[str, Any] = {
    "anyOf": [
        _obj({"type": {"type": "string", "enum": ["data"]}, "field": _STR}),
        _obj({"type": {"type": "string", "enum": ["calc"]}, "id": _STR}),
        _obj({"type": {"type": "string", "enum": ["url"]}, "url": _STR}),
    ]
}


def output_schema(agent_id: AgentId, round_no: int) -> dict[str, Any]:
    """The structured-output schema for one agent and round."""
    props: dict[str, Any] = {
        "score": {"type": "integer", "description": "-100 (strong sell) to +100 (strong buy)"},
        "stance": {"type": "string", "enum": list(Stance.__args__)},  # type: ignore[attr-defined]
        "confidence": {"type": "number", "description": "0 to 1"},
        "horizon_months": {"type": "integer"},
        "thesis": {"type": "string", "description": "At most 120 words"},
        "key_points": {
            "type": "array",
            "items": _obj(
                {
                    "claim": _STR,
                    "direction": {"type": "string", "enum": ["+", "-", "0"]},
                    "evidence": {"type": "array", "items": EVIDENCE_SCHEMA},
                }
            ),
        },
        "risks": _STR_LIST,
        "would_change_my_mind": _STR_LIST,
        "data_gaps": _STR_LIST,
    }
    if agent_id == "deep_reasoner":
        props["scenarios"] = {
            "type": "array",
            "items": _obj(
                {
                    "name": {"type": "string", "enum": ["bull", "base", "bear"]},
                    "probability": {"type": "number"},
                    "thesis": _STR,
                }
            ),
        }
    if round_no >= 2:
        props["rebuttals"] = {
            "type": "array",
            "items": _obj(
                {
                    "target": {"type": "string", "enum": list(PeerLabel.__args__)},  # type: ignore[attr-defined]
                    "point": {
                        "type": "integer",
                        "description": "The number of the peer's Round 1 key point",
                    },
                    "rebuttal": _STR,
                    "evidence": {"type": "array", "items": EVIDENCE_SCHEMA},
                }
            ),
        }
        props["score_change_reason"] = _STR
    return _obj(props)


# --- Verifier and Chair (Phase 5) ------------------------------------------------------------

ClaimLabel = Literal["verified", "unverified", "false"]
CLAIM_LABELS: tuple[ClaimLabel, ...] = ("verified", "unverified", "false")
CHAIR_SUMMARY_WORDS, CHAIR_DISSENT_WORDS = 150, 80


class LabelOut(_Strict):
    id: str
    label: ClaimLabel
    reason: str


class VerifierOut(_Strict):
    labels: list[LabelOut]


class ChairOut(_Strict):
    summary: str
    dissent_note: str

    @field_validator("summary")
    @classmethod
    def _summary_words(cls, v: str) -> str:
        if len(v.split()) > CHAIR_SUMMARY_WORDS:
            raise ValueError(f"summary is over {CHAIR_SUMMARY_WORDS} words")
        return v

    @field_validator("dissent_note")
    @classmethod
    def _dissent_words(cls, v: str) -> str:
        if len(v.split()) > CHAIR_DISSENT_WORDS:
            raise ValueError(f"dissent note is over {CHAIR_DISSENT_WORDS} words")
        return v


VERIFIER_SCHEMA: dict[str, Any] = _obj(
    {
        "labels": {
            "type": "array",
            "items": _obj(
                {
                    "id": _STR,
                    "label": {"type": "string", "enum": list(CLAIM_LABELS)},
                    "reason": _STR,
                }
            ),
        }
    }
)
CHAIR_SCHEMA: dict[str, Any] = _obj({"summary": _STR, "dissent_note": _STR})
