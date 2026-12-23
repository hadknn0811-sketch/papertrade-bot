"""監視銘柄の自動選定（スクリーニング）。

候補（config.yaml の intraday.universe、約70銘柄）から、その日の流れに合わせて上位を選ぶ。
  前場の前：前日までの日足で選ぶ
    出来高の急増（前日の出来高 ÷ 20日平均）… 40%
    直近5日の上昇率                          … 40%
    値幅の大きさ（14日ATR ÷ 株価）           … 20%
  昼休み：その日の前場の5分足で選び直す
    前場の出来高（÷ 20日平均の1日出来高）   … 40%
    前場の上昇率（前場終値 ÷ 始値）          … 40%
    前場の値幅（高値−安値 ÷ 始値）           … 20%
どちらも、100株が予算（資産×max_position_pct）に収まり、20日平均の売買代金が
min_turnover_oku 億円以上の銘柄だけが対象。点数は候補内の順位（0〜1）で付ける。

ルールは固定。結果は state/watchlist.json に保存し、Slack に理由つきで投稿する。
"""
from __future__ import annotations

import json
from datetime import datetime

import pandas as pd

import intraday
from intraday import JST, NAMES, STATE_DIR

WATCH = STATE_DIR / "watchlist.json"


def _batch(codes: list[str], period: str, interval: str) -> dict[str, pd.DataFrame]:
    import yfinance as yf

    df = yf.download([f"{c}.T" for c in codes], period=period, interval=interval, group_by="ticker",
                     auto_adjust=False, threads=True, progress=False)
    out = {}
    for c in codes:
        try:
            sub = df[f"{c}.T"][["Open", "High", "Low", "Close", "Volume"]].dropna()
        except KeyError:
            continue
        if not sub.empty:
            out[c] = sub
    return out


def _daily(codes: list[str], today, demo: bool) -> dict[str, pd.DataFrame]:
    if demo:
        import data
        raw = data._demo_history(codes, 90)
    else:
        raw = _batch(codes, "4mo", "1d")
    out = {}
    for c, d in raw.items():
        idx = pd.DatetimeIndex(d.index)
        idx = idx.tz_localize(None) if idx.tz is not None else idx
        d = d.copy()
        d.index = idx.normalize()
        out[c] = d[d.index < pd.Timestamp(today)]  # 前日までの確定した日足だけ
    return out


def _eligible(daily: dict[str, pd.DataFrame], budget: float, cfg: dict) -> dict[str, dict]:
    """予算と売買代金の条件を満たす銘柄と、その日足の指標。"""
    lot, min_to = cfg["lot_size"], cfg["screen"]["min_turnover_oku"]
    out = {}
    for c, d in daily.items():
        if len(d) < 25:
            continue
        close, vol = d["Close"], d["Volume"]
        last = float(close.iloc[-1])
        turnover = float((close * vol).tail(20).mean()) / 1e8
        if last * lot > budget or turnover < min_to:
            continue
        prev_close = close.shift()
        tr = pd.concat([d["High"] - d["Low"], (d["High"] - prev_close).abs(), (d["Low"] - prev_close).abs()], axis=1).max(axis=1)
        out[c] = {"price": last, "turnover": turnover,
                  "avg_vol": float(vol.tail(21).head(20).mean()),
                  "vol_ratio": float(vol.iloc[-1] / vol.tail(21).head(20).mean()),
                  "mom5": float(close.iloc[-1] / close.iloc[-6] - 1),
                  "atr": float(tr.tail(14).mean() / last)}
    return out


def _rank(rows: list[dict], weights: dict[str, float], n: int) -> list[dict]:
    if not rows:
        return []
    df = pd.DataFrame(rows)
    df["score"] = sum(df[k].rank(pct=True) * w for k, w in weights.items())
    return df.sort_values("score", ascending=False).head(n).to_dict("records")


def select(session: str, now: datetime, cfg: dict, demo: bool = False) -> tuple[list[str], str]:
    """session = 'am' | 'pm'。選んだ銘柄コードと、Slack用のメッセージを返す。"""
    today = now.date()
    universe = [str(c) for c in cfg["universe"]]
    n = cfg["screen"]["watch_size"]

    st = json.loads(intraday.STATE.read_text(encoding="utf-8")) if intraday.STATE.exists() else {"cash": cfg["initial_cash"], "positions": {}}
    equity = st["cash"] + sum(p["shares"] * p["entry_price"] for p in st["positions"].values())
    budget = equity * cfg["max_position_pct"]

    elig = _eligible(_daily(universe, today, demo), budget, cfg)
    if session == "am":
        rows = [{"code": c, **m} for c, m in elig.items()]
        picks = _rank(rows, {"vol_ratio": 0.4, "mom5": 0.4, "atr": 0.2}, n)
        why = lambda r: f"出来高{r['vol_ratio']:.1f}倍・5日{r['mom5']:+.1%}・値幅{r['atr']:.1%}"
        title = "前場"
    else:
        codes = list(elig)
        bars = intraday._demo_5m(codes, now) if demo else _batch(codes, "1d", "5m")
        rows = []
        for c in codes:
            b = bars.get(c)
            if b is None or b.empty:
                continue
            idx = pd.DatetimeIndex(b.index)
            idx = idx.tz_localize("UTC") if idx.tz is None else idx
            b = b.copy()
            b.index = idx.tz_convert(JST)
            am = b[(b.index.date == today) & (b.index.hour < 12)]
            if len(am) < 6:
                continue
            o = float(am["Open"].iloc[0])
            rows.append({"code": c, "price": float(am["Close"].iloc[-1]),
                         "am_vol": float(am["Volume"].sum() / elig[c]["avg_vol"]),
                         "am_ret": float(am["Close"].iloc[-1] / o - 1),
                         "am_range": float((am["High"].max() - am["Low"].min()) / o)})
        picks = _rank(rows, {"am_vol": 0.4, "am_ret": 0.4, "am_range": 0.2}, n)
        why = lambda r: f"前場の出来高 平常日の{r['am_vol']:.0%}・前場{r['am_ret']:+.1%}・値幅{r['am_range']:.1%}"
        title = "後場"

    codes = [r["code"] for r in picks]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    WATCH.write_text(json.dumps({"date": str(today), "session": session, "selected_at": now.strftime("%H:%M"),
                                 "tickers": codes, "detail": picks}, ensure_ascii=False, indent=2, default=float),
                     encoding="utf-8")
    lines = [f"📋 *{title}の監視銘柄 {len(codes)}件*（候補{len(universe)}銘柄 → 条件を満たした{len(elig)}銘柄から選定）"]
    for r in picks:
        lines.append(f"・{r['code']} {NAMES.get(r['code'], '')}（¥{r['price']:,.0f}）{why(r)}")
    if not picks:
        lines.append("・該当なし（設定の銘柄リストで監視します）")
    return codes, "\n".join(lines)


def load_today(today) -> list[str] | None:
    if not WATCH.exists():
        return None
    w = json.loads(WATCH.read_text(encoding="utf-8"))
    return w["tickers"] if w.get("date") == str(today) and w.get("tickers") else None
