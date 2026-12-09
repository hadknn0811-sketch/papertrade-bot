"""紙上トレードBot：1日1回、引け後に実行する。

  python main.py              # 本番（yfinanceで取得 → Slack投稿）
  python main.py --dry-run    # Slackに送らず画面に表示
  python main.py --demo       # 擬似データで動作確認（ネット不要）
  python main.py --demo --as-of 2026-11-02   # 過去日として実行（シミュレーション用）

毎回の流れ:
  1. 前日に決めた注文を、今日の寄付き価格で約定（想定）
  2. 今日の終値で資産を評価・記録
  3. 固定ルールで翌日の注文を決める
  4. Claudeが振り返りコメントを書く → Slackへ
"""
from __future__ import annotations

import argparse
import sys

import pandas as pd
import yaml

import broker
import data
import report
import strategy

NAMES = {
    "7203": "トヨタ", "6758": "ソニーG", "8306": "三菱UFJ", "9432": "NTT", "8058": "三菱商事",
    "6501": "日立", "9984": "ソフトバンクG", "7974": "任天堂", "8035": "東エレク", "4502": "武田薬品",
    "1306": "TOPIX ETF",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Slackに送らない")
    ap.add_argument("--demo", action="store_true", help="擬似データを使う")
    ap.add_argument("--as-of", help="この日付までのデータで実行（YYYY-MM-DD）")
    args = ap.parse_args()

    with open("config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    tickers = [str(t) for t in cfg["tickers"]]
    bench = str(cfg["benchmark"])
    hist = data.fetch_history(tickers + [bench], days=400, demo=args.demo)
    if args.as_of:
        hist = data.truncate(hist, pd.Timestamp(args.as_of))

    bench_df = hist.pop(bench, None)
    if not hist:
        print("[ERROR] 株価データを取得できませんでした")
        return 1

    day = max(df.index[-1] for df in hist.values())
    date = day.strftime("%Y-%m-%d")
    state = broker.load_state(cfg["initial_cash"])

    if state["last_run_date"] and date <= state["last_run_date"]:
        print(f"[SKIP] {date} は処理済み（休場日、またはデータ未更新）")
        return 0

    today = {t: df.loc[day] for t, df in hist.items() if day in df.index}
    opens = {t: float(r["Open"]) for t, r in today.items()}
    closes = {t: float(r["Close"]) for t, r in today.items()}
    bench_close = float(bench_df.loc[day, "Close"]) if bench_df is not None and day in bench_df.index else None

    # 1. 寄付きで約定（想定）
    equity_at_open, _ = broker.equity_value(state, opens)
    fills = broker.fill_pending(state, opens, date, cfg, equity_at_open)

    # 2. 終値で評価
    if state["start_date"] is None:
        state["start_date"] = date
        state["benchmark_start"] = bench_close
    broker.record_equity(state, date, closes, bench_close)

    # 3. 翌日の注文を決める（ルールベース。Claudeは関与しない）
    next_orders = strategy.decide(hist, state["positions"], cfg["strategy"])
    state["pending_orders"] = next_orders
    state["last_run_date"] = date

    # 4. 集計 → Claude → Slack
    equity_rows = broker.read_csv(broker.EQUITY)
    trades = broker.read_csv(broker.TRADES)
    m = report.compute_metrics(equity_rows, trades, state)
    facts = {
        "date": date, "metrics": m, "today_fills": fills,
        "positions": state["positions"], "next_orders": next_orders,
        "recent_closed_trades": [t for t in trades if t["side"] == "SELL"][-10:],
        "strategy_params": cfg["strategy"],
    }
    comment = report.claude_comment(facts, cfg["claude"]["model"], cfg["claude"]["max_tokens"])
    msg = report.build_message(date, m, fills, state["positions"], next_orders, comment, NAMES)

    broker.save_state(state)
    print(msg)
    if not args.dry_run:
        report.post_slack(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
