"""Data pack (SPEC section 7 step 1): point in time, scorecard computed by code, hashed,
stored append-only, under the token cap."""

import math
from datetime import UTC, date, datetime, time, timedelta

import psycopg
import pytest
from psycopg.rows import TupleRow

from services.council import datapack
from services.council.datapack import PackTooLarge, build_pack, store_pack
from services.council.periods import fy_label, next_quarter_end, parse_period, quarter_label
from services.factors.compute import run_screen
from tests.synthetic import AS_OF, CRORE, seed_market

Conn = psycopg.Connection[TupleRow]


def test_fiscal_labels() -> None:
    assert fy_label(date(2025, 3, 31)) == "FY25"
    assert quarter_label(date(2025, 9, 30)) == "Q2FY26"
    assert quarter_label(date(2025, 12, 31)) == "Q3FY26"
    assert quarter_label(date(2026, 3, 31)) == "Q4FY26"
    assert quarter_label(date(2025, 6, 30)) == "Q1FY26"


@pytest.mark.parametrize(
    ("end", "following"),
    [
        (date(2026, 9, 30), date(2026, 12, 31)),
        (date(2026, 12, 31), date(2027, 3, 31)),
        (date(2027, 3, 31), date(2027, 6, 30)),
        (date(2026, 6, 30), date(2026, 9, 30)),
    ],
)
def test_next_quarter_end(end: date, following: date) -> None:
    assert next_quarter_end(end) == following


@pytest.mark.parametrize(
    ("label", "kind", "ends"),
    [
        (
            "FY26",
            "FY",
            [date(2025, 6, 30), date(2025, 9, 30), date(2025, 12, 31), date(2026, 3, 31)],
        ),
        ("FY2026", "FY", None),
        ("FY2025-26", "FY", None),
        ("FY25-26", "FY", None),
        ("Q2FY26", "Q", [date(2025, 9, 30)]),
        ("Q2 FY26", "Q", [date(2025, 9, 30)]),
        ("2QFY26", "Q", [date(2025, 9, 30)]),
        ("H1FY26", "H", [date(2025, 6, 30), date(2025, 9, 30)]),
        ("H2 FY26", "H", [date(2025, 12, 31), date(2026, 3, 31)]),
    ],
)
def test_parse_period(label: str, kind: str, ends: list[date] | None) -> None:
    parsed = parse_period(label)
    assert parsed is not None and parsed[0] == kind
    assert parsed[1][-1] == (ends[-1] if ends else date(2026, 3, 31))
    if ends:
        assert parsed[1] == ends


@pytest.mark.parametrize("label", ["next year", "2026", "H3FY26", "FY"])
def test_parse_period_refuses(label: str) -> None:
    assert parse_period(label) is None


def _doc(db: Conn, isin: str, on: date) -> int:
    row = db.execute(
        "INSERT INTO documents (isin, doc_type, doc_date, period_label, source_url, sha256, "
        "page_count) VALUES (%s, 'TRANSCRIPT', %s, 'Q4FY24', "
        "'https://ir.synthetic.example.com/q4fy24.pdf', md5(random()::text), 3) RETURNING id",
        (isin, on),
    ).fetchone()
    assert row is not None
    return int(row[0])


def _guidance(
    db: Conn,
    isin: str,
    doc: int,
    *,
    metric: str,
    period: str,
    low: float,
    high: float,
    unit: str,
    status: str = "QUOTE_VERIFIED",
    stated_on: date = date(2024, 5, 10),
    method: str = "llm",
) -> None:
    unit_stated = {"percent": "percent", "paise": "inr_crore", "ratio": "times"}[unit]
    scale = CRORE if unit == "paise" else 1
    db.execute(
        """
        INSERT INTO mgmt_guidance (isin, document_id, method, stated_on, metric, target_period,
            target_low_stated, target_high_stated, unit_stated, target_low, target_high, unit,
            quote, page_no, status)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 2, %s)
        """,
        (
            isin,
            doc,
            method,
            stated_on,
            metric,
            period,
            low,
            high,
            unit_stated,
            low * scale,
            high * scale,
            unit,
            f"We expect {metric.lower()} of {low} for {period}",
            status,
        ),
    )


