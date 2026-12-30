import json
import sys
import threading
import time
from datetime import date
from pathlib import Path

import pandas as pd

from screeners import (
    capitulation_fade,
    helpers,
    martin_luk,
    news_movers,
    qullamaggie,
    relative_strength,
)


def classify_ema_signal(ema10: float, ema20: float) -> str:
    return "bullish" if ema10 > ema20 else "bearish"


def classify_spy_off_high(pct: float) -> str:
    if pct >= -5:
        return "near-high"
    elif pct >= -10:
        return "mild-off"
    elif pct >= -20:
        return "off-high"
    else:
        return "far-off"


def classify_vix_level(vix: float) -> str:
    if vix < 15:
        return "low"
    elif vix < 20:
        return "normal"
    elif vix <= 30:
        return "elevated"
    else:
        return "crisis"


def write_json(data: dict, path: str = "data/latest.json") -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def write_status(status: str, error: str | None = None) -> None:
    """Record this run's outcome in data/status.json so the dashboard page
    can show when the last run failed (otherwise a dead run leaves stale
    data on the page with no signal anything went wrong)."""
    write_json(
        {
            "status": status,
            "run_at": helpers.now_utc_iso(),
            "date": date.today().isoformat(),
            "error": error,
        },
        "data/status.json",
    )


def _start_section(name: str, fn, outcomes: dict) -> threading.Thread:
    """Run an independent section's fetch+compute in a daemon thread.

    Martin Luk and News Movers don't depend on the universe download, so
    they run alongside it (I/O-bound; Finviz load stays ~one paced stream
    at a time since they overlap the Yahoo download, not the universe
    Finviz fetch). The outcome -- (result, error, elapsed_seconds) -- is
    stored in `outcomes[name]`; the main thread annotates and writes, so
    failure isolation and file writes stay exactly as before. Daemon so a
    fatal universe failure can still exit immediately.
    """

    def target() -> None:
        start = time.monotonic()
        try:
            outcomes[name] = (fn(), None, time.monotonic() - start)
        except Exception as e:  # surfaced by _section_result in main thread
            outcomes[name] = (None, e, time.monotonic() - start)

    thread = threading.Thread(target=target, name=name, daemon=True)
    thread.start()
    return thread


def _section_result(name: str, thread: threading.Thread, outcomes: dict) -> dict:
    """Join a section thread, log its elapsed time, re-raise its error."""
    thread.join()
    result, error, elapsed = outcomes[name]
    print(f"Timing: {name} {elapsed:.1f}s")
    if error is not None:
        raise error
    return result


def get_spy_ema_signal(spy: pd.DataFrame) -> dict:
    close = spy["close"]
    if pd.isna(close.iloc[-1]):
        raise ValueError("SPY close is NaN (likely a pre-market placeholder row)")
    ema10 = float(close.ewm(span=10, adjust=False).mean().iloc[-1])
    ema20 = float(close.ewm(span=20, adjust=False).mean().iloc[-1])

    last_close = round(float(close.iloc[-1]), 2)
    high_52w = round(float(spy["high"].max()), 2)
    pct_off_high = round((last_close - high_52w) / high_52w * 100, 2)
    return {
        "spy_ema": classify_ema_signal(ema10, ema20),
        "spy_10ema": round(ema10, 2),
        "spy_20ema": round(ema20, 2),
        "spy_last_close": last_close,
        "spy_52w_high": high_52w,
        "spy_pct_off_high": pct_off_high,
        "spy_off_high_level": classify_spy_off_high(pct_off_high),
    }


def get_vix_data(vix: pd.DataFrame) -> dict:
    vix_value = float(vix["close"].iloc[-1])
    if pd.isna(vix_value):
        raise ValueError("VIX close is NaN (likely a pre-market placeholder row)")
    return {
        "vix": round(vix_value, 2),
        "vix_level": classify_vix_level(vix_value),
    }


