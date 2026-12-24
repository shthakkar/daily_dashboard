import numpy as np
import pandas as pd

from screeners.capitulation_fade import (
    MARIOS_BAR_PCT,
    MIN_SCORE,
    _marios_metrics,
    _metrics,
    _score,
    run,
)


def _frame(close, volume):
    """Build an OHLCV frame from close/volume arrays (simple synthetic bars)."""
    close = np.asarray(close, dtype=float)
    volume = np.asarray(volume, dtype=float)
    n = len(close)
    open_ = np.concatenate([[close[0]], close[:-1]])
    high = np.maximum(open_, close) * 1.005
    low = np.minimum(open_, close) * 0.995
    return pd.DataFrame(
        {"Open": open_, "High": high, "Low": low, "Close": close, "Volume": volume}
    )


def _parabolic_frame(n=80, base=100.0, seed=3):
    """Flat base for 75 bars, then a 5-day volume-backed vertical run."""
    rng = np.random.default_rng(seed)
    close = np.full(n, base, dtype=float)
    close += np.cumsum(rng.normal(0, 0.15, n))  # small wiggle
    pops = [1.18, 1.20, 1.18, 1.22, 1.18]
    for i, p in enumerate(pops):
        close[n - 5 + i] = close[n - 6 + i] * p
    volume = np.full(n, 1_000_000.0)
    volume[-5:] = 10_000_000.0
    return _frame(close, volume)


def _flat_frame(n=80, seed=7):
    rng = np.random.default_rng(seed)
    close = 100 + np.cumsum(rng.normal(0, 0.4, n))
    volume = np.full(n, 1_000_000.0)
    return _frame(close, volume)


def test_run_returns_expected_keys():
    result = run({"AAA": _parabolic_frame()})
    assert "date" in result
    assert "updated_at" in result
    assert "stocks" in result


def test_parabolic_up_move_scores_short_candidate():
    m = _metrics("AAA", _parabolic_frame())
    s, fired = _score(m, "short")
    assert s >= MIN_SCORE, f"expected >= {MIN_SCORE}, got {s} ({fired})"
    assert s == 6, f"expected a full 6/6 on the synthetic blowoff, got {s} ({fired})"


def test_parabolic_up_move_is_not_a_long_candidate():
    m = _metrics("AAA", _parabolic_frame())
    s, _ = _score(m, "long")
    assert s < MIN_SCORE


def test_flat_market_produces_no_candidates():
    result = run({"AAA": _flat_frame(), "BBB": _flat_frame(seed=9)})
    assert result["stocks"] == []


def test_run_candidate_has_required_fields():
    result = run({"AAA": _parabolic_frame()})
    assert len(result["stocks"]) == 1
    s = result["stocks"][0]
    assert s["ticker"] == "AAA"
    assert s["setup"] == "Fade Short"
    assert s["direction"] == "short"
    assert s["score"] == "6/6"
    assert isinstance(s["close"], float)
    assert s["stretch"].endswith("%")
    assert s["rvol"].endswith("x")
    assert s["roc3"].endswith("%")


def test_run_skips_short_history():
    result = run({"AAA": _frame([100.0] * 30, [1_000_000.0] * 30)})
    assert result["stocks"] == []


def test_run_sorted_by_score_then_extension():
    strong = _parabolic_frame(seed=3)
    weaker = _parabolic_frame(seed=11)  # different wiggle, may score lower/equal
    result = run({"AAA": strong, "BBB": weaker})
    scores = [int(s["score"].split("/")[0]) for s in result["stocks"]]
    assert scores == sorted(scores, reverse=True)


# --- Shadow Marios fields + dollar-volume gate (Dec 24, 2026) ---

def _climax_frame(n=80):
    """Flat $10 base, then 4 huge-range green days to $90 (textbook shape)."""
    close = np.full(n, 10.0)
    close[-4:] = [18.0, 32.0, 55.0, 90.0]
    volume = np.full(n, 2_000_000.0)
    volume[-4:] = [5_000_000.0, 8_000_000.0, 12_000_000.0, 20_000_000.0]
    return _frame(close, volume)


def _ants_frame(n=80):
    """Many small green days: +1.5%/day for 40 sessions, tiny ranges."""
    close = np.full(n, 50.0)
    for i in range(n - 40, n):
        close[i] = close[i - 1] * 1.015
    volume = np.full(n, 1_000_000.0)
    return _frame(close, volume)


def test_marios_climax_qualifies_small_tier():
    result = run({"AAA": _climax_frame()}, cap_tiers={"AAA": "small"})
    assert len(result["stocks"]) == 1
    s = result["stocks"][0]
    assert s["direction"] == "short"
    assert s["cap_tier"] == "small"
    assert s["marios_bar_pct"] == 200
    assert s["run_from_base_pct"] >= 200
    assert s["big_days_4"] >= 2
    assert s["vol_1y_max"] is True
    assert s["marios_qualified"] is True


def test_marios_ants_shape_does_not_qualify():
    m = _marios_metrics(_ants_frame(), "small")
    assert m["big_days_4"] == 0
    assert m["marios_qualified"] is False


def test_marios_tier_bar_mapping():
    assert MARIOS_BAR_PCT == {"micro": 200, "small": 200, "mid": 100, "large": 100}
    # Same ~134% run: clears the mid bar, not the small bar.
    mid = run({"AAA": _parabolic_frame()}, cap_tiers={"AAA": "mid"})["stocks"][0]
    small = run({"AAA": _parabolic_frame()}, cap_tiers={"AAA": "small"})["stocks"][0]
    assert 100 <= mid["run_from_base_pct"] < 200
    assert mid["marios_qualified"] is True
    assert small["marios_qualified"] is False
    # Unknown/no tier defaults to the 100 bar, fields still emitted.
    none = run({"AAA": _parabolic_frame()})["stocks"][0]
    assert none["marios_bar_pct"] == 100
    assert none["cap_tier"] is None


def test_dollar_volume_gate_rejects_illiquid_candidate():
    # Parabolic shape at $10 with only 100K shares/day: ~$1M/day dollar
    # volume, under the $10M Marios liquidity gate -> no candidate.
    frame = _parabolic_frame(base=10.0)
    frame["Volume"] = 100_000.0
    result = run({"AAA": frame}, cap_tiers={"AAA": "micro"})
    assert result["stocks"] == []