def _fy_margin(db: Conn, isin: str, fy_end: date) -> float:
    """EBITDA margin over the four quarters of the financial year, from the raw rows."""
    rows = db.execute(
        "SELECT field, sum(value) FROM fundamentals WHERE isin = %s AND period_type = 'Q' "
        "AND period_end > %s AND period_end <= %s AND field IN ('ebitda', 'revenue') "
        "GROUP BY field",
        (isin, fy_end - timedelta(days=365), fy_end),
    ).fetchall()
    v = {f: float(s) for f, s in rows}
    return v["ebitda"] / v["revenue"] * 100


@pytest.fixture
def market(db: Conn) -> list[str]:
    isins = seed_market(db, per_industry=3)
    run_screen(db, AS_OF)
    return isins


@pytest.mark.integration
def test_pack_scorecard_is_computed_by_code(db: Conn, market: list[str]) -> None:
    isin = market[1]  # a cement company: quarterly EBITDA exists
    doc = _doc(db, isin, date(2024, 5, 10))
    m25 = _fy_margin(db, isin, date(2025, 3, 31))
    _guidance(
        db,
        isin,
        doc,
        metric="EBITDA_MARGIN",
        period="FY25",
        low=m25 - 1,
        high=m25 + 1,
        unit="percent",
        status="HUMAN_REVIEWED",
        method="manual",
    )
    _guidance(
        db, isin, doc, metric="EBITDA_MARGIN", period="FY2023-24", low=60, high=65, unit="percent"
    )
    # The FY25 target again in a later call: listed, not counted twice.
    _guidance(
        db,
        isin,
        doc,
        metric="EBITDA_MARGIN",
        period="FY 25",
        low=m25 - 1,
        high=m25 + 1,
        unit="percent",
        stated_on=date(2024, 8, 10),
    )
    _guidance(
        db, isin, doc, metric="REVENUE_GROWTH", period="FY28", low=10, high=12, unit="percent"
    )
    _guidance(db, isin, doc, metric="OTHER", period="FY25", low=1, high=1, unit="ratio")
    # Not usable: unverified, rejected, or stated after as_of.
    _guidance(
        db,
        isin,
        doc,
        metric="EBITDA_MARGIN",
        period="FY24",
        low=1,
        high=2,
        unit="percent",
        status="EXTRACTED",
    )
    _guidance(
        db,
        isin,
        doc,
        metric="EBITDA_MARGIN",
        period="FY24",
        low=1,
        high=2,
        unit="percent",
        status="REJECTED",
    )
    _guidance(
        db,
        isin,
        doc,
        metric="EBITDA_MARGIN",
        period="FY24",
        low=1,
        high=2,
        unit="percent",
        stated_on=AS_OF + timedelta(days=1),
    )

    pack = build_pack(db, isin, AS_OF)
    g = pack.data["mgmt"]["guidance"]
    assert (g["targets"], g["hits"], g["misses"]) == (2, 1, 1)
    assert (g["margin_targets"], g["margin_hits"]) == (2, 1)
    assert (g["restated"], g["pending"], g["not_computable"], g["human_reviewed"]) == (1, 1, 1, 1)
    assert g["since"] == "FY24"
    assert len(g["rows"]) == 5
    met = next(r for r in g["rows"].values() if r["period"] == "FY25" and r["outcome"] == "MET")
    assert met["actual"] == pytest.approx(round(m25, 2))
    assert met["status"] == "HUMAN_REVIEWED"
    assert met["source_url"].startswith("https://ir.synthetic")

    idx = pack.index()
    assert idx.numbers["mgmt.guidance.margin_hits"] == 1.0
    assert idx.numbers["mgmt.guidance.margin_targets"] == 2.0
    assert "https://ir.synthetic.example.com/q4fy24.pdf" in idx.urls
    assert pack.token_estimate < datapack.MAX_PACK_TOKENS
    assert pack.data["factors"]["percentile"]
    assert pack.data["price"]["close_rs"] > 0
    fy = pack.data["financials"]["annual"]
    assert list(fy)[-1] == "FY26" and len(fy) <= 5
    assert "revenue_yoy_pct" in fy["FY26"]
    assert len(pack.data["financials"]["quarterly"]) == 8
    assert list(pack.data["financials"]["quarterly"])[-1] == "Q2FY27"  # published 9 Nov
    assert "promoter_pct" not in pack.data["financials"]["quarterly"]["Q2FY27"]
    assert "promoter_pct" in pack.data["shareholding"]["Q2FY27"]


