"""Run council agents end to end (Phase 3): one call loop per agent, fully audited.

Each agent call uses the model and effort from config, structured outputs for
its JSON (never a forced tool_choice, never temperature), the web search and
web fetch server tools restricted to the SPEC allowlist with the agent's
max_uses, the calc client tool, and prompt caching on the data pack. Before
every call the budget caps are checked against a worst-case estimate. Every
call, calc evaluation and final output is written to append-only audit tables.

Round 1 (Phase 4) runs all seven agents at the same time, blind: each sees only the
data pack. A lock-guarded reservation keeps concurrent calls inside the budget caps:
every call checks the caps against what the run has spent plus the estimates of calls
still in flight. The Deep Reasoner also gets the valuation tools (tools/dcf.py).

Loop: `tool_use` runs calc (or a valuation tool) and continues; `pause_turn` resends
the paused turn; `refusal` and `max_tokens` stop the agent. The final JSON is parsed, checked
against the schema and the validator; a failure is sent back once with the
errors, then the output is marked INVALID.

Web search always returns citations, and the API refuses citations together
with `output_config.format`. In "auto" mode, if the combined call is refused
that way, the agent switches to two calls: research with the tools and no
schema, then formatting with the schema and only calc. Sources found in the
research call still count for the validator.

Transport (Phase 6). Calls go through `ctx.transport` (transport.py): the standard API,
or the nightly batch gateway. In batch mode a call carries no server-side fallback, the
data pack is cached with the 1-hour TTL, the budget hold covers the batch's lifetime, and
the call is priced at the batch rate. A call the batch couldn't serve is logged and sent
again on the standard API.
"""

import base64
import hashlib
import io
import json
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlparse

import anthropic
import psycopg
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from services.config import Settings
from services.council.datapack import DataPack, build_pack, store_pack
from services.council.schemas import AgentId, AgentOpinion, OpinionOut, output_schema
from services.council.tools import dcf
from services.council.tools.calc import TOOL_DEFINITION, TOOL_NAME, Calculator
from services.council.transport import (
    BatchRequestError,
    ResendStandard,
    Served,
    Transport,
    as_transport,
)
from services.council.transport import MessagesAPI as MessagesAPI
from services.council.validator import PackIndex, Sources, validate
from services.llm.costs import (
    BudgetExceeded,
    Hold,
    Usage,
    cost_usd,
    record_unconfirmed,
    record_usage,
    release,
)
from services.llm.costs import reserve as hold_budget

AGENTS_DIR = Path(__file__).parent / "agents"
SEARCH_RESULT_TOKENS = 4_000  # worst-case allowance per search for the budget estimate
MAX_DOMAINS = 64
MAX_PDF_CHARS = 2_000_000


COUNCIL: tuple[AgentId, ...] = (
    "risk_on",
    "capital_preserver",
    "deep_reasoner",
    "news_catalyst",
    "company_peers",
    "industry_macro",
    "management_governance",
)
VALUATION_AGENTS = ("deep_reasoner",)


