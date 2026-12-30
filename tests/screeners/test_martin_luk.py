import pandas as pd

from screeners.martin_luk import _parse_candidate_rows, _prefilter, _screen


def _frame(closes, range_pct=0.03, last_open=None):
    """OHLCV frame from a close series. High/low straddle the close by
    range_pct (so ATR(5)/price ~= 2*range_pct); open is the prior close
    unless last_open overrides the final bar's open."""
    opens = [closes[0]] + closes[:-1]
    if last_open is not None:
        opens[-1] = last_open
    return pd.DataFrame({
        "Open": opens,
        "High": [c * (1 + range_pct) for c in closes],
        "Low": [c * (1 - range_pct) for c in closes],
        "Close": closes,
        "Volume": [1_000_000] * len(closes),
    })


def _uptrend(n=80, start=100.0, step=0.01):
    closes = [start]
    for _ in range(n - 1):
        closes.append(closes[-1] * (1 + step))
    return closes


_META = {"Price": 200.0, "Volume": 1_000_000.0, "AvgVolume": 1_000_000.0,
         "MarketCap": 5e9}


def test_parse_candidate_rows():
    html = """
    <div class="fv-table_cell" role="gridcell" data-column-id="row">1</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="ticker" data-ticker="AAPL">AAPL</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="marketCap">3.50T</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="price">250.10</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="change">1.23%</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="volume">40,000,000</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="averageVolume">55,000,000</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="row">2</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="ticker" data-ticker="XRX">XRX</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="marketCap">210.00M</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="price">1.77</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="change">35.11%</div>
    <div class="fv-table_cell" role="gridcell" data-column-id="volume">84,700,000</div>
    """
    rows = _parse_candidate_rows(html)
    assert [r["Ticker"] for r in rows] == ["AAPL", "XRX"]
    assert rows[0]["MarketCap"] == 3.50e12
    assert rows[1]["Price"] == 1.77
    assert rows[1]["Volume"] == 84_700_000
    assert rows[0]["AvgVolume"] == 55_000_000


def test_prefilter_cap_and_dollar_volume():
    records = [
        {"Ticker": "KEEP", "MarketCap": 5e9, "Price": 100.0, "Volume": 1e6,
         "AvgVolume": 1e6},
        {"Ticker": "SMALLCAP", "MarketCap": 90e6, "Price": 100.0, "Volume": 1e6,
         "AvgVolume": 1e6},
        {"Ticker": "THIN", "MarketCap": 5e9, "Price": 10.0, "Volume": 1e6,
         "AvgVolume": 1e6},  # $10M typical dollar volume
        {"Ticker": "NODATA", "MarketCap": None, "Price": 100.0, "Volume": 1e6,
         "AvgVolume": 1e6},
    ]
    assert list(_prefilter(records)) == ["KEEP"]


def test_prefilter_premarket_volume_does_not_kill_liquid_names():
    # Dec 30, 2026 morning run: premarket Finviz volume is near zero, so
    # price x current volume failed every name and the section went
    # empty. Dollar volume must use average volume (typical day).
    records = [
        {"Ticker": "LIQUID", "MarketCap": 5e9, "Price": 100.0,
         "Volume": 2_000, "AvgVolume": 1e6},
    ]
    assert list(_prefilter(records)) == ["LIQUID"]


def test_screen_leading_bucket():
    closes = _uptrend()
    closes[-1] = closes[-2] * 1.02  # close 2% above the open (= prior close)
    rows = _screen({"LEAD": _frame(closes)}, {"LEAD": _META}, None)
    assert len(rows) == 1
    row = rows[0]
    assert row["bucket"] == "leading"
    assert row["change"] == "+2.00%"
    assert row["chg_open"] == "+2.00%"
    assert row["aligned"] is True
    assert row["rs_1m"] is None  # no SPY supplied
    assert row["dollar_volume"] == "$200M"


def test_screen_mediocre_bucket():
    closes = _uptrend()
    # Three down days: below the 9 EMA, still well above 21/50.
    for i in (-3, -2, -1):
        closes[i] = closes[i - 1] * 0.98
    rows = _screen({"MED": _frame(closes)}, {"MED": _META}, None)
    assert len(rows) == 1
    assert rows[0]["bucket"] == "mediocre"
    assert rows[0]["chg_open"] == "-2.00%"


def test_screen_excludes_low_volatility():
    closes = _uptrend()
    closes[-1] = closes[-2] * 1.02
    rows = _screen({"CALM": _frame(closes, range_pct=0.005)},
                   {"CALM": _META}, None)
    assert rows == []


def test_screen_excludes_flat_change_from_open():
    closes = _uptrend()
    # Gap up then flat: change % is +2% but close == open.
    rows = _screen({"FLAT": _frame(closes, last_open=closes[-1])},
                   {"FLAT": _META}, None)
    assert rows == []


def test_screen_excludes_below_ema50():
    closes = _uptrend(step=-0.01)
    closes[-1] = closes[-2] * 1.02
    rows = _screen({"DOWN": _frame(closes)}, {"DOWN": _META}, None)
    assert rows == []


def test_screen_sorted_by_change_descending_and_rs():
    big = _uptrend()
    big[-1] = big[-2] * 1.05
    small = _uptrend()
    small[-1] = small[-2] * 1.01
    spy = pd.Series(_uptrend(step=0.001))
    rows = _screen(
        {"SMALL": _frame(small), "BIG": _frame(big)},
        {"SMALL": _META, "BIG": _META},
        spy,
    )
    assert [r["ticker"] for r in rows] == ["BIG", "SMALL"]
    assert rows[0]["rs_1m"].startswith("+")


def test_filters_include_volatility_prefilter():
    # Finviz volatility-week > 3% pre-filter (Sakshar approved Dec 29,
    # 2026) cuts candidates ~750 -> ~270; exact ATR(5) > 3.5% still
    # applies locally in _screen.
    from screeners.martin_luk import _FILTERS

    assert "ta_volatility_wo3" in _FILTERS


def test_screen_near_ema_flag_both():
    # Flat base, small pop: close sits within 2% of both the 9 and 21 EMA.
    closes = [100.0] * 79 + [101.0]
    rows = _screen({"NEAR": _frame(closes, last_open=100.0)},
                   {"NEAR": _META}, None)
    assert len(rows) == 1
    assert rows[0]["near_ema"] == ["9", "21"]
    assert rows[0]["vs_ema9"].startswith("+0.")


def test_screen_near_ema_flag_21_only():
    # Uptrend then a pullback landing on the 21 EMA, well below the 9.
    closes = _uptrend(79)
    ema21_prev = float(pd.Series(closes).ewm(span=21, adjust=False).mean().iloc[-1])
    final = ema21_prev * 1.005
    closes.append(final)
    rows = _screen({"PULL": _frame(closes, last_open=final / 1.01)},
                   {"PULL": _META}, None)
    assert len(rows) == 1
    assert rows[0]["bucket"] == "mediocre"
    assert rows[0]["near_ema"] == ["21"]


def test_screen_near_ema_flag_none_when_extended():
    closes = _uptrend()
    closes[-1] = closes[-2] * 1.02
    rows = _screen({"LEAD": _frame(closes)}, {"LEAD": _META}, None)
    assert rows[0]["near_ema"] == []
