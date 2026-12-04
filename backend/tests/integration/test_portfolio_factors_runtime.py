"""The runtime fills the portfolio factors: the sector of a US stock from the SEC filing index (its SIC code), betas from
stored daily bars once the beta limit is on, and the risk engine reads them."""
from app.market_data.quality import DataKind
from app.market_data.sources import Dataset
from tests.integration.test_entry_filters import STOCK, filings, with_stock
from tests.integration.test_opportunities import rt  # noqa: F401  (fixture)


def test_the_sec_industry_code_gives_the_sector_and_stored_daily_bars_give_the_beta(rt):
    with_stock(rt)
    frame = filings([("10-Q", "", "2026-11-01 21:00")])

    def fetch(cik, tk, ua):
        out = frame.assign(accession=["a0"])
        out.attrs.update(sic="3674", sic_description="Semiconductors & Related Devices")
        return out

    rt.company.fetch_tickers = lambda ua: {"ACME": {"cik": "0000000001", "title": "Acme"}}
    rt.company.fetch_filings = fetch
    rt.company.fetch_facts = lambda cik, tk, ua, acc: frame.iloc[:0].assign(concept=[], unit=[], value=[], period_start=[], period_end=[])
    rt.company.refresh_sec([STOCK], rt.clock())
    assert rt.company.sic("ACME") == "3674"

    out = rt.factors_refresh([STOCK])
    assert rt.portfolio.sectors[STOCK] == "Technology" and out["factor_betas"] == "beta limit off"
    assert rt.engine._risk_state(rt.clock()).sectors[STOCK] == "Technology"

    rt.user_settings.risk = rt.user_settings.risk.model_copy(update={"max_beta_exposure": 1.0, "beta_benchmarks": ["ETF:SPY"]})
    assert rt.factors_refresh([STOCK])["factor_benchmarks_without_daily_bars"] == ["ETF:SPY"]   # said, not hidden
    rt.add_instruments(["SPY"], "US", "etf", "admin")
    with rt.db.session() as s:
        rt.store.save(s, "ETF:SPY", "1d", Dataset(rt.test_bars, DataKind.HISTORICAL, "test"))
    rt.factors_refresh([STOCK])
    assert abs(rt.portfolio.betas[STOCK]["ETF:SPY"] - 1.0) < 1e-9     # the same price history: beta 1
