"""想定口座（紙上トレード）。実際の注文は一切出しません。

状態は state/ フォルダに保存:
  portfolio.json  現金・保有・翌日の注文
  trades.csv      約定履歴
  equity.csv      日々の資産推移
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path

STATE_DIR = Path(__file__).parent / "state"
PORTFOLIO = STATE_DIR / "portfolio.json"
TRADES = STATE_DIR / "trades.csv"
EQUITY = STATE_DIR / "equity.csv"

TRADE_COLS = ["date", "ticker", "side", "shares", "price", "pnl", "pnl_pct", "reason"]
EQUITY_COLS = ["date", "cash", "positions_value", "equity", "benchmark_close"]


def load_state(initial_cash: float) -> dict:
    STATE_DIR.mkdir(exist_ok=True)
    if PORTFOLIO.exists():
        return json.loads(PORTFOLIO.read_text(encoding="utf-8"))
    return {"cash": float(initial_cash), "initial_cash": float(initial_cash),
            "positions": {}, "pending_orders": [], "last_run_date": None,
            "start_date": None, "benchmark_start": None}


def save_state(state: dict) -> None:
    PORTFOLIO.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _append(path: Path, cols: list[str], row: dict) -> None:
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if new:
            w.writeheader()
        w.writerow({c: row.get(c, "") for c in cols})


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def equity_value(state: dict, prices: dict[str, float]) -> tuple[float, float]:
    pos_val = sum(p["shares"] * prices.get(t, p["last_price"]) for t, p in state["positions"].items())
    return state["cash"] + pos_val, pos_val


def fill_pending(state: dict, opens: dict[str, float], date: str, cfg: dict, equity_now: float) -> list[dict]:
    """前日に決めた注文を、今日の寄付き価格で約定させる（想定）。"""
    slip = cfg["slippage_bps"] / 10000
    lot = cfg["lot_size"]
    fee = cfg["commission"]
    fills = []
    # 先に売り → その後に買い（現金を空けるため）
    orders = sorted(state["pending_orders"], key=lambda o: 0 if o["side"] == "SELL" else 1)
    for o in orders:
        t = o["ticker"]
        if t not in opens:
            fills.append({**o, "status": "見送り（価格データなし）"})
            continue
        if o["side"] == "SELL":
            pos = state["positions"].pop(t, None)
            if not pos:
                continue
            price = opens[t] * (1 - slip)
            proceeds = price * pos["shares"] - fee
            pnl = proceeds - pos["avg_price"] * pos["shares"]
            state["cash"] += proceeds
            row = {"date": date, "ticker": t, "side": "SELL", "shares": pos["shares"],
                   "price": round(price, 1), "pnl": round(pnl), "pnl_pct": round(price / pos["avg_price"] - 1, 4),
                   "reason": o["reason"]}
            _append(TRADES, TRADE_COLS, row)
            fills.append({**row, "status": "約定"})
        else:
            if t in state["positions"]:
                continue
            price = opens[t] * (1 + slip)
            budget = min(state["cash"] - fee, equity_now * cfg["max_position_pct"])
            shares = math.floor(budget / (price * lot)) * lot if budget > 0 else 0
            if shares <= 0:
                fills.append({**o, "status": f"見送り（資金不足：{lot}株で約{price * lot:,.0f}円）"})
                continue
            state["cash"] -= price * shares + fee
            state["positions"][t] = {"shares": shares, "avg_price": price, "entry_date": date, "last_price": price}
            row = {"date": date, "ticker": t, "side": "BUY", "shares": shares,
                   "price": round(price, 1), "pnl": "", "pnl_pct": "", "reason": o["reason"]}
            _append(TRADES, TRADE_COLS, row)
            fills.append({**row, "status": "約定"})
    state["pending_orders"] = []
    return fills


def record_equity(state: dict, date: str, closes: dict[str, float], bench_close: float | None) -> dict:
    for t, p in state["positions"].items():
        if t in closes:
            p["last_price"] = closes[t]
    eq, pv = equity_value(state, closes)
    row = {"date": date, "cash": round(state["cash"]), "positions_value": round(pv),
           "equity": round(eq), "benchmark_close": "" if bench_close is None else round(bench_close, 2)}
    _append(EQUITY, EQUITY_COLS, row)
    return row