@pytest.mark.integration
def test_pack_is_point_in_time(db: Conn, market: list[str]) -> None:
    isin = market[1]
    before = build_pack(db, isin, AS_OF)
    # A restatement published after as_of must not change today's pack.
    later = datetime.combine(AS_OF + timedelta(days=2), time(10), tzinfo=UTC)
    db.execute(
        "INSERT INTO fundamentals (isin, period_end, period_type, statement, field, value, unit,"
        " available_from, source) VALUES (%s, '2026-03-31', 'FY', 'PL', 'revenue', 1, 'paise', "
        "%s, 'restated')",
        (isin, later),
    )
    db.execute(
        "INSERT INTO filings (isin, filed_at, category, title, url, source) VALUES "
        "(%s, %s, 'Results', 'Future filing', 'https://www.bseindia.com/future.pdf', 't')",
        (isin, later),
    )
    after = build_pack(db, isin, AS_OF)
    assert after.sha256 == before.sha256
    # Sep-quarter results are published on 9 Nov: not visible on 5 Nov.
    nov5 = build_pack(db, isin, date(2026, 11, 5))
    assert list(nov5.data["financials"]["quarterly"])[-1] == "Q1FY27"
    # An earlier as_of sees fewer periods.
    early = build_pack(db, isin, date(2025, 6, 1))
    assert "FY26" not in early.data["financials"]["annual"]
    assert early.data["meta"]["as_of"] == "2025-06-01"
    # ...and the restatement shows once it is public.
    restated = build_pack(db, isin, AS_OF + timedelta(days=3))
    assert restated.data["financials"]["annual"]["FY26"]["revenue_cr"] == 0.0


