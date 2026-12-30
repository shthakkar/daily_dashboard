"""Martin Luk leading/mediocre screener (Sakshar's ask, 2026-12-29).

Filters (Sakshar's version of Luk's published TradingView scan): US,
market cap > $100M, price > 50 EMA, price >= 21 EMA, volatility 1W
> 3.5%, price x volume > $50M, change from open outside -0.5%..+0.5%.
Sorted by change % descending. Luk's core scan has no 50 EMA or
change-from-open filter; those are Sakshar's additions.

Definitions: EMAs on daily closes (ewm span, adjust=False). Volatility
1W = ATR(5) / price (average daily true range over the last 5 sessions,
as % of price). Change from open = (close - open) / open for the latest
session. RS 1M = 1-month return minus SPY's.

Buckets follow Luk's watchlists: Leading = still respecting the 9 EMA
(long candidates); Mediocre = slipped below the 9 EMA (losing momentum).
Lagging (below the 50 EMA) is empty by construction -- the scan itself
requires price above the 50 EMA, and Luk's lagging list is built by
tracking former leaders breaking down over time, not from one scan.

Candidate fetch: a Finviz server-side pre-filter (cap > $50M, USA, avg
volume > 500K, price above SMA20 + SMA50, volatility week > 3%) narrows
~2,100 names to ~270; the exact > $100M cap and > $50M dollar-volume
filters then apply locally, and Yahoo OHLCV is downloaded only for
survivors. The SMA pre-filter approximates the EMA filters -- a name
above its EMA50 but below its SMA50 would be missed, which is rare. The
volatility pre-filter (added Dec 29, 2026 at Sakshar's approval to cut
run time) approximates the ATR(5) > 3.5% filter with Finviz's own
volatility-week measure at a looser 3% threshold -- a borderline name
whose Finviz volatility reads <= 3% while its ATR(5) exceeds 3.5% would
be missed. Pacing is 2s/page: a 107-page burst at 1s/page tripped a
Cloudflare 403 from the VM on Dec 29, 2026, while 38 pages at 2s/page
went through clean.
"""
import re
import time
from datetime import date

import pandas as pd
from bs4 import BeautifulSoup

from screeners.helpers import (
    _fetch_with_retry,
    _new_finviz_session,
    download_prices,
    fix_finviz_tickers,
    now_utc_iso,
)
from screeners.news_movers import _fmt_pct, _fmt_price, _parse_number

_FILTERS = ("cap_microover,geo_usa,sh_avgvol_o500,ta_sma50_pa,ta_sma20_pa,"
            "ta_volatility_wo3")
_COLUMNS_PARAM = "0,1,6,65,66,67,63"  # row, ticker, marketCap, price, change, volume, averageVolume
_PAGE_SIZE = 20
_PAGE_DELAY_SECONDS = 2

_MIN_MARKET_CAP = 100e6
_MIN_DOLLAR_VOLUME = 50e6
_MIN_VOL_1W_PCT = 3.5
_MIN_ABS_CHG_OPEN_PCT = 0.5
_MIN_BARS = 55  # EMA50 warmup + prior close for change %
# Luk's entry is the first pullback into the rising 9/21 EMA; flag names
# whose close sits within this distance of either EMA as in the pullback
# zone (Sakshar's ask, Dec 30, 2026).
_NEAR_EMA_PCT = 2.0


def _fmt_dollar_volume(v: float) -> str:
    if v >= 1e9:
        return f"${v / 1e9:.1f}B"
    return f"${v / 1e6:.0f}M"


def _parse_market_cap(text: str) -> float | None:
    # Finviz shows trillion-dollar caps with a T suffix, which
    # news_movers._parse_number (K/M/B only) would drop to None and the
    # prefilter would silently exclude the largest names.
    s = text.strip()
    if s.endswith("T"):
        value = _parse_number(s[:-1])
        return value * 1e12 if value is not None else None
    return _parse_number(s)


def _parse_candidate_rows(html: str) -> list[dict]:
    """Parse one page of the Finviz custom-view grid (see news_movers)."""
    soup = BeautifulSoup(html, "html.parser")
    cells = soup.find_all("div", class_="fv-table_cell", attrs={"role": "gridcell"})
    records = []
    row: dict = {}
    for cell in cells:
        col = cell.get("data-column-id")
        if col == "row":
            if row:
                records.append(row)
            row = {}
        elif col == "ticker":
            row["Ticker"] = cell.get("data-ticker") or cell.get_text(strip=True)
            row["_from_text"] = not cell.get("data-ticker")
        elif col == "marketCap":
            row["MarketCap"] = _parse_market_cap(cell.get_text(strip=True))
        elif col == "price":
            row["Price"] = _parse_number(cell.get_text(strip=True))
        elif col == "volume":
            row["Volume"] = _parse_number(cell.get_text(strip=True))
        elif col == "averageVolume":
            row["AvgVolume"] = _parse_number(cell.get_text(strip=True))
    if row:
        records.append(row)
    text_idx = [i for i, r in enumerate(records) if r.pop("_from_text", False)]
    if text_idx:
        fixed = fix_finviz_tickers([records[i]["Ticker"] for i in text_idx])
        for i, t in zip(text_idx, fixed):
            records[i]["Ticker"] = t
    return records


