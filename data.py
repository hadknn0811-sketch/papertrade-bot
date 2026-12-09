"""株価データの取得（日足）。

本番: yfinance（Yahoo Finance）から東証銘柄を取得（コード + ".T"）
テスト: --demo でランダムな擬似データを生成（ネット接続不要）
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def fetch_history(tickers: list[str], days: int = 400, demo: bool = False) -> dict[str, pd.DataFrame]:
    if demo:
        return _demo_history(tickers, days)

    import yfinance as yf

    out: dict[str, pd.DataFrame] = {}
    for code in tickers:
        try:
            h = yf.Ticker(f"{code}.T").history(period=f"{days}d", interval="1d", auto_adjust=True)
        except Exception as e:  # 1銘柄の失敗で全体を止めない
            print(f"[WARN] {code}: 取得失敗 {e}")
            continue
        if h is None or h.empty:
            print(f"[WARN] {code}: データなし")
            continue
        h = h[["Open", "High", "Low", "Close", "Volume"]].dropna()
        idx = h.index
        if getattr(idx, "tz", None) is not None:
            idx = idx.tz_localize(None)
        h.index = pd.DatetimeIndex(idx).normalize()
        out[code] = h
    return out


def _demo_history(tickers: list[str], days: int) -> dict[str, pd.DataFrame]:
    dates = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=days)
    out = {}
    for i, code in enumerate(tickers):
        rng = np.random.default_rng(int(code) if code.isdigit() else i)
        start = rng.uniform(800, 9000)
        drift = rng.normal(0.0003, 0.0005)
        rets = rng.normal(drift, 0.018, len(dates))
        close = start * np.exp(np.cumsum(rets))
        open_ = close * np.exp(rng.normal(0, 0.006, len(dates)))
        high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.005, len(dates))))
        low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.005, len(dates))))
        vol = rng.integers(1_000_000, 10_000_000, len(dates))
        out[code] = pd.DataFrame(
            {"Open": open_, "High": high, "Low": low, "Close": close, "Volume": vol}, index=dates
        )
    return out


def truncate(hist: dict[str, pd.DataFrame], as_of: pd.Timestamp) -> dict[str, pd.DataFrame]:
    """as_of 以前のデータだけ残す（過去日をシミュレーションする用）。"""
    return {k: v[v.index <= as_of] for k, v in hist.items() if not v[v.index <= as_of].empty}