@pytest.mark.integration
def test_pack_hash_is_stable_and_storage_append_only(db: Conn, market: list[str]) -> None:
    isin = market[0]
    a, b = build_pack(db, isin, AS_OF), build_pack(db, isin, AS_OF)
    assert a.sha256 == b.sha256 and a.text == b.text
    store_pack(db, a)
    store_pack(db, b)
    assert db.execute("SELECT count(*) FROM council_packs").fetchone() == (1,)
    db.execute(
        "INSERT INTO llm_usage (purpose, model_requested, batch, cost_usd) "
        "VALUES ('t', 'claude-haiku-5-5', false, 0.01)"
    )
    for sql in (
        "UPDATE council_packs SET token_estimate = 0",
        "DELETE FROM council_packs",
        "TRUNCATE council_packs CASCADE",
        "TRUNCATE llm_usage",
        "UPDATE llm_usage SET cost_usd = 0",
        "DELETE FROM llm_usage",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(sql)
    # The auditor-resignation event from the synthetic market is in the pack.
    assert any(e["type"] == "AUDITOR_RESIGNATION" for e in a.data["governance"]["events"].values())


@pytest.mark.integration
def test_pack_trims_lists_then_refuses(
    db: Conn, market: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    isin = market[1]
    for k in range(30):
        db.execute(
            "INSERT INTO news_items (url, title, feed, published_at, isin) "
            "VALUES (%s, %s, 'f', %s, %s)",
            (
                f"https://news.example.com/{k}",
                "Headline " * 40,
                datetime.combine(AS_OF - timedelta(days=k), time(9), tzinfo=UTC),
                isin,
            ),
        )
    full = build_pack(db, isin, AS_OF)
    assert len(full.data["news"]["items"]) == 30
    monkeypatch.setattr(datapack, "MAX_PACK_TOKENS", full.token_estimate - 2000)
    trimmed = build_pack(db, isin, AS_OF)
    assert 0 < len(trimmed.data["news"]["items"]) < 30
    newest = max(i["date"] for i in trimmed.data["news"]["items"].values())
    assert newest == AS_OF.isoformat()  # the oldest went first
    monkeypatch.setattr(datapack, "MAX_PACK_TOKENS", 1000)
    with pytest.raises(PackTooLarge):
        build_pack(db, isin, AS_OF)


@pytest.mark.integration
def test_unknown_isin(db: Conn) -> None:
    with pytest.raises(ValueError, match="unknown ISIN"):
        build_pack(db, "INE999Z01019", AS_OF)


# --- Pack v2 (Phase 4): peers, industry, base rates, indices, calendar ---------------------


@pytest.fixture
def wide(db: Conn) -> list[str]:
    """Six companies per industry: enough for peers and 20+ for the base rates."""
    isins = seed_market(db, per_industry=6)
    run_screen(db, AS_OF)
    return isins


@pytest.mark.integration
def test_pack_peers_are_the_nearest_in_market_cap(db: Conn, wide: list[str]) -> None:
    isin = wide[1]  # cement
    pack = build_pack(db, isin, AS_OF)
    assert pack.data["meta"]["pack_version"] == 2
    peers = pack.data["peers"]
    assert (peers["basis"], peers["group"]) == ("industry", "Cement")
    assert len(peers["companies"]) == 5 and isin not in peers["companies"]
    mcaps: dict[str, int] = dict(
        db.execute(
            "SELECT isin, mcap_paise FROM screen_inputs WHERE industry = 'Cement' "
            "AND mcap_paise IS NOT NULL"
        ).fetchall()
    )
    mine = mcaps.pop(isin)
    nearest = sorted(mcaps, key=lambda i: (abs(math.log(mcaps[i] / mine)), i))[:5]
    assert list(peers["companies"]) == nearest
    first = peers["companies"][nearest[0]]
    assert first["latest_fy"] == "FY26" and "ttm_ebitda_margin_pct" in first
    assert first["mcap_cr"] == round(mcaps[nearest[0]] / 1e9, 2)
    assert first["pe_ttm"] == round(first["mcap_cr"] / first["ttm_pat_cr"], 2)
    assert set(first["factors"]) <= {
        "revenue_cagr_3y",
        "revenue_yoy_ttm",
        "eps_cagr_3y",
        "roce",
        "roe",
        "ev_ebitda",
        "pb",
        "debt_equity",
        "mom_12_1",
    }
    # Every peer number is citable by its dotted path.
    idx = pack.index()
    assert idx.numbers[f"peers.companies.{nearest[0]}.mcap_cr"] == first["mcap_cr"]


@pytest.mark.integration
def test_pack_industry_aggregates_are_computed_from_raw_rows(db: Conn, wide: list[str]) -> None:
    isin = wide[1]
    ind = build_pack(db, isin, AS_OF).data["industry"]
    # Six cement companies is below the 10-company group size: the sector is used.
    assert (ind["basis"], ind["group"], ind["companies"]) == ("sector", "Materials", 6)
    assert {"roce", "revenue_cagr_3y", "mom_12_1"} <= set(ind["median"])
    assert 0 <= ind["share_above_200dma_pct"] <= 100
    quarters = ind["quarterly"]
    assert len(quarters) == 8 and list(quarters)[-1] == "Q2FY27"
    rows = db.execute(
        "SELECT f.field, sum(f.value) FROM fundamentals f JOIN securities s USING (isin) "
        "WHERE s.sector = 'Materials' AND f.period_type = 'Q' AND f.period_end = '2026-09-30' "
        "AND f.field IN ('revenue', 'ebitda') GROUP BY f.field"
    ).fetchall()
    totals = {f: float(v) for f, v in rows}
    assert quarters["Q2FY27"]["ebitda_margin_pct"] == round(
        totals["ebitda"] / totals["revenue"] * 100, 2
    )
    prior = db.execute(
        "SELECT sum(f.value) FROM fundamentals f JOIN securities s USING (isin) "
        "WHERE s.sector = 'Materials' AND f.period_type = 'Q' AND f.period_end = '2025-09-30' "
        "AND f.field = 'revenue'"
    ).fetchone()
    assert prior is not None
    assert quarters["Q2FY27"]["same_company_revenue_yoy_pct"] == round(
        (totals["revenue"] / float(prior[0]) - 1) * 100, 2
    )


@pytest.mark.integration
def test_pack_base_rates_and_indices(db: Conn, wide: list[str]) -> None:
    data = build_pack(db, wide[1], AS_OF).data
    br = data["base_rates"]["revenue_cagr_3y"]
    values = [
        float(v)
        for (v,) in db.execute(
            "SELECT value FROM factor_values WHERE factor = 'revenue_cagr_3y'"
        ).fetchall()
    ]
    assert br["companies"] == len(values) >= 20
    shares = [br[f"share_at_least_{t}_pct"] for t in (0, 5, 10, 15, 20, 25, 30, 40)]
    assert shares == sorted(shares, reverse=True)
    assert br["share_at_least_10_pct"] == round(sum(v >= 10 for v in values) / len(values) * 100, 1)
    nifty = data["indices"]["NIFTY_500"]
    closes = [
        float(c)
        for (c,) in db.execute(
            "SELECT close FROM index_prices WHERE index_code = 'NIFTY 500' AND trade_date <= %s "
            "ORDER BY trade_date",
            (AS_OF,),
        ).fetchall()
    ]
    assert nifty["return_12m_pct"] == round((closes[-1] / closes[-253] - 1) * 100, 2)
    assert data["price"]["pe_latest_fy"] > 0
    assert "fcf_cr" in data["financials"]["annual"]["FY26"]


@pytest.mark.integration
def test_pack_calendar_is_point_in_time(db: Conn, wide: list[str]) -> None:
    isin = wide[1]
    known = datetime.combine(AS_OF - timedelta(days=5), time(10), tzinfo=UTC)
    later = datetime.combine(AS_OF + timedelta(days=1), time(10), tzinfo=UTC)
    for ex, avail, cash in (
        (AS_OF + timedelta(days=10), known, 850),
        (AS_OF + timedelta(days=20), later, 900),
        (AS_OF - timedelta(days=3), known, 700),
    ):
        db.execute(
            "INSERT INTO corporate_actions (isin, action_type, ex_date, cash_paise_per_share, "
            "source, available_from) VALUES (%s, 'DIVIDEND', %s, %s, 'test', %s)",
            (isin, ex, cash, avail),
        )
    cal = build_pack(db, isin, AS_OF).data["calendar"]
    [action] = cal["corporate_actions"].values()  # past ex-dates and later news excluded
    assert action == {
        "type": "DIVIDEND",
        "ex_date": (AS_OF + timedelta(days=10)).isoformat(),
        "dividend_rs_per_share": 8.5,
    }
    res = cal["results"]
    assert (res["last_quarter"], res["next_quarter"], res["next_due_by"]) == (
        "Q2FY27",
        "Q3FY27",
        "2027-02-14",
    )
    assert "overdue" not in res
    # On 5 Nov the September quarter isn't out yet, and its 14 Nov deadline is still ahead.
    early = build_pack(db, isin, date(2026, 11, 5)).data["calendar"]["results"]
    assert (early["last_quarter"], early["next_due_by"]) == ("Q1FY27", "2026-11-14")
