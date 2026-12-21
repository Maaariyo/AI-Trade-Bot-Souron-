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
    cache_write_multiplier: float = 1.25  # 5-minute cache entries
    cache_write_1h_multiplier: float = 2.0  # 1-hour entries (the nightly batch rounds)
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


class TokenEstimateConfig(BaseModel):
    """Characters per token for pre-call estimates (prompt ceilings and budget holds). The
    ratio is set low, so estimates run high. Claude Haiku 5.5's tokenizer counts the same
    text as about 30% more tokens than Haiku 4.5's, so its ratio is 3 / 1.3. Replace a
    guess with the measured ratio from `make council ARGS="count-tokens --isin ..."`
    (free), e.g. TOKENS__BY_MODEL='{"claude-haiku-5-5": 2.2}'."""

    default: float = Field(default=3.0, gt=0.5, le=8)
    by_model: dict[str, float] = {"claude-haiku-5-5": 2.3}

    def for_model(self, model: str) -> float:
        return float(self.by_model.get(model, self.default))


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
    # The SDK's automatic retries per call. A timed-out call may have been billed once per
    # attempt, so a timeout is booked at (1 + api_max_retries) x its estimate.
    api_max_retries: int = Field(default=2, ge=0, le=5)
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


class NightlyConfig(BaseModel):
    """The nightly pipeline (SPEC section 11, Phase 6). Times are IST."""

    run_at: time = time(23, 15)  # after the last price-update attempt at 23:00
    deadline: time = time(6, 0)  # batches not back by then finish on the standard API
    top_n: int = Field(default=50, ge=0, le=500)
    max_event_stocks: int = Field(default=20, ge=0, le=200)
    max_stocks: int = Field(default=80, ge=1, le=500)
    # A filing whose category or title matches one of these (ILIKE) within the lookback
    # puts its stock on the list. Category labels come from the filings vendor.
    event_patterns: list[str] = ["%result%", "%board meeting%", "%pledge%", "%auditor%", "%rating%"]
    event_lookback_hours: int = Field(default=30, ge=1, le=24 * 7)
    profile: str | None = None  # a saved Weights Studio profile; None = presets.yaml default
    # Admission: stocks are admitted in priority order while the expected cost fits the
    # daily and monthly room left. Expected cost per stock is the mean of recent completed
    # batch runs once there are `measured_min_runs`, else this estimate (SPEC section 12,
    # Standard setup on batch: $0.40, padded for Round 3 and retries).
    est_usd_per_stock: float = Field(default=0.60, gt=0)
    measured_min_runs: int = Field(default=10, ge=1)
    admit_share: float = Field(default=0.9, gt=0, le=1)  # keep 10% for calls that run long
    parallel_stocks: int = Field(default=40, ge=1, le=200)
    # Batch gateway: submit when no new call has arrived for gather_s, or the oldest
    # waiting call is max_gather_s old. Poll every poll_s.
    gather_s: float = Field(default=3.0, gt=0)
    max_gather_s: float = Field(default=30.0, gt=0)
    poll_s: float = Field(default=60.0, gt=0)
    max_batch_requests: int = Field(default=10_000, ge=1, le=100_000)
    max_batch_bytes: int = Field(default=200_000_000, ge=1, le=256_000_000)


class CostsConfig(BaseModel):
    """Trading costs per side, in percent of trade value (SPEC Phase 7: brokerage + STT +
    0.2% slippage). Exchange, stamp, SEBI, GST and DP charges are not modelled."""

    brokerage_pct: float = Field(default=0.0, ge=0, le=5)  # Zerodha: nil on delivery. Set yours.
    stt_pct: float = Field(default=0.1, ge=0, le=5)  # STT on equity delivery, buy and sell
    slippage_pct: float = Field(default=0.2, ge=0, le=5)


class TrackRecordConfig(BaseModel):
    """Forward evaluation and the factor backtest (SPEC "Success test", Phase 7)."""

    costs: CostsConfig = CostsConfig()
    # A date counts toward the bar once this many names have C, S and a 1-month outcome.
    min_names: int = Field(default=10, ge=3, le=500)
    # A verdict counts on an evaluation date only if it was issued since the previous
    # evaluation's decision close and is at most this old, so each verdict counts once.
    max_verdict_age_days: int = Field(default=31, ge=1, le=366)
    screen_max_age_days: int = Field(default=7, ge=0, le=31)
    date_bar: int = Field(default=24, ge=1)  # monthly dates for the primary test
    interim_at: int = Field(default=12, ge=1)  # directional read only
    calibration_min_per_agent: int = Field(default=300, ge=1)
    calibration_min_pooled: int = Field(default=30, ge=10)
    top_basket: int = Field(default=50, ge=1, le=500)  # the top-N factor basket
    refresh_at: time = time(7, 30)  # IST, daily: after the nightly run, before the open
    # Factor backtest: evaluation dates to go back, run weekly on Saturday morning.
    backtest_months: int = Field(default=60, ge=2, le=240)
    backtest_at: time = time(8, 0)
    rolling_months: int = Field(default=12, ge=2, le=60)
    rolling_pass_share: float = Field(default=0.6, gt=0, le=1)
    # D5: no licensed delisted history, so every backtest carries a survivorship label.
    delisted_history_licensed: bool = False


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
    # Migrations run as the owner; the services as APP_DB_USER, a member of nivesh_app
    # that cannot UPDATE or DELETE audit rows. migrate creates it when the password is set.
    migration_database_url: str | None = None
    app_db_user: str = "nivesh_svc"
    app_db_password: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    kite_api_key: SecretStr | None = None
    kite_api_secret: SecretStr | None = None
    upstox_analytics_token: SecretStr | None = None
    # Decision D1 (free options): Upstox; Kite is the fallback.
    price_source: Literal["upstox", "kite"] = "upstox"
    mode: Literal["personal", "publish"] = "personal"
    kill_switch: bool = False
    # The dashboard alerts when no database backup has succeeded for this long.
    backup_stale_hours: int = Field(default=36, ge=1, le=24 * 30)
    # Host names the API answers to. Anything else gets 400, which stops DNS-rebinding
    # pages in your browser from calling the API. "api" is the compose service name the
    # web container uses. Add a name here if you reach the API by another one.
    api_allowed_hosts: list[str] = ["localhost", "127.0.0.1", "[::1]", "api"]

    models: ModelConfig = ModelConfig()
    effort: EffortConfig = EffortConfig()
    budget: BudgetConfig = BudgetConfig()
    kite: KiteConfig = KiteConfig()
    upstox: UpstoxConfig = UpstoxConfig()
    nightly: NightlyConfig = NightlyConfig()
    track_record: TrackRecordConfig = TrackRecordConfig()
    pricing: PricingConfig = PricingConfig()
    tokens: TokenEstimateConfig = TokenEstimateConfig()
    council: CouncilConfig = CouncilConfig()
    news_feeds: list[str] = []


@lru_cache
def get_settings() -> Settings:
    return Settings()
