import numpy as np
import pandas as pd
import pytest
import requests

from screeners.helpers import (
    _drop_trailing_empty_row,
    _fetch_with_retry,
    _finviz_filter_param,
    compute_momentum,
    fix_finviz_tickers,
    get_finviz_tickers,
    now_utc_iso,
)


# --- fix_finviz_tickers ---
# The scraper sometimes doubles the leading letter ("ZYME" -> "ZZYME"); the
# helper strips only when a majority of the scrape shows the doubling, and
# leaves clean scrapes untouched.

def test_fix_finviz_tickers_strips_when_majority_doubled():
    # In a duplicated scrape even a clean-looking "AAPL" is treated as doubled.
    assert fix_finviz_tickers(["ZZYME", "AAAPL", "MMMM", "AAPL"]) == ["ZYME", "AAPL", "MMM", "APL"]


def test_fix_finviz_tickers_leaves_clean_scrape_untouched():
    # Only a couple of real double-letter tickers (AA, AAOI) -- no stripping.
    assert fix_finviz_tickers(["AAOI", "AAON", "AAPL", "ABBV", "ABNB", "ABT"]) == ["AAOI", "AAON", "AAPL", "ABBV", "ABNB", "ABT"]


def test_fix_finviz_tickers_empty_list():
    assert fix_finviz_tickers([]) == []


def test_fix_finviz_tickers_single_char_tickers_kept():
    assert fix_finviz_tickers(["A", "F", "T"]) == ["A", "F", "T"]


# --- get_finviz_tickers (new-markup parsing, mocked HTTP) ---

def _page_html(tickers, total):
    cells = "".join(
        f'<div class="fv-table_cell" data-column-id="ticker" role="gridcell"'
        f' data-ticker="{t}">{t}</div>'
        for t in tickers
    )
    return f'<html><script>var x = {{"totalCount": {total}}};</script><div>{cells}</div></html>'


class _FakeResponse:
    def __init__(self, text, status_code=200, headers=None):
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error", response=self)


class _FakeSession:
    def __init__(self, pages):
        self._pages = pages
        self.calls = []
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        return _FakeResponse(self._pages[params["r"]])


def _patch_session(monkeypatch, pages):
    import screeners.helpers as h
    fake = _FakeSession(pages)
    monkeypatch.setattr(h, "_new_finviz_session", lambda: fake)
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    return fake


def test_get_finviz_tickers_parses_data_ticker_attributes(monkeypatch):
    pages = {1: _page_html(["AAPL", "MSFT"], 2)}
    _patch_session(monkeypatch, pages)
    result = get_finviz_tickers({"Country": "USA"})
    assert result == ["AAPL", "MSFT"]


def test_get_finviz_tickers_paginates_until_total(monkeypatch):
    pages = {
        1: _page_html([f"T{i:03d}" for i in range(20)], 25),
        21: _page_html([f"T{i:03d}" for i in range(20, 25)], 25),
    }
    fake = _patch_session(monkeypatch, pages)
    result = get_finviz_tickers({"Country": "USA"})
    assert len(result) == 25
    assert [c["r"] for c in fake.calls] == [1, 21]


def test_get_finviz_tickers_raises_on_empty(monkeypatch):
    pages = {1: _page_html([], 0)}
    _patch_session(monkeypatch, pages)
    with pytest.raises(RuntimeError):
        get_finviz_tickers({"Country": "USA"})


def test_finviz_filter_param_builds_codes():
    param = _finviz_filter_param({
        "Market Cap.": "+Large (over $10bln)",
        "Price": "Over $20",
        "Average Volume": "Over 500K",
        "Country": "USA",
    })
    assert param == "cap_largeover,sh_price_o20,sh_avgvol_o500,geo_usa"


# --- _fetch_with_retry ---

class _FlakySession:
    """Session.get returns the queued outcomes in order: an Exception to
    raise, or a _FakeResponse to return."""

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.calls = 0
        self.headers = {}

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def test_fetch_with_retry_succeeds_after_transient_failures(monkeypatch):
    import screeners.helpers as h
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    session = _FlakySession([
        requests.ConnectionError("Remote end closed connection"),
        requests.ConnectionError("Response ended prematurely"),
        _FakeResponse("ok"),
    ])
    resp = _fetch_with_retry(session, "https://example.com", params={})
    assert resp.text == "ok"
    assert session.calls == 3