def prompt_text(agent_id: str) -> str:
    """The system prompt. Council agents share the evidence and output rules in _rules.md;
    the logged hash covers the composed text."""
    text = (AGENTS_DIR / f"{agent_id}.md").read_text(encoding="utf-8").rstrip()
    if agent_id in COUNCIL:
        text += "\n\n" + (AGENTS_DIR / "_rules.md").read_text(encoding="utf-8").rstrip()
    return text + "\n"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def jsonable(x: Any) -> Any:
    """SDK objects and plain containers to JSON-ready values."""
    if hasattr(x, "model_dump"):
        return x.model_dump(mode="json", exclude_none=True)
    if isinstance(x, dict):
        return {k: jsonable(v) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [jsonable(v) for v in x]
    return x


def _host(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host.removeprefix("www.") or None


def domains_for(
    settings: Settings, ir_domain: str | None, pack: DataPack
) -> tuple[list[str], list[str]]:
    """(search allowlist, fetch allowlist). Fetch adds the hosts of documents the owner
    loaded, so their source pages can be read."""
    search = list(
        dict.fromkeys(settings.council.allowed_domains + ([ir_domain] if ir_domain else []))
    )
    doc_hosts = [
        h for d in pack.data.get("documents", {}).values() if (h := _host(d.get("url", "")))
    ]
    fetch = list(dict.fromkeys(search + doc_hosts))
    return search[:MAX_DOMAINS], fetch[:MAX_DOMAINS]


def web_tools(
    settings: Settings,
    agent_id: str,
    model: str,
    search_domains: list[str],
    fetch_domains: list[str],
    *,
    search: bool = True,
) -> list[dict[str, Any]]:
    """The agent's server tools. Debate rounds pass search=False: they may re-fetch a page
    to cite it (numbers must come from a fetch in the same response), but not search."""
    council = settings.council
    n_search = council.search_max_uses.get(agent_id, 0) if search else 0
    n_fetch = council.fetch_max_uses.get(agent_id, 0)
    if not n_search and not n_fetch:
        return []
    versions = council.web_tools.get(model)
    if versions is None:
        raise ValueError(f"no web tool versions configured for {model} (council.web_tools)")
    tools: list[dict[str, Any]] = []
    if n_search:
        tools.append(
            {
                "type": versions.search,
                "name": "web_search",
                "max_uses": n_search,
                "allowed_domains": search_domains,
            }
        )
    if n_fetch:
        fetch: dict[str, Any] = {
            "type": versions.fetch,
            "name": "web_fetch",
            "max_uses": n_fetch,
            "allowed_domains": fetch_domains,
            "max_content_tokens": council.fetch_max_content_tokens,
        }
        if council.fetch_direct and versions.fetch >= "web_fetch_20260209":
            fetch["allowed_callers"] = ["direct"]
        tools.append(fetch)
    return tools


# --- Reading responses -------------------------------------------------------------------


def _document_text(doc: dict[str, Any]) -> str | None:
    source = doc.get("source") or {}
    if source.get("type") == "text":
        return str(source.get("data") or "") or None
    if source.get("type") == "base64" and source.get("media_type") == "application/pdf":
        from pypdf import PdfReader

        try:
            reader = PdfReader(io.BytesIO(base64.b64decode(source.get("data") or "")))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
        except Exception:  # an unreadable PDF just gives no checkable text
            return None
        return text[:MAX_PDF_CHARS] or None
    return None


def collect_sources(blocks: Sequence[dict[str, Any]], sources: Sources) -> None:
    """Record every URL a search or fetch returned, with whatever text is readable."""
    for b in blocks:
        kind = b.get("type")
        if kind == "web_search_tool_result" and isinstance(b.get("content"), list):
            for r in b["content"]:
                if isinstance(r, dict) and r.get("url"):
                    sources.add(r["url"], r.get("title"))
        elif kind == "web_fetch_tool_result":
            c = b.get("content") or {}
            if c.get("type") == "web_fetch_result" and c.get("url"):
                sources.add(c["url"], _document_text(c.get("content") or {}))
        elif kind == "text":
            for cit in b.get("citations") or []:
                if isinstance(cit, dict) and cit.get("url"):
                    sources.add(cit["url"], cit.get("cited_text"))


def final_text(blocks: Sequence[dict[str, Any]]) -> str:
    """The text after the last tool block (thinking blocks are skipped)."""
    texts: list[str] = []
    for b in blocks:
        if b.get("type") == "text":
            texts.append(str(b.get("text") or ""))
        elif b.get("type") not in ("thinking", "redacted_thinking"):
            texts = []
    return "".join(texts).strip()


def parse_opinion(text: str) -> tuple[OpinionOut | None, list[str]]:
    raw = parse_json_object(text)
    if raw is None:
        return None, ["the reply was not a JSON object"]
    try:
        return OpinionOut.model_validate(raw), []
    except ValidationError as e:
        return None, [
            f"schema: {'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()
        ]


def usage_of(response: Any) -> Usage:
    u = response.usage
    stu = getattr(u, "server_tool_use", None)
    return Usage(
        input_tokens=u.input_tokens or 0,
        output_tokens=u.output_tokens or 0,
        cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
        cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
        web_search_requests=getattr(stu, "web_search_requests", 0) or 0,
        web_fetch_requests=getattr(stu, "web_fetch_requests", 0) or 0,
        thinking_tokens=getattr(getattr(u, "output_tokens_details", None), "thinking_tokens", 0)
        or 0,
        cache_write_1h_tokens=getattr(
            getattr(u, "cache_creation", None), "ephemeral_1h_input_tokens", 0
        )
        or 0,
    )


# --- The run -------------------------------------------------------------------------------


@dataclass
class RunContext:
    conn: psycopg.Connection[TupleRow]
    settings: Settings
    api: MessagesAPI | Transport
    run_id: int
    pack: DataPack
    index: PackIndex
    search_domains: list[str]
    fetch_domains: list[str]
    now: Callable[[], datetime]
    spent_usd: Decimal = Decimal(0)
    reserved_usd: Decimal = Decimal(0)  # estimates of calls in flight
    lock: threading.Lock = field(default_factory=threading.Lock)
    # Each agent's calc and valuation tools, kept across rounds so an id from Round 1
    # (a logged result) stays citable later and new ids never collide with it.
    tools: dict[str, tuple[Calculator, dcf.DcfTools | None]] = field(default_factory=dict)
    transport: Transport = field(init=False)
    cache_ttl: str | None = field(init=False)  # "1h" for runs that start in batch mode
    # The first budget refusal in this run. Once set, every later call stops before it is
    # made, and the orchestrator aborts the run (CLAUDE.md rule 7).
    budget_stop: str | None = None

    def __post_init__(self) -> None:
        self.transport = as_transport(self.api)
        self.cache_ttl = "1h" if self.transport.accepts_batch() else None

    def tools_for(self, agent_id: str) -> tuple[Calculator, dcf.DcfTools | None]:
        with self.lock:
            if agent_id not in self.tools:
                values = dict(self.index.numbers)
                valuation = dcf.DcfTools(values) if agent_id in VALUATION_AGENTS else None
                self.tools[agent_id] = (Calculator(values), valuation)
            return self.tools[agent_id]

    def reserve(
        self, estimate: Decimal, *, ref: str = "", ttl: timedelta = timedelta(hours=1)
    ) -> Hold:
        """Check the caps counting every call in flight (this run's and other runs'), then
        hold the estimate until the call is billed. Raises BudgetExceeded."""
        with self.lock:
            hold = hold_budget(
                self.conn,
                self.settings,
                estimate,
                now=self.now(),
                ref=ref or f"run{self.run_id}",
                ttl=ttl,
                run_spent_usd=self.spent_usd + self.reserved_usd,
            )
            self.reserved_usd += estimate
            return hold

    def settle(self, hold: Hold, cost: Decimal) -> None:
        with self.lock:
            release(self.conn, hold)
            self.reserved_usd -= hold.estimate_usd
            self.spent_usd += cost


@dataclass
class AgentResult:
    agent_id: str
    round: int
    status: str
    opinion: AgentOpinion | None
    errors: list[str]
    attempts: int
    cost_usd: Decimal
    models_served: list[str]
    calls: int
    mode: str
    elapsed_s: float = 0.0
    usage: Usage = field(default_factory=Usage)
    sources: Sources = field(default_factory=Sources)  # what this round's calls retrieved


@dataclass(frozen=True)
class Brief:
    """Rounds 2 and 3: what the agent is shown beyond the pack, and the extra checks on
    its reply (rebuttal targets, forced dissent). Built by debate.py."""

    text: str
    prior_score: int
    check: Callable[[OpinionOut], list[str]] = lambda out: []


class _Stop(Exception):
    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class _SplitNeeded(Exception):
    pass


@dataclass
class _Agent:
    ctx: RunContext
    agent_id: str
    round_no: int
    model: str
    effort: str
    prompt: str
    schema: dict[str, Any]
    web: list[dict[str, Any]]
    calc: Calculator | None  # None: no client tools (the verifier and the Chair)
    valuation: dcf.DcfTools | None = None
    max_tokens: int = 16_000
    brief: Brief | None = None
    sources: Sources = field(default_factory=Sources)
    attempt: int = 1
    seq: int = 0
    continuations: int = 0
    cost: Decimal = Decimal(0)
    served: list[str] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)

    @property
    def client_tools(self) -> list[dict[str, Any]]:
        if self.calc is None:
            return []
        return [TOOL_DEFINITION, *(dcf.TOOL_DEFINITIONS if self.valuation is not None else [])]

    @property
    def results(self) -> dict[str, float | tuple[float, ...]]:
        out: dict[str, float | tuple[float, ...]] = dict(self.calc.results if self.calc else {})
        if self.valuation is not None:
            out.update(self.valuation.results)
        return out

    @property
    def prompt_sha(self) -> str:
        return sha256(self.prompt)

    def pack_block(self) -> dict[str, Any]:
        p = self.ctx.pack
        cache: dict[str, str] = {"type": "ephemeral"}
        if self.ctx.cache_ttl:
            cache["ttl"] = self.ctx.cache_ttl
        return {
            "type": "text",
            "text": f'<data_pack sha256="{p.sha256}">\n{p.text}\n</data_pack>',
            "cache_control": cache,
        }

    def task(self) -> str:
        meta = self.ctx.pack.data["meta"]
        head = f"Stock: {meta['name']} (ISIN {meta['isin']}). As of {meta['as_of']}. "
        if self.brief is None:
            head += f"Round {self.round_no}, blind: you have not seen the other agents' views."
        else:
            head += f"Round {self.round_no}, cross-examination.\n\n{self.brief.text}"
        if any(t.get("name") == "web_search" for t in self.web):
            head += f"\nWeb search is limited to: {', '.join(self.ctx.search_domains)}."
        return head

    def _estimate(self, params: dict[str, Any], *, batch: bool = False) -> tuple[Decimal, int]:
        """Worst case: the whole prompt uncached except the data pack, which is written
        to the cache (the dearer case), every search and fetch used, max_tokens out."""
        council = self.ctx.settings.council
        cpt = self.ctx.settings.tokens.for_model(self.model)
        chars = sum(
            len(json.dumps(jsonable(params[k]), ensure_ascii=False))
            for k in ("system", "messages", "tools", "output_config")
            if k in params
        )
        cached = sum(
            int(len(str(b.get("text", ""))) / cpt)
            for m in jsonable(params["messages"])
            if isinstance(m.get("content"), list)
            for b in m["content"]
            if isinstance(b, dict) and b.get("cache_control")
        )
        n_search = sum(
            t.get("max_uses", 0) for t in params.get("tools", []) if t.get("name") == "web_search"
        )
        n_fetch = sum(
            t.get("max_uses", 0) for t in params.get("tools", []) if t.get("name") == "web_fetch"
        )
        tokens = (
            int(chars / cpt)
            + n_search * SEARCH_RESULT_TOKENS
            + n_fetch * council.fetch_max_content_tokens
        )
        cached = min(cached, tokens)
        usage = Usage(
            input_tokens=tokens - cached,
            output_tokens=params["max_tokens"],
            web_search_requests=n_search,
            cache_write_tokens=cached,
            cache_write_1h_tokens=cached if self.ctx.cache_ttl == "1h" else 0,
        )
        return cost_usd(self.ctx.settings, self.model, usage, batch=batch), tokens

    def _audit_messages(self, messages: list[dict[str, Any]]) -> Any:
        dumped = jsonable(messages)
        marker = f'<data_pack sha256="{self.ctx.pack.sha256}">'
        for m in dumped:
            for b in m.get("content", []) if isinstance(m.get("content"), list) else []:
                if isinstance(b, dict) and str(b.get("text", "")).startswith(marker):
                    b["text"] = marker + " (stored in council_packs) </data_pack>"
        return dumped

    def _record_call(
        self,
        params: dict[str, Any],
        response: Any,
        usage: Usage,
        cost: Decimal,
        error: str | None,
        latency_ms: int | None = None,
        served: Served | None = None,
    ) -> None:
        ctx = self.ctx
        ctx.conn.execute(
            """
            INSERT INTO council_calls (run_id, agent_id, round, attempt, seq, prompt_sha256,
                schema_sha256, model_requested, model_served, effort, tools, request_messages,
                response, stop_reason, error, input_tokens, output_tokens, cache_read_tokens,
                cache_write_tokens, web_search_requests, web_fetch_requests, cost_usd, at,
                thinking_tokens, latency_ms, batch_id, batch_custom_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                ctx.run_id,
                self.agent_id,
                self.round_no,
                self.attempt,
                self.seq,
                self.prompt_sha,
                sha256(json.dumps(self.schema, sort_keys=True)),
                self.model,
                getattr(response, "model", None),
                self.effort,
                Jsonb(params.get("tools", [])),
                Jsonb(self._audit_messages(params["messages"])),
                Jsonb(jsonable(response)) if response is not None else None,
                getattr(response, "stop_reason", None),
                error,
                usage.input_tokens,
                usage.output_tokens,
                usage.cache_read_tokens,
                usage.cache_write_tokens,
                usage.web_search_requests,
                usage.web_fetch_requests,
                cost,
                ctx.now(),
                usage.thinking_tokens,
                latency_ms,
                served.batch_id if served else None,
                served.custom_id if served else None,
            ),
        )

    def call(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], with_schema: bool
    ) -> Any:
        """One API call, after the budget and prompt-size checks. A batched call the batch
        couldn't serve is logged and sent again on the standard API."""
        batch = self.ctx.transport.accepts_batch()
        while True:
            self.seq += 1
            limit = self.ctx.settings.council.max_calls_per_agent
            if self.seq > limit:
                raise _Stop("FAILED", f"more than {limit} calls")
            try:
                return self._send(messages, tools, with_schema, batch=batch)
            except ResendStandard:
                batch = False

    def params(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        with_schema: bool,
        *,
        batch: bool,
    ) -> dict[str, Any]:
        council = self.ctx.settings.council
        output_config: dict[str, Any] = {"effort": self.effort}
        if with_schema:
            output_config["format"] = {"type": "json_schema", "schema": self.schema}
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": [{"type": "text", "text": self.prompt}],
            "messages": messages,
            "output_config": output_config,
        }
        if tools:
            params["tools"] = tools
        # A batch request can't carry `fallbacks` (transport.py).
        if not batch and self.model in council.fallback_models:
            params["betas"] = [council.fallback_beta]
            params["fallbacks"] = "default"
        return params

    def _send(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        with_schema: bool,
        *,
        batch: bool,
    ) -> Any:
        ctx, council = self.ctx, self.ctx.settings.council
        params = self.params(messages, tools, with_schema, batch=batch)
        estimate, tokens = self._estimate(params, batch=batch)
        ceiling = council.prompt_token_ceiling.get(self.model)
        if ceiling is not None and tokens > ceiling:
            raise _Stop(
                "FAILED",
                f"prompt could reach {tokens} tokens; {self.model} is capped "
                f"at {ceiling} (CLAUDE.md)",
            )
        ref = f"run{ctx.run_id}-{self.agent_id}-r{self.round_no}-{self.seq}"
        if ctx.budget_stop is not None:
            raise _Stop("BUDGET", f"run stopped: {ctx.budget_stop}")
        try:
            hold = ctx.reserve(estimate, ref=ref, ttl=ctx.transport.hold_ttl(batch))
        except BudgetExceeded as e:
            with ctx.lock:
                ctx.budget_stop = ctx.budget_stop or str(e)
            raise _Stop("BUDGET", str(e)) from None
        cost = Decimal(0)
        started = time.monotonic()
        try:
            try:
                served = ctx.transport.send(params, batch=batch, ref=ref)
            except ResendStandard as e:
                note = Served(None, True, e.batch_id, e.custom_id)
                self._record_call(
                    params,
                    None,
                    Usage(),
                    Decimal(0),
                    f"batch: {e}; resent on the standard API",
                    _ms(started),
                    note,
                )
                raise
            except anthropic.BadRequestError as e:
                self._refused(params, str(e), with_schema, tools, started, None)
            except BatchRequestError as e:
                note = Served(None, True, e.batch_id, e.custom_id)
                if e.invalid:
                    self._refused(params, str(e), with_schema, tools, started, note)
                self._record_call(params, None, Usage(), Decimal(0), str(e), _ms(started), note)
                raise _Stop("FAILED", f"API error: {e}") from None
            except anthropic.APIConnectionError as e:
                # A timeout or a lost connection: the API may have run (and billed) the
                # call, once per SDK attempt, and we got no usage back. Book the worst case
                # so the caps count it; the hold is released against it below.
                attempts = 1 + ctx.settings.council.api_max_retries
                cost = estimate * attempts
                record_unconfirmed(
                    ctx.conn,
                    purpose=f"council:{self.agent_id}",
                    request_ref=ref,
                    model_requested=self.model,
                    cost=cost,
                    batch=batch,
                    at=ctx.now(),
                )
                self._record_call(
                    params, None, Usage(), cost, f"{e} (booked unconfirmed)", _ms(started)
                )
                self.cost += cost
                raise _Stop("FAILED", f"API connection error: {e}") from None
            except anthropic.APIError as e:
                self._record_call(params, None, Usage(), Decimal(0), str(e), _ms(started))
                raise _Stop("FAILED", f"API error: {e}") from None
            latency = _ms(started)
            response = served.message
            usage = usage_of(response)
            served_model = getattr(response, "model", None) or self.model
            cost = record_usage(
                ctx.conn,
                ctx.settings,
                purpose=f"council:{self.agent_id}",
                request_ref=ref,
                model_requested=self.model,
                model_served=served_model,
                usage=usage,
                batch=served.batch,
                at=ctx.now(),
            )
        finally:
            ctx.settle(hold, cost)
        self.cost += cost
        self.served.append(served_model)
        self.usage += usage
        self._record_call(params, response, usage, cost, None, latency, served)
        collect_sources(jsonable(list(response.content)), self.sources)
        return response

    def _refused(
        self,
        params: dict[str, Any],
        error: str,
        with_schema: bool,
        tools: list[dict[str, Any]],
        started: float,
        served: Served | None,
    ) -> NoReturn:
        """The API refused the request itself (HTTP 400, or invalid_request in a batch)."""
        self._record_call(params, None, Usage(), Decimal(0), error, _ms(started), served)
        if (
            "citation" in error.lower()
            and with_schema
            and any(t.get("name") == "web_search" for t in tools)
        ):
            raise _SplitNeeded from None
        raise _Stop("FAILED", f"API refused the request: {error}") from None

    def converse(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], with_schema: bool
    ) -> Any:
        """Call until the model ends its turn, running calc and resuming paused turns."""
        council = self.ctx.settings.council
        while True:
            response = self.call(messages, tools, with_schema)
            stop = response.stop_reason
            if stop == "refusal":
                details = getattr(response, "stop_details", None)
                raise _Stop("REFUSED", f"refused: {jsonable(details)}")
            if stop == "max_tokens":
                raise _Stop("FAILED", "output hit max_tokens")
            messages.append({"role": "assistant", "content": response.content})
            if stop == "pause_turn":
                self.continuations += 1
                if self.continuations > council.max_continuations:
                    raise _Stop("FAILED", "too many paused turns")
                continue
            if stop == "tool_use":
                messages.append({"role": "user", "content": self.run_tools(response.content)})
                continue
            return response

    def run_tools(self, content: Sequence[Any]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for block in jsonable(list(content)):
            if block.get("type") != "tool_use":
                continue
            name, request = block.get("name"), block.get("input")
            if not isinstance(request, dict):
                request = {}
            if (
                self.calc is not None
                and name == TOOL_NAME
                and isinstance(request.get("expression"), str)
            ):
                record = self.calc.evaluate(request["expression"])
                self._log_tool(
                    TOOL_NAME,
                    record.id,
                    record.expression,
                    record.inputs,
                    record.value,
                    None,
                    record.error,
                )
                text, error = record.tool_result(), record.error
            elif self.valuation is not None and name in dcf.TOOL_NAMES:
                v = self.valuation.run(str(name), request)
                self._log_tool(
                    str(name),
                    v.id,
                    json.dumps(request, sort_keys=True),
                    {**v.facts, **v.assumptions},
                    v.headline,
                    v.outputs,
                    v.error,
                )
                text, error = v.tool_result(), v.error
            else:
                text, error = "unknown tool or bad input", "unknown tool"
            result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": block["id"],
                "content": text,
            }
            if error is not None:
                result["is_error"] = True
            results.append(result)
        return results

    def _log_tool(
        self,
        tool: str,
        result_id: str | None,
        expression: str,
        inputs: dict[str, float],
        value: float | None,
        outputs: dict[str, float] | None,
        error: str | None,
    ) -> None:
        self.ctx.conn.execute(
            "INSERT INTO council_calc_calls (run_id, agent_id, round, calc_id, expression, "
            "inputs, value, error, at, tool, outputs) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                self.ctx.run_id,
                self.agent_id,
                self.round_no,
                result_id,
                expression,
                Jsonb(inputs),
                value,
                error,
                self.ctx.now(),
                tool,
                Jsonb(outputs) if outputs is not None else None,
            ),
        )

    def check(self, response: Any) -> tuple[OpinionOut | None, list[str], str]:
        text = final_text(jsonable(list(response.content)))
        out, errors = parse_opinion(text)
        if out is not None:
            errors = validate(
                out,
                agent_id=self.agent_id,
                pack=self.ctx.index,
                calcs=self.results,
                sources=self.sources,
                round_no=self.round_no,
                prior_score=self.brief.prior_score if self.brief else None,
            ).errors
            if self.brief is not None:
                errors += self.brief.check(out)
        return out, errors, text