def main() -> None:
    run_start = time.monotonic()
    # --- Single batched yfinance call: fade universe + SPY + VIX ---
    # Combined into one request so the run stays under Yahoo's rate limit
    # instead of issuing separate SPY/VIX/universe calls. The capitulation
    # fade screener covers large+mid+small+micro (Marios universe, Dec 24,
    # 2026: no cap floor in principle, dollar-volume gate in the screener;
    # nano <$50M skipped as a practical liquidity floor), while the
    # momentum screeners below keep the original large-cap-only universe so
    # their outputs don't change.
    _LARGE_CAP_FILTERS = {
        "Market Cap.": "+Large (over $10bln)",
        "Price": "Over $20",
        "Average Volume": "Over 500K",
        "Country": "USA",
    }
    _MID_CAP_FILTERS = {
        "Market Cap.": "Mid ($2bln to $10bln)",
        "Price": "Over $20",
        "Average Volume": "Over 500K",
        "Country": "USA",
    }
    _SMALL_CAP_FILTERS = {
        "Market Cap.": "Small ($300mln to $2bln)",
        "Price": "Over $5",
        "Average Volume": "Over 500K",
        "Country": "USA",
    }
    _MICRO_CAP_FILTERS = {
        "Market Cap.": "Micro ($50mln to $300mln)",
        "Price": "Over $5",
        "Average Volume": "Over 500K",
        "Country": "USA",
    }
    # Independent sections run in threads alongside the Yahoo download
    # below (started once the universe Finviz fetch is done, so Finviz
    # sees ~one paced stream at a time). Joined where their results are
    # annotated and written.
    section_outcomes: dict = {}
    section_threads: dict = {}
    try:
        phase_start = time.monotonic()
        tier_lists = {
            "large": helpers.get_finviz_tickers(_LARGE_CAP_FILTERS),
            "mid": helpers.get_finviz_tickers(_MID_CAP_FILTERS),
            "small": helpers.get_finviz_tickers(_SMALL_CAP_FILTERS),
            "micro": helpers.get_finviz_tickers(_MICRO_CAP_FILTERS),
        }
        print(f"Timing: universe Finviz fetch "
              f"{time.monotonic() - phase_start:.1f}s")
        large_tickers = tier_lists["large"]
        cap_tiers: dict[str, str] = {}
        for tier, names in tier_lists.items():
            for t in names:
                cap_tiers.setdefault(t, tier)
        tickers = list(cap_tiers)
        print("Fade universe by tier: " + ", ".join(
            f"{tier}={len(names)}" for tier, names in tier_lists.items()))
        section_threads["martin_luk"] = _start_section(
            "martin_luk", martin_luk.run, section_outcomes)
        section_threads["news_movers"] = _start_section(
            "news_movers", news_movers.run, section_outcomes)
        phase_start = time.monotonic()
        price_data, extras, ohlcv = helpers.download_prices(
            tickers, extra_tickers=["SPY", "^VIX"], include_ohlcv=True
        )
        print(f"Timing: universe Yahoo download "
              f"{time.monotonic() - phase_start:.1f}s")
        large_cols = [t for t in large_tickers if t in price_data.columns]
        price_large = price_data[large_cols]
        momentum = helpers.compute_momentum(price_large)
        print(
            f"Universe: {len(tickers)} tickers fetched, "
            f"{price_data.shape[1]} with sufficient history "
            f"({len(ohlcv)} with OHLCV)"
        )
    except Exception as e:
        # Fatal, not a silent skip: if the universe/price fetch fails there is
        # no data worth publishing, and exiting 0 here made GitHub mark the
        # run green while the dashboard kept stale data (Nov 17, 2026 — the
        # 1:05 PM run "succeeded" in 41s and committed nothing). A non-zero
        # exit fails the workflow so a dead run is visible. Record the
        # failure first so the dashboard page can show it went red.
        print(f"Skipping everything: failed to fetch price data: {e}")
        write_status("failed", str(e))
        sys.exit(1)

    # --- Earnings flags: tickers that reported today or yesterday get an
    # `earnings_date` on their screener rows (Sakshar's ask, 2026-10-23).
    # Best-effort but loud: a failed lookup never blocks the dashboard, and
    # never silently ships an all-empty column either (warning in the log).
    try:
        earnings = helpers.get_earnings_map()
        print(f"Earnings map: {len(earnings)} tickers reported today/yesterday")
    except Exception as e:
        earnings = {}
        print(f"WARNING: earnings lookup failed, shipping without flags: {e}")

    # --- Market indicators ---
    try:
        payload = {"date": date.today().isoformat(), "updated_at": helpers.now_utc_iso()}
        payload.update(get_spy_ema_signal(extras["SPY"]))
        payload.update(get_vix_data(extras["^VIX"]))
        write_json(payload)
        print(f"Written: {payload}")
    except Exception as e:
        print(f"Skipping market indicators update: {e}")

    # --- Capitulation Fade (needs OHLCV; screens large+mid+small+micro) ---
    try:
        result = capitulation_fade.run(ohlcv, cap_tiers=cap_tiers)
        n_earn = helpers.annotate_earnings(result, earnings, ohlcv)
        # Pre-trade context (Sakshar's ask, 2026-11-11): analyst tape and
        # corporate flags per candidate, for the 6:22 drop check. Best-effort
        # per ticker and never blocking: a failed lookup leaves the field as
        # None (unknown), and the check fails open on unknowns.
        try:
            ctx = helpers.annotate_context(result, ohlcv)
            print(f"Fade context: analyst {ctx['analyst_ok']} ok / "
                  f"{ctx['analyst_failed']} failed; corporate "
                  f"{ctx['corporate_ok']} ok / {ctx['corporate_failed']} failed")
        except Exception as e:
            print(f"WARNING: fade context annotation failed, shipping "
                  f"without tape/flags: {e}")
        # SPY context for the fade rows (4th tracked item): the market tape
        # the fades are trading against.
        try:
            spy_close = extras["SPY"]["close"].dropna()
            sma20 = spy_close.rolling(20).mean().iloc[-1]
            result["spy_context"] = {
                "last_close": round(float(spy_close.iloc[-1]), 2),
                "chg_3d_pct": round(
                    (float(spy_close.iloc[-1]) / float(spy_close.iloc[-4]) - 1) * 100, 2),
                "chg_5d_pct": round(
                    (float(spy_close.iloc[-1]) / float(spy_close.iloc[-6]) - 1) * 100, 2),
                "vs_sma20_pct": round(
                    (float(spy_close.iloc[-1]) / float(sma20) - 1) * 100, 2),
            }
        except Exception as e:
            print(f"WARNING: SPY context failed, shipping without it: {e}")
        write_json(result, "data/capitulation_fade.json")
        print(f"Capitulation fade: {len(result['stocks'])} candidates ({n_earn} earnings-flagged)")
    except Exception as e:
        print(f"Skipping capitulation fade: {e}")

    # --- Martin Luk Leading/Mediocre (independent — own Finviz candidate
    # fetch + Yahoo download for survivors, like News Movers; ran in a
    # thread alongside the universe download) ---
    try:
        result = _section_result(
            "martin_luk", section_threads["martin_luk"], section_outcomes)
        n_earn = helpers.annotate_earnings(result, earnings)
        write_json(result, "data/martin_luk.json")
        n_lead = sum(1 for s in result["stocks"] if s["bucket"] == "leading")
        print(f"Martin Luk: {n_lead} leading, "
              f"{len(result['stocks']) - n_lead} mediocre "
              f"({n_earn} earnings-flagged)")
    except Exception as e:
        print(f"Skipping Martin Luk: {e}")

    # --- News Movers (independent — Finviz Custom screener only, no
    # yfinance; ran in a thread alongside the universe download) ---
    try:
        result = _section_result(
            "news_movers", section_threads["news_movers"], section_outcomes)
        n_earn = helpers.annotate_earnings(result, earnings)
        write_json(result, "data/news_movers.json")
        print(f"News movers: {len(result['stocks'])} stocks ({n_earn} earnings-flagged)")
    except Exception as e:
        print(f"Skipping news movers: {e}")

    # --- Qullamaggie ---
    try:
        result = qullamaggie.run(price_large, momentum)
        n_earn = helpers.annotate_earnings(result, earnings)
        write_json(result, "data/qullamaggie.json")
        print(f"Qullamaggie: {len(result['stocks'])} stocks ({n_earn} earnings-flagged)")
    except Exception as e:
        print(f"Skipping Qullamaggie: {e}")

    # --- Relative Strength ---
    try:
        result = relative_strength.run(momentum)
        n_earn = helpers.annotate_earnings(result, earnings)
        write_json(result, "data/relative_strength.json")
        print(f"Relative strength: {len(result['stocks'])} stocks ({n_earn} earnings-flagged)")
    except Exception as e:
        print(f"Skipping relative strength: {e}")

    write_status("ok")
    print(f"Timing: total {time.monotonic() - run_start:.1f}s")


if __name__ == "__main__":
    main()