def test_fetch_with_retry_raises_after_exhausting_attempts(monkeypatch):
    import screeners.helpers as h
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    session = _FlakySession([requests.ConnectionError("down")] * 6)
    with pytest.raises(requests.ConnectionError):
        _fetch_with_retry(session, "https://example.com", params={})
    assert session.calls == 5  # 1 initial + 4 retries (~8 min window)


def test_fetch_with_retry_retries_403_then_succeeds(monkeypatch):
    import screeners.helpers as h
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    session = _FlakySession([
        _FakeResponse("forbidden", status_code=403),
        _FakeResponse("ok"),
    ])
    resp = _fetch_with_retry(session, "https://example.com", params={})
    assert resp.text == "ok"
    assert session.calls == 2


def test_fetch_with_retry_does_not_retry_404(monkeypatch):
    import screeners.helpers as h
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    session = _FlakySession([_FakeResponse("missing", status_code=404)])
    with pytest.raises(requests.HTTPError):
        _fetch_with_retry(session, "https://example.com", params={})
    assert session.calls == 1


def test_get_finviz_tickers_retries_failed_first_page(monkeypatch):
    pages = {1: _page_html(["AAPL", "MSFT"], 2)}
    flaky = _FlakySession([
        requests.ConnectionError("Remote end closed connection"),
        _FakeResponse(pages[1]),
    ])
    import screeners.helpers as h
    monkeypatch.setattr(h, "_new_finviz_session", lambda: flaky)
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    result = get_finviz_tickers({"Country": "USA"})
    assert result == ["AAPL", "MSFT"]
    assert flaky.calls == 2


# --- curl_cffi impersonation + Cloudflare diagnostics (Dec 2026 fix) ---

def test_new_finviz_session_impersonates_chrome():
    import screeners.helpers as h
    session = h._new_finviz_session()
    assert session.impersonate == "chrome"
    assert session.headers.get("Referer") == "https://finviz.com/"
    # No explicit User-Agent: impersonation supplies its own, consistent
    # with the Chrome TLS handshake it presents.
    assert "User-Agent" not in session.headers


def test_fetch_with_retry_retries_curl_cffi_errors(monkeypatch):
    import screeners.helpers as h
    from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    session = _FlakySession([
        CurlConnectionError("connection reset"),
        CurlConnectionError("connection reset"),
        _FakeResponse("ok"),
    ])
    resp = _fetch_with_retry(session, "https://example.com", params={})
    assert resp.text == "ok"
    assert session.calls == 3


def test_fetch_with_retry_surfaces_cloudflare_detail(monkeypatch):
    import screeners.helpers as h
    monkeypatch.setattr(h.time, "sleep", lambda s: None)
    body = "<html><body>Error code: 1010<br>What happened?</body></html>"
    session = _FlakySession([
        _FakeResponse(body, status_code=403, headers={"cf-ray": "abc123-IAD"})
    ] * 6)
    with pytest.raises(requests.HTTPError) as excinfo:
        _fetch_with_retry(session, "https://example.com", params={})
    assert "1010" in str(excinfo.value)
    assert "abc123-IAD" in str(excinfo.value)
    assert session.calls == 5


def test_retry_window_spans_about_eight_minutes():
    import screeners.helpers as h
    assert h._FINVIZ_RETRY_DELAYS == (30, 60, 120, 240)
    assert sum(h._FINVIZ_RETRY_DELAYS) == 450  # ~7.5 min of sleeps + requests


def _make_price_df(tickers, n_days=200):
    dates = pd.date_range("2025-01-01", periods=n_days)
    np.random.seed(42)
    return pd.DataFrame(
        {t: 100 * (1 + np.random.randn(n_days) * 0.01).cumprod() for t in tickers},
        index=dates,
    )


def test_compute_momentum_columns():
    data = _make_price_df(["AAA", "BBB"])
    result = compute_momentum(data)
    assert list(result.columns) == ["1M", "3M", "6M", "9M", "avg_rank"]


def test_compute_momentum_index_is_tickers():
    data = _make_price_df(["AAA", "BBB"])
    result = compute_momentum(data)
    assert set(result.index) == {"AAA", "BBB"}


