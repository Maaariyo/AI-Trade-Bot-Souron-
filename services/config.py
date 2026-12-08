"""Settings loaded from the environment (.env in development).

Model IDs, effort levels and budget caps live here, never in agent code
(CLAUDE.md, "Claude API rules"). Values are the SPEC v2 defaults.
"""

from datetime import time
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Effort = Literal["low", "medium", "high", "xhigh", "max"]


class ModelConfig(BaseModel):
    """Model IDs per tier. SPEC section 6, "Standard" setup."""

    opus: str = "claude-opus-5-5"
    sonnet: str = "claude-sonnet-5-5"
    haiku: str = "claude-haiku-5-5"

    def id(self, tier: str) -> str:
        return str(getattr(self, tier))


class EffortConfig(BaseModel):
    """Starting effort per agent. SPEC section 6; Phase 4 tunes these."""

    risk_on: Effort = "low"
    capital_preserver: Effort = "low"
    deep_reasoner: Effort = "high"
    news_catalyst: Effort = "medium"
    company_peers: Effort = "medium"
    industry_macro: Effort = "medium"
    management_governance: Effort = "medium"
    verifier: Effort = "low"
    chair: Effort = "low"
    guidance_extractor: Effort = "low"


class BudgetConfig(BaseModel):
    """Hard spend caps in US dollars (open decision D4)."""

    per_run_usd: float = Field(default=5.0, gt=0)
    per_day_usd: float = Field(default=25.0, gt=0)
    per_month_usd: float = Field(default=300.0, gt=0)


class ModelPrice(BaseModel):
    """US dollars per million tokens, first-party API, standard (not batch) rates."""

    input: float
    output: float
    cache_read: float
    long_context_threshold: int | None = None  # prompts above this use the long rates
    long_input: float | None = None
    long_output: float | None = None


class PricingConfig(BaseModel):
    """Claude prices as of Nov 2026 (SPEC section 12). Batches cost 50% of these."""

    batch_discount: float = 0.5
    cache_write_multiplier: float = 1.25
    web_search_usd: float = 0.01  # per search, not discounted in batches
    models: dict[str, ModelPrice] = {
        "claude-opus-5-5": ModelPrice(input=4.0, output=20.0, cache_read=0.20),
        "claude-sonnet-5-5": ModelPrice(input=2.0, output=10.0, cache_read=0.10),
        "claude-haiku-5-5": ModelPrice(
            input=0.10,
            output=0.50,
            cache_read=0.01,
            long_context_threshold=100_000,
            long_input=0.50,
            long_output=2.50,
        ),
    }


Tier = Literal["opus", "sonnet", "haiku"]
Setup = Literal["premium", "standard", "lean"]
COUNCIL_AGENTS = (
    "risk_on",
    "capital_preserver",
    "deep_reasoner",
    "news_catalyst",
    "company_peers",
    "industry_macro",
    "management_governance",
    "verifier",
    "chair",
)


class WebToolVersions(BaseModel):
    """Server-tool type strings a model accepts (docs/VENDORS.md records the probe)."""

    search: str
    fetch: str