def _fetch_candidates() -> list[dict]:
    session = _new_finviz_session()
    records: list[dict] = []
    total = None
    r = 1
    while True:
        resp = _fetch_with_retry(
            session,
            "https://finviz.com/screener.ashx",
            params={"v": "151", "f": _FILTERS, "c": _COLUMNS_PARAM, "r": r},
        )
        html = resp.text
        if total is None:
            m = re.search(r'"totalCount"\s*:\s*(\d+)', html)
            total = int(m.group(1)) if m else 0
        page_records = _parse_candidate_rows(html)
        records.extend(page_records)
        if len(page_records) < _PAGE_SIZE or (total and len(records) >= total):
            break
        r += _PAGE_SIZE
        time.sleep(_PAGE_DELAY_SECONDS)
    if not records:
        raise RuntimeError("Finviz returned no Martin Luk candidates")
    return records


def _dollar_volume(rec: dict) -> float:
    """Typical daily dollar volume: price x average volume.

    NOT price x current volume: the morning run is premarket, when
    Finviz's volume column holds only premarket shares and every name
    fails the $50M test (Dec 30, 2026: first morning run wrote an empty
    section; afternoon verification runs had full-day volume and passed).
    """
    price = rec.get("Price") or 0
    volume = rec.get("AvgVolume") or rec.get("Volume") or 0
    return price * volume


def _prefilter(records: list[dict]) -> dict[str, dict]:
    """Exact market-cap and dollar-volume filters on Finviz row data."""
    survivors = {}
    for rec in records:
        cap, price = rec.get("MarketCap"), rec.get("Price")
        if not cap or not price:
            continue
        if cap > _MIN_MARKET_CAP and _dollar_volume(rec) > _MIN_DOLLAR_VOLUME:
            survivors[rec["Ticker"]] = rec
    return survivors


def _screen(ohlcv: dict, meta: dict[str, dict],
            spy_close: pd.Series | None) -> list[dict]:
    """Apply the exact EMA/volatility/change-from-open filters and bucket
    survivors into Leading (price >= 9 EMA) vs Mediocre (below it)."""
    spy_1m = None
    if spy_close is not None and len(spy_close) > 22:
        spy_1m = (float(spy_close.iloc[-1]) / float(spy_close.iloc[-22]) - 1) * 100

    rows = []
    for ticker, rec in meta.items():
        df = ohlcv.get(ticker)
        if df is None or len(df) < _MIN_BARS:
            continue
        close = df["Close"]
        price = float(close.iloc[-1])
        ema9 = float(close.ewm(span=9, adjust=False).mean().iloc[-1])
        ema21 = float(close.ewm(span=21, adjust=False).mean().iloc[-1])
        ema50 = float(close.ewm(span=50, adjust=False).mean().iloc[-1])
        if not (price > ema50 and price >= ema21):
            continue
        prev_close = close.shift(1)
        true_range = pd.concat([
            df["High"] - df["Low"],
            (df["High"] - prev_close).abs(),
            (df["Low"] - prev_close).abs(),
        ], axis=1).max(axis=1)
        vol_1w = float(true_range.tail(5).mean()) / price * 100
        if not vol_1w > _MIN_VOL_1W_PCT:
            continue
        today = df.iloc[-1]
        chg_open = (float(today["Close"]) - float(today["Open"])) / float(today["Open"]) * 100
        if abs(chg_open) <= _MIN_ABS_CHG_OPEN_PCT:
            continue
        change_pct = (price / float(close.iloc[-2]) - 1) * 100
        rs_1m = None
        if spy_1m is not None and len(close) > 22:
            rs_1m = (price / float(close.iloc[-22]) - 1) * 100 - spy_1m
        vs_ema9 = (price / ema9 - 1) * 100
        vs_ema21 = (price / ema21 - 1) * 100
        near_ema = [label for label, dist in
                    (("9", vs_ema9), ("21", vs_ema21))
                    if abs(dist) <= _NEAR_EMA_PCT]
        rows.append({
            "ticker": ticker,
            "bucket": "leading" if price >= ema9 else "mediocre",
            "price": _fmt_price(price),
            "change": _fmt_pct(change_pct),
            "_change_pct": change_pct,  # sort key, stripped before return
            "chg_open": _fmt_pct(chg_open),
            "vs_ema9": _fmt_pct(vs_ema9),
            "vs_ema21": _fmt_pct(vs_ema21),
            "near_ema": near_ema,
            "vol_1w": f"{vol_1w:.1f}%",
            "dollar_volume": _fmt_dollar_volume(_dollar_volume(rec)),
            "rs_1m": _fmt_pct(rs_1m) if rs_1m is not None else None,
            "aligned": bool(ema9 > ema21 > ema50),
        })
    rows.sort(key=lambda x: x["_change_pct"], reverse=True)
    for row in rows:
        del row["_change_pct"]
    return rows


def run() -> dict:
    candidates = _fetch_candidates()
    meta = _prefilter(candidates)
    print(f"Martin Luk: {len(candidates)} candidates, "
          f"{len(meta)} after cap + dollar-volume")
    if not meta:
        # Zero survivors from hundreds of candidates means the Finviz
        # data shape changed, not a quiet market. Raise so the caller
        # keeps yesterday's section instead of writing an empty one.
        raise RuntimeError(
            f"Martin Luk prefilter kept 0 of {len(candidates)} candidates")
    universe, _extras, ohlcv = download_prices(
        list(meta) + ["SPY"], period="6mo", include_ohlcv=True
    )
    spy_df = ohlcv.get("SPY")
    spy_close = spy_df["Close"] if spy_df is not None else None
    stocks = _screen(ohlcv, meta, spy_close)
    return {
        "date": date.today().isoformat(),
        "updated_at": now_utc_iso(),
        "session_date": universe.index[-1].date().isoformat(),
        "stocks": stocks,
    }