def test_compute_momentum_avg_rank_between_0_and_1():
    data = _make_price_df(["AAA", "BBB", "CCC"])
    result = compute_momentum(data)
    assert result["avg_rank"].between(0, 1).all()


def test_compute_momentum_higher_return_gets_higher_rank():
    # AAA doubles each period, BBB stays flat — AAA should rank higher
    n = 200
    dates = pd.date_range("2025-01-01", periods=n)
    data = pd.DataFrame(
        {
            "AAA": [100 * (1.001**i) for i in range(n)],
            "BBB": [100.0] * n,
        },
        index=dates,
    )
    result = compute_momentum(data)
    assert result.loc["AAA", "avg_rank"] > result.loc["BBB", "avg_rank"]


def test_compute_momentum_raises_on_short_history():
    data = _make_price_df(["AAA"], n_days=100)
    with pytest.raises(ValueError, match="too short"):
        compute_momentum(data)


# --- _drop_trailing_empty_row ---
# Yahoo appends a placeholder row for "today" with no close yet before the
# market opens; this must be stripped or every .iloc[-1] downstream sees NaN.
# In practice the row is rarely 100% NaN (a handful of tickers often already
# carry a value), so the drop uses a majority threshold rather than requiring
# every column to be NaN.

def test_drop_trailing_empty_row_removes_fully_nan_last_row():
    close = pd.DataFrame({"AAA": [1.0, 2.0, np.nan], "BBB": [3.0, 4.0, np.nan]})
    high = pd.DataFrame({"AAA": [1.5, 2.5, np.nan], "BBB": [3.5, 4.5, np.nan]})
    close_out, high_out = _drop_trailing_empty_row(close, high)
    assert len(close_out) == 2
    assert len(high_out) == 2


def test_drop_trailing_empty_row_removes_multiple_trailing_nan_rows():
    close = pd.DataFrame({"AAA": [1.0, 2.0, np.nan, np.nan]})
    high = pd.DataFrame({"AAA": [1.5, 2.5, np.nan, np.nan]})
    close_out, _ = _drop_trailing_empty_row(close, high)
    assert len(close_out) == 2


def test_drop_trailing_empty_row_keeps_partial_nan_last_row():
    # Only some tickers missing the last day (real data gap, not a
    # universal placeholder) -- must not be stripped.
    close = pd.DataFrame({"AAA": [1.0, 2.0, 3.0], "BBB": [3.0, 4.0, np.nan]})
    high = pd.DataFrame({"AAA": [1.5, 2.5, 3.5], "BBB": [3.5, 4.5, np.nan]})
    close_out, high_out = _drop_trailing_empty_row(close, high)
    assert len(close_out) == 3
    assert len(high_out) == 3


def test_drop_trailing_empty_row_handles_empty_input():
    close = pd.DataFrame()
    high = pd.DataFrame()
    close_out, high_out = _drop_trailing_empty_row(close, high)
    assert close_out.empty
    assert high_out.empty


def test_drop_trailing_empty_row_removes_majority_nan_last_row():
    # 8 of 10 tickers missing "today" -- realistic pre-market shape, not
    # literally every column NaN.
    cols = {f"T{i}": [1.0, 2.0, np.nan] for i in range(8)}
    cols.update({f"T{i}": [1.0, 2.0, 3.0] for i in range(8, 10)})
    close = pd.DataFrame(cols)
    high = close * 1.01
    close_out, high_out = _drop_trailing_empty_row(close, high)
    assert len(close_out) == 2
    assert len(high_out) == 2


def test_drop_trailing_empty_row_keeps_minority_nan_last_row():
    # Only 2 of 10 tickers missing "today" -- isolated per-ticker gaps, not
    # a pre-market placeholder; must not be stripped.
    cols = {f"T{i}": [1.0, 2.0, 3.0] for i in range(8)}
    cols.update({f"T{i}": [1.0, 2.0, np.nan] for i in range(8, 10)})
    close = pd.DataFrame(cols)
    high = close * 1.01
    close_out, _ = _drop_trailing_empty_row(close, high)
    assert len(close_out) == 3


# --- now_utc_iso ---

def test_now_utc_iso_is_parseable_and_has_utc_offset():
    from datetime import datetime
    result = now_utc_iso()
    parsed = datetime.fromisoformat(result)
    assert parsed.utcoffset().total_seconds() == 0