class CouncilConfig(BaseModel):
    """Council models, search budgets and web rules (SPEC sections 4 and 6)."""

    setup: Setup = "standard"
    tiers: dict[Setup, dict[str, Tier]] = {
        "premium": {
            "deep_reasoner": "opus",
            "verifier": "haiku",
            "chair": "sonnet",
            **{
                a: "sonnet"
                for a in (
                    "risk_on",
                    "capital_preserver",
                    "news_catalyst",
                    "company_peers",
                    "industry_macro",
                    "management_governance",
                )
            },
        },
        "standard": {
            "deep_reasoner": "sonnet",
            "verifier": "haiku",
            "chair": "sonnet",
            **{
                a: "haiku"
                for a in (
                    "risk_on",
                    "capital_preserver",
                    "news_catalyst",
                    "company_peers",
                    "industry_macro",
                    "management_governance",
                )
            },
        },
        "lean": {a: "haiku" for a in COUNCIL_AGENTS},
    }
    # SPEC section 4, "Search budget per agent". Fetches cost only tokens but are capped too.
    search_max_uses: dict[str, int] = {
        "news_catalyst": 8,
        "management_governance": 4,
        "company_peers": 2,
        "deep_reasoner": 1,
    }
    fetch_max_uses: dict[str, int] = {
        "news_catalyst": 3,
        "management_governance": 3,
        "company_peers": 2,
        "deep_reasoner": 1,
    }
    fetch_max_content_tokens: int = Field(default=6000, gt=0)
    # SPEC section 4, "Domain allowlist"; the stock's ir_domain is added per run.
    allowed_domains: list[str] = [
        "sebi.gov.in",
        "rbi.org.in",
        "bseindia.com",
        "nseindia.com",
        "mospi.gov.in",
        "pib.gov.in",
        "economictimes.indiatimes.com",
        "livemint.com",
        "business-standard.com",
        "thehindubusinessline.com",
        "moneycontrol.com",
        "crisil.com",
        "icra.in",
        "careratings.com",
    ]
    web_tools: dict[str, WebToolVersions] = {
        "claude-opus-5-5": WebToolVersions(
            search="web_search_20260209", fetch="web_fetch_20260209"
        ),
        "claude-sonnet-5-5": WebToolVersions(
            search="web_search_20260209", fetch="web_fetch_20260209"
        ),
        "claude-haiku-5-5": WebToolVersions(
            search="web_search_20260209", fetch="web_fetch_20260209"
        ),
    }
    # Fetched pages must come back as readable blocks so the validator can check
    # numbers against them, so fetch runs without dynamic filtering.
    fetch_direct: bool = True
    # Server-side refusal fallback (not on Haiku 5.5, and not on the Batches API).
    fallback_models: list[str] = ["claude-opus-5-5", "claude-sonnet-5-5"]
    fallback_beta: str = "server-side-fallback-2026-07-01"
    max_tokens: int = Field(default=16_000, gt=0)
    # A hard cap on thinking plus response; the Deep Reasoner thinks at high effort.
    max_tokens_by_agent: dict[str, int] = {"deep_reasoner": 32_000}
    prompt_token_ceiling: dict[str, int] = {"claude-haiku-5-5": 100_000}
    max_calls_per_agent: int = Field(default=12, gt=0)
    max_continuations: int = Field(default=5, ge=0)
    # "auto": one call with tools and structured output; if the API refuses that
    # combination, research and formatting run as two calls. "split": always two.
    call_mode: Literal["auto", "split"] = "auto"
    # Round 1 agents run at the same time, blind; 1 runs them one after another.
    parallel_agents: int = Field(default=7, ge=1, le=7)

    def tier(self, agent_id: str) -> Tier:
        return self.tiers[self.setup][agent_id]

    def max_tokens_for(self, agent_id: str) -> int:
        return self.max_tokens_by_agent.get(agent_id, self.max_tokens)


class KiteConfig(BaseModel):
    """Kite Connect limits. Values to confirm against Zerodha's docs (docs/VENDORS.md)."""

    token_expiry_ist: time = time(6, 0)
    historical_requests_per_second: float = Field(default=3.0, gt=0)
    max_days_per_request: int = Field(default=1900, gt=0)
    history_years: int = Field(default=5, gt=0)
    # Kite trading symbols for indices; any not found are reported by `make ingest`.
    index_codes: list[str] = [
        "NIFTY 50",
        "NIFTY 500",
        "NIFTY BANK",
        "NIFTY IT",
        "NIFTY AUTO",
        "NIFTY FMCG",
        "NIFTY PHARMA",
        "NIFTY METAL",
        "NIFTY REALTY",
        "NIFTY ENERGY",
        "NIFTY FIN SERVICE",
        "NIFTY MEDIA",
        "NIFTY PSU BANK",
        "NIFTY PVT BANK",
    ]


class UpstoxConfig(BaseModel):
    """Upstox limits: 50/s, 500/min, 2,000 per 30 min. 1/s stays inside all three."""

    requests_per_second: float = Field(default=1.0, gt=0, le=1.1)
    statement_type: Literal["consolidated", "standalone"] = "consolidated"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    database_url: str = "postgresql://nivesh:nivesh@localhost:5432/nivesh"
    anthropic_api_key: SecretStr | None = None
    kite_api_key: SecretStr | None = None
    kite_api_secret: SecretStr | None = None
    upstox_analytics_token: SecretStr | None = None
    # Decision D1 (free options): Upstox; Kite is the fallback.
    price_source: Literal["upstox", "kite"] = "upstox"
    mode: Literal["personal", "publish"] = "personal"
    kill_switch: bool = False

    models: ModelConfig = ModelConfig()
    effort: EffortConfig = EffortConfig()
    budget: BudgetConfig = BudgetConfig()
    kite: KiteConfig = KiteConfig()
    upstox: UpstoxConfig = UpstoxConfig()
    pricing: PricingConfig = PricingConfig()
    council: CouncilConfig = CouncilConfig()
    news_feeds: list[str] = []


@lru_cache
def get_settings() -> Settings:
    return Settings()