RETRY = (
    "Your JSON failed validation:\n{errors}\n\nReturn the corrected JSON in the same "
    "schema. Every number in a claim or the thesis must match a pack field cited in that "
    "point's evidence, a calc result you cite, or a page you fetched. Use calc for derived "
    "numbers, and drop any number you can't support."
)
RESEARCH = (
    "First research the stock through your lens, using the tools if they help. Then write "
    "research notes: the facts you will rely on, each with its source (pack field path, calc "
    "id, or fetched URL). Don't write the JSON yet."
)


def _final_loop(
    agent: _Agent, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
) -> tuple[OpinionOut | None, list[str], str]:
    out, errors, text = agent.check(agent.converse(messages, tools, with_schema=True))
    if errors:
        agent.attempt = 2
        messages.append(
            {"role": "user", "content": RETRY.format(errors="\n".join(f"- {e}" for e in errors))}
        )
        out, errors, text = agent.check(agent.converse(messages, tools, with_schema=True))
    return out, errors, text


def _run_combined(agent: _Agent) -> tuple[OpinionOut | None, list[str], str]:
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                agent.pack_block(),
                {"type": "text", "text": agent.task() + "\n\nReturn your opinion as JSON."},
            ],
        }
    ]
    return _final_loop(agent, messages, [*agent.web, *agent.client_tools])


def _run_split(agent: _Agent) -> tuple[OpinionOut | None, list[str], str]:
    research: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                agent.pack_block(),
                {"type": "text", "text": agent.task() + "\n\n" + RESEARCH},
            ],
        }
    ]
    notes = final_text(
        jsonable(
            list(
                agent.converse(
                    research, [*agent.web, *agent.client_tools], with_schema=False
                ).content
            )
        )
    )
    retrieved = "\n".join(f"- {u}" for u in agent.sources.texts) or "- none"
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": [
                agent.pack_block(),
                {
                    "type": "text",
                    "text": (
                        f"{agent.task()}\n\n"
                        f"Your research notes from the previous step:\n{notes}\n\n"
                        f"Pages you retrieved (cite these URLs as evidence):\n{retrieved}\n\n"
                        "Calc and dcf ids from the research step stay valid. Return your "
                        "opinion as JSON."
                    ),
                },
            ],
        }
    ]
    return _final_loop(agent, messages, agent.client_tools)


def run_agent(
    ctx: RunContext, agent_id: AgentId, round_no: int = 1, brief: Brief | None = None
) -> AgentResult:
    """One agent, one round. Round 1 is blind; later rounds need the debate brief."""
    if (round_no == 1) != (brief is None):
        raise ValueError("Round 1 takes no brief; Rounds 2 and 3 need one")
    settings = ctx.settings
    model = settings.models.id(settings.council.tier(agent_id))
    calc, valuation = ctx.tools_for(agent_id)
    agent = _Agent(
        ctx=ctx,
        agent_id=agent_id,
        round_no=round_no,
        model=model,
        effort=getattr(settings.effort, agent_id),
        prompt=prompt_text(agent_id),
        schema=output_schema(agent_id, round_no),
        web=web_tools(
            settings,
            agent_id,
            model,
            ctx.search_domains,
            ctx.fetch_domains,
            search=round_no == 1,
        ),
        calc=calc,
        valuation=valuation,
        max_tokens=settings.council.max_tokens_for(agent_id),
        brief=brief,
    )
    started = time.monotonic()
    mode = settings.council.call_mode if agent.web else "auto"
    out: OpinionOut | None = None
    raw = ""
    errors: list[str] = []
    status = "FAILED"
    while True:
        try:
            out, errors, raw = (_run_split if mode == "split" else _run_combined)(agent)
            status = "VALID" if out is not None and not errors else "INVALID"
        except _SplitNeeded:
            mode = "split"
            agent.attempt = 1
            continue
        except _Stop as stop:
            status, errors = stop.status, [stop.message]
        break
    opinion = None
    if out is not None and status == "VALID":
        opinion = AgentOpinion(
            **out.model_dump(),
            agent_id=agent_id,
            isin=ctx.pack.isin,
            as_of=ctx.pack.as_of,
            round=round_no,
        )
    ctx.conn.execute(
        """
        INSERT INTO agent_outputs (run_id, agent_id, round, status, opinion, raw_output,
            validation_errors, attempts, prompt_sha256, model_requested, models_served,
            cost_usd, at, elapsed_ms)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            ctx.run_id,
            agent_id,
            round_no,
            status,
            Jsonb(opinion.to_record()) if opinion else None,
            raw or None,
            errors,
            agent.attempt,
            agent.prompt_sha,
            model,
            sorted(set(agent.served)),
            agent.cost,
            ctx.now(),
            _ms(started),
        ),
    )
    return AgentResult(
        agent_id,
        round_no,
        status,
        opinion,
        errors,
        agent.attempt,
        agent.cost,
        sorted(set(agent.served)),
        agent.seq,
        mode,
        round(time.monotonic() - started, 3),
        agent.usage,
        agent.sources,
    )


RETRY_PLAIN = (
    "Your JSON failed these checks:\n{errors}\n\nReturn the corrected JSON in the same schema."
)


def caller(ctx: RunContext, agent_id: str, round_no: int, schema: dict[str, Any]) -> _Agent:
    """A tool-less agent for one structured question per call (the verifier, the Chair).
    Use one per pass: its calls share a sequence in the audit."""
    settings = ctx.settings
    return _Agent(
        ctx=ctx,
        agent_id=agent_id,
        round_no=round_no,
        model=settings.models.id(settings.council.tier(agent_id)),
        effort=getattr(settings.effort, agent_id),
        prompt=prompt_text(agent_id),
        schema=schema,
        web=[],
        calc=None,
        max_tokens=settings.council.max_tokens_for(agent_id),
    )


def ask[T](
    agent: _Agent, content: str, parse: Callable[[str], tuple[T | None, list[str]]]
) -> tuple[str, T | None, list[str], str]:
    """Ask once, check the reply with `parse`, and send the errors back once.
    Returns (status, value, errors, raw reply); value is None unless status is VALID."""
    agent.attempt = 1
    messages: list[dict[str, Any]] = [{"role": "user", "content": content}]
    try:
        reply = agent.converse(messages, [], with_schema=True)
        raw = final_text(jsonable(list(reply.content)))
        value, errors = parse(raw)
        if errors:
            agent.attempt = 2
            retry = RETRY_PLAIN.format(errors="\n".join(f"- {e}" for e in errors))
            messages.append({"role": "user", "content": retry})
            reply = agent.converse(messages, [], with_schema=True)
            raw = final_text(jsonable(list(reply.content)))
            value, errors = parse(raw)
    except _Stop as stop:
        return stop.status, None, [stop.message], ""
    if value is None or errors:
        return "INVALID", None, errors, raw
    return "VALID", value, [], raw


def parse_json_object(text: str) -> dict[str, Any] | None:
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        try:
            raw = json.loads(m.group(0)) if m else None
        except json.JSONDecodeError:
            raw = None
    return raw if isinstance(raw, dict) else None


def _ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


@dataclass
class CouncilRun:
    run_id: int
    pack: DataPack
    results: list[AgentResult]


def start_run(
    conn: psycopg.Connection[TupleRow],
    settings: Settings,
    isin: str,
    as_of: date,
    agents: Sequence[str],
    *,
    now: datetime,
    batch: bool = False,
) -> tuple[int, DataPack]:
    pack = build_pack(conn, isin, as_of)
    with conn.transaction():
        store_pack(conn, pack)
        row = conn.execute(
            "INSERT INTO council_runs (isin, as_of, pack_sha256, setup, agents, batch, started_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (isin, as_of, pack.sha256, settings.council.setup, list(agents), batch, now),
        ).fetchone()
    assert row is not None
    return int(row[0]), pack


def open_run(
    conn: psycopg.Connection[TupleRow],
    api: MessagesAPI | Transport,
    settings: Settings,
    isin: str,
    as_of: date,
    agents: Sequence[str],
    *,
    now: Callable[[], datetime],
) -> RunContext:
    """Build and store the pack, write the run row, and set up the run's context."""
    batch = as_transport(api).accepts_batch()
    run_id, pack = start_run(conn, settings, isin, as_of, agents, now=now(), batch=batch)
    ir_row = conn.execute("SELECT ir_domain FROM securities WHERE isin = %s", (isin,)).fetchone()
    search, fetch = domains_for(settings, ir_row[0] if ir_row else None, pack)
    return RunContext(conn, settings, api, run_id, pack, pack.index(), search, fetch, now)


def run_round(
    ctx: RunContext,
    agents: Sequence[AgentId],
    round_no: int = 1,
    briefs: Mapping[str, Brief] | None = None,
) -> list[AgentResult]:
    """One round. Agents run in parallel (`council.parallel_agents`); results come back in
    the order asked for. Rounds 2 and 3 need a brief per agent."""
    if not agents:
        return []

    def one(a: AgentId) -> AgentResult:
        return run_agent(ctx, a, round_no, briefs[a] if briefs is not None else None)

    workers = min(ctx.settings.council.parallel_agents, len(agents))
    if workers == 1:
        return [one(a) for a in agents]
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="council") as pool:
        futures = [pool.submit(one, a) for a in agents]
    return [f.result() for f in futures]


def run_council(
    conn: psycopg.Connection[TupleRow],
    api: MessagesAPI | Transport,
    settings: Settings,
    isin: str,
    as_of: date,
    agents: Sequence[AgentId],
    *,
    now: Callable[[], datetime],
) -> CouncilRun:
    """Round 1 only, blind: every agent sees only the data pack."""
    ctx = open_run(conn, api, settings, isin, as_of, agents, now=now)
    return CouncilRun(ctx.run_id, ctx.pack, run_round(ctx, agents))
