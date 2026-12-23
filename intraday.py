"""紙上デイトレBot（場中に15分ごとに実行）。実際の注文は一切出しません。

  python intraday.py                    # 本番（yfinanceの5分足 → Slack）
  python intraday.py --dry-run          # Slackに送らず表示
  python intraday.py --demo --now "2026-12-09 13:00"   # 擬似データで時刻を指定して試す

毎回の流れ:
  1. 保有中の銘柄：前回チェック以降の5分足で、損切り／利確に達していたら決済
     （損切り・利確は「注文を置いていた」とみなして、その価格で約定）
     トレンドが反転していたら現在値で決済。15:10以降は全部決済（持ち越さない）
  2. エントリー時間内なら、買いシグナルの出た銘柄を現在値で買う
  3. 売買があればSlackに投稿
  4. 15:30以降の最初の実行で、1日のまとめ（Claudeの振り返りつき）を投稿
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

import report

JST = ZoneInfo("Asia/Tokyo")
BASE = Path(__file__).parent
STATE_DIR = Path(os.environ.get("PAPERTRADE_STATE_DIR", BASE / "state"))
STATE = STATE_DIR / "intraday.json"
TRADES = STATE_DIR / "intraday_trades.csv"
DAILY = STATE_DIR / "intraday_daily.csv"
TRADE_COLS = ["date", "time", "ticker", "side", "shares", "price", "entry_time", "entry_price", "pnl", "pnl_pct", "reason"]
DAILY_COLS = ["date", "trades", "wins", "pnl", "equity"]

NAMES = {
    "8306": "三菱UFJ", "8316": "三井住友FG", "8411": "みずほ", "8308": "りそなHD", "8309": "三井住友トラスト",
    "7182": "ゆうちょ銀", "8591": "オリックス", "8604": "野村HD", "8601": "大和証券G", "8750": "第一生命HD",
    "8766": "東京海上HD", "8725": "MS&AD", "6178": "日本郵政",
    "9432": "NTT", "9433": "KDDI", "9434": "ソフトバンク", "9984": "ソフトバンクG", "4689": "LINEヤフー", "4755": "楽天G",
    "7203": "トヨタ", "7267": "ホンダ", "7201": "日産", "7270": "SUBARU", "7261": "マツダ", "7211": "三菱自", "6902": "デンソー",
    "8058": "三菱商事", "8031": "三井物産", "8001": "伊藤忠", "8002": "丸紅", "8053": "住友商事",
    "5401": "日本製鉄", "5411": "JFE", "4005": "住友化学", "4188": "三菱ケミG", "3407": "旭化成", "5020": "ENEOS", "1605": "INPEX",
    "6501": "日立", "6503": "三菱電機", "6701": "NEC", "6702": "富士通", "6752": "パナソニック", "6758": "ソニーG",
    "6723": "ルネサス", "6981": "村田製作所", "7751": "キヤノン", "6098": "リクルート",
    "7011": "三菱重工", "7012": "川崎重工", "7013": "IHI",
    "9101": "日本郵船", "9104": "商船三井", "9107": "川崎汽船", "9020": "JR東日本", "9022": "JR東海",
    "9501": "東京電力", "9503": "関西電力", "8801": "三井不動産", "8802": "三菱地所", "1928": "積水ハウス",
    "4502": "武田薬品", "4503": "アステラス", "4568": "第一三共", "2914": "JT", "3382": "セブン&アイ", "8267": "イオン",
    "2802": "味の素", "4452": "花王", "1306": "TOPIX ETF",
}


def nm(t: str) -> str:
    return f"{t} {NAMES.get(t, '')}".strip()


def yen(v: float) -> str:
    return f"¥{v:,.0f}" if v >= 0 else f"-¥{-v:,.0f}"


def hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


# ---------- データ ----------
def fetch_5m(tickers: list[str], now: datetime, demo: bool) -> dict[str, pd.DataFrame]:
    if demo:
        return _demo_5m(tickers, now)
    import yfinance as yf

    # まとめて1回で取得（銘柄ごとに取りに行くとYahoo側で制限されやすい）
    try:
        raw = yf.download([f"{c}.T" for c in tickers], period="5d", interval="5m", group_by="ticker",
                          auto_adjust=False, threads=True, progress=False)
    except Exception as e:
        print(f"[WARN] 5分足の取得失敗 {e}")
        return {}
    out = {}
    for c in tickers:
        try:
            h = raw[f"{c}.T"][["Open", "High", "Low", "Close", "Volume"]].dropna()
        except KeyError:
            continue
        if h.empty:
            continue
        idx = pd.DatetimeIndex(h.index)
        idx = idx.tz_localize("UTC") if idx.tz is None else idx
        h = h.copy()
        h.index = idx.tz_convert(JST)
        out[c] = h[h.index <= now]
    return out


def _demo_5m(tickers: list[str], now: datetime) -> dict[str, pd.DataFrame]:
    days = pd.bdate_range(end=pd.Timestamp(now.date()), periods=5)
    stamps = []
    for d in days:
        for start, end in (("09:00", "11:25"), ("12:30", "15:25")):
            stamps += list(pd.date_range(f"{d.date()} {start}", f"{d.date()} {end}", freq="5min", tz=JST))
    idx = pd.DatetimeIndex(stamps)
    out = {}
    for i, c in enumerate(tickers):
        rng = np.random.default_rng((int(c) if c.isdigit() else i) + days[-1].dayofyear)
        close = rng.uniform(300, 3200) * np.exp(np.cumsum(rng.normal(0, 0.003, len(idx))))
        open_ = np.r_[close[0], close[:-1]]
        high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.0015, len(idx))))
        low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.0015, len(idx))))
        df = pd.DataFrame({"Open": open_, "High": high, "Low": low, "Close": close,
                           "Volume": rng.integers(10_000, 200_000, len(idx))}, index=idx)
        out[c] = df[df.index <= pd.Timestamp(now) - pd.Timedelta(minutes=5)]
    return out


# ---------- 状態 ----------
def load_state(cfg: dict) -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"initial_cash": float(cfg["initial_cash"]), "cash": float(cfg["initial_cash"]),
            "start_date": None, "date": None, "day_start_equity": None, "positions": {},
            "trades_today": [], "entries_today": {}, "summary_posted": False, "days": 0}


def save_state(s: dict) -> None:
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")


def append_csv(path: Path, cols: list[str], row: dict) -> None:
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if new:
            w.writeheader()
        w.writerow({c: row.get(c, "") for c in cols})


# ---------- ルール ----------
def signals(df: pd.DataFrame, today, cfg: dict) -> dict | None:
    td = df[df.index.date == today]
    if len(td) < cfg["min_bars_today"] or len(df) < cfg["ema_slow"] + 5:
        return None
    c = df["Close"]
    diff = c.ewm(span=cfg["ema_fast"], adjust=False).mean() - c.ewm(span=cfg["ema_slow"], adjust=False).mean()
    tp = (td["High"] + td["Low"] + td["Close"]) / 3
    vwap = float((tp * td["Volume"]).cumsum().iloc[-1] / td["Volume"].cumsum().iloc[-1])
    n = cfg["cross_lookback_bars"]
    recent = diff.iloc[-(n + 1):].values
    fresh_cross = any(recent[i - 1] <= 0 < recent[i] for i in range(1, len(recent)))
    last = float(c.iloc[-1])
    return {"price": last, "vwap": vwap, "up": bool(diff.iloc[-1] > 0),
            "buy": bool(fresh_cross and diff.iloc[-1] > 0 and last > vwap)}


def in_windows(t: time, windows: list[list[str]]) -> bool:
    return any(hm(a) <= t <= hm(b) for a, b in windows)


# ---------- 売買（想定） ----------
def close_position(s: dict, t: str, price: float, now: datetime, reason: str) -> dict:
    p = s["positions"].pop(t)
    pnl = (price - p["entry_price"]) * p["shares"]
    s["cash"] += price * p["shares"]
    row = {"date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M"), "ticker": t, "side": "SELL",
           "shares": p["shares"], "price": round(price, 1), "entry_time": p["entry_time"],
           "entry_price": round(p["entry_price"], 1), "pnl": round(pnl), "pnl_pct": round(price / p["entry_price"] - 1, 4),
           "reason": reason}
    append_csv(TRADES, TRADE_COLS, row)
    s["trades_today"].append(row)
    return row


def run(args) -> int:
    with open(BASE / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)["intraday"]
    now = datetime.strptime(args.now, "%Y-%m-%d %H:%M").replace(tzinfo=JST) if args.now else datetime.now(JST)
    today, clock = now.date(), now.time()
    slip = cfg["slippage_bps"] / 10000

    s = load_state(cfg)
    import screen  # 循環importを避けるためここで読み込む

    watch = screen.load_today(today) or [str(t) for t in cfg["tickers"]]
    tickers = list(dict.fromkeys(watch + list(s["positions"])))  # 保有中は監視外でも決済まで追う
    hist = fetch_5m(tickers + [cfg["benchmark"]], now, args.demo)
    bench = hist.pop(cfg["benchmark"], None)
    if not any(len(df[df.index.date == today]) for df in hist.values()):
        print(f"[SKIP] {today} {clock:%H:%M} 当日の5分足なし（場が開く前・休場日）")
        return 0

    last_px = {t: float(df["Close"].iloc[-1]) for t, df in hist.items() if len(df)}

    # 新しい日の初期化
    if s["date"] != str(today):
        s.update({"date": str(today), "trades_today": [], "entries_today": {}, "summary_posted": False, "checks_today": 0,
                  "day_start_equity": s["cash"] + sum(p["shares"] * last_px.get(t, p["entry_price"])
                                                      for t, p in s["positions"].items())})
        s["start_date"] = s["start_date"] or str(today)
        s["days"] += 1

    s["checks_today"] = s.get("checks_today", 0) + 1
    s["last_check"] = now.strftime("%H:%M")
    run_rows: list[dict] = []
    force = clock >= hm(cfg["force_close"])

    # 診断ログ：各銘柄がどの条件で止まっているか（Actionsのログで確認できる）
    diag = []
    for t, df in hist.items():
        sig = signals(df, today, cfg)
        if sig is None:
            diag.append(f"{t}:データ不足")
            continue
        flags = ("上昇" if sig["up"] else "下降") + ("/VWAP上" if sig["price"] > sig["vwap"] else "/VWAP下")
        diag.append(f"{t}:{flags}{'/★買い' if sig['buy'] else ''}")
    print(f"[{now:%H:%M}] 診断 " + "  ".join(diag))

    # 1. 保有銘柄の決済チェック
    for t in list(s["positions"]):
        p = s["positions"][t]
        df = hist.get(t)
        if df is None or df.empty:
            continue
        since = df[df.index > pd.Timestamp(p["last_checked"])]
        stop_px = p["entry_price"] * (1 - cfg["stop_loss_pct"])
        tp_px = p["entry_price"] * (1 + cfg["take_profit_pct"])
        done = False
        for ts, bar in since.iterrows():
            if bar["Low"] <= stop_px:  # 同じ足で両方届いたら、保守的に損切りを優先
                run_rows.append(close_position(s, t, min(stop_px, bar["Open"]) * (1 - slip), now,
                                               f"損切り（-{cfg['stop_loss_pct']:.1%}に到達 {ts:%H:%M}）"))
                done = True
                break
            if bar["High"] >= tp_px:
                run_rows.append(close_position(s, t, max(tp_px, bar["Open"]) if bar["Open"] > tp_px else tp_px, now,
                                               f"利確（+{cfg['take_profit_pct']:.1%}に到達 {ts:%H:%M}）"))
                done = True
                break
        if done:
            continue
        p["last_checked"] = str(df.index[-1])
        sig = signals(df, today, cfg)
        if force:
            run_rows.append(close_position(s, t, last_px[t] * (1 - slip), now, "大引け前の手仕舞い"))
        elif sig and not sig["up"]:
            run_rows.append(close_position(s, t, last_px[t] * (1 - slip), now, "トレンド反転（短期EMAが長期EMAを下回った）"))

    # 2. 新規の買い
    if not force and in_windows(clock, cfg["entry_windows"]):
        equity = s["cash"] + sum(p["shares"] * last_px.get(t, p["entry_price"]) for t, p in s["positions"].items())
        for t, df in hist.items():
            if len(s["positions"]) >= cfg["max_positions"]:
                break
            if t in s["positions"] or s["entries_today"].get(t, 0) >= cfg["max_entries_per_ticker"]:
                continue
            sig = signals(df, today, cfg)
            if not sig or not sig["buy"]:
                continue
            price = sig["price"] * (1 + slip)
            budget = min(s["cash"], equity * cfg["max_position_pct"])
            shares = math.floor(budget / (price * cfg["lot_size"])) * cfg["lot_size"]
            if shares <= 0:
                continue  # 元手に対して高すぎる銘柄は黙って見送る
            s["cash"] -= price * shares
            s["positions"][t] = {"shares": shares, "entry_price": price, "entry_time": now.strftime("%H:%M"),
                                 "last_checked": str(df.index[-1])}
            s["entries_today"][t] = s["entries_today"].get(t, 0) + 1
            row = {"date": str(today), "time": now.strftime("%H:%M"), "ticker": t, "side": "BUY", "shares": shares,
                   "price": round(price, 1), "reason": f"ゴールデンクロス＋VWAP上（VWAP {sig['vwap']:,.1f}）"}
            append_csv(TRADES, TRADE_COLS, row)
            s["trades_today"].append(row)
            run_rows.append(row)

    equity = s["cash"] + sum(p["shares"] * last_px.get(t, p["entry_price"]) for t, p in s["positions"].items())
    msgs = []
    if run_rows:
        msgs.append(trade_message(now, run_rows, s, equity))

    # 3. 大引け後のまとめ
    if clock >= hm(cfg["summary_after"]) and not s["summary_posted"] and not s["positions"]:
        msgs.append(summary_message(today, s, equity, bench, cfg))
        sells = [r for r in s["trades_today"] if r["side"] == "SELL"]
        append_csv(DAILY, DAILY_COLS, {"date": str(today), "trades": len(sells),
                                       "wins": sum(1 for r in sells if float(r["pnl"]) > 0),
                                       "pnl": round(equity - s["day_start_equity"]), "equity": round(equity)})
        s["summary_posted"] = True

    save_state(s)
    for m in msgs:
        print(m, "\n")
        if not args.dry_run:
            report.post_slack(m)
    if not msgs:
        print(f"[{now:%H:%M}] 売買なし（保有 {len(s['positions'])}銘柄、資産 {yen(equity)}）")
    return 0


# ---------- Slackメッセージ ----------
def trade_message(now: datetime, rows: list[dict], s: dict, equity: float) -> str:
    lines = [f"⚡ *紙上デイトレ {now:%H:%M}*"]
    for r in rows:
        if r["side"] == "BUY":
            lines.append(f"🟢 買い {nm(r['ticker'])} {r['shares']}株 @{yen(r['price'])}　{r['reason']}")
        else:
            e = "💰" if float(r["pnl"]) > 0 else "🔻"
            lines.append(f"🔴 売り {nm(r['ticker'])} {r['shares']}株 @{yen(r['price'])}　"
                         f"{e}{yen(float(r['pnl']))}（{float(r['pnl_pct']):+.2%}）{r['reason']}")
    day_pnl = equity - s["day_start_equity"]
    lines.append(f"資産 {yen(equity)}（本日 {yen(day_pnl)}）　保有 {len(s['positions'])}銘柄")
    return "\n".join(lines)


SUMMARY_PROMPT = """あなたは紙上デイトレード（実際の売買はしていない想定トレード）の振り返り担当です。
渡されたJSONの事実だけを使って、日本語でカジュアルに短く振り返ってください。
ルール:
- 数字はJSONにあるものだけ使う。新しい数字を計算・推測しない。
- 将来の値動きの予測や売買推奨はしない。
- TOPIX ETFの当日騰落と比べて評価する。
- 改善アイデアは「仮説」として最大1つ。通算の決済件数が30件未満なら「まだ判断できる件数ではない」と書き、ルール変更は勧めない。
- 形式（4行）:
ひとこと: …
良かった点: …
気になる点: …
仮説メモ: …（またはなし）"""


def summary_message(today, s: dict, equity: float, bench: pd.DataFrame | None, cfg: dict) -> str:
    sells = [r for r in s["trades_today"] if r["side"] == "SELL"]
    wins = [r for r in sells if float(r["pnl"]) > 0]
    day_pnl = equity - s["day_start_equity"]
    total_pct = (equity / s["initial_cash"] - 1) * 100
    bench_pct = None
    if bench is not None:
        bt = bench[bench.index.date == today]
        if len(bt):
            bench_pct = round((bt["Close"].iloc[-1] / bt["Open"].iloc[0] - 1) * 100, 2)
    all_closed = []
    if TRADES.exists():
        with TRADES.open(encoding="utf-8") as f:
            all_closed = [r for r in csv.DictReader(f) if r["side"] == "SELL"]

    lines = [f"📘 *紙上デイトレ 本日のまとめ {today}*（{s['days']}日目）"]
    if sells:
        lines.append(f"取引 {len(sells)}回（勝ち{len(wins)}・負け{len(sells) - len(wins)}）勝率 {len(wins) / len(sells):.0%}")
    else:
        lines.append("取引なし（条件に合う場面がありませんでした）")
    lines.append(f"本日の損益 *{yen(day_pnl)}*（{day_pnl / s['day_start_equity']:+.2%}）")
    lines.append(f"資産 {yen(equity)}　通算 {total_pct:+.2f}%（元手 {yen(s['initial_cash'])}）")
    if bench_pct is not None:
        lines.append(f"TOPIX ETF(1306) 本日 {bench_pct:+.2f}%")
    lines.append(f"通算の決済 {len(all_closed)}件　本日のチェック {s.get('checks_today', 0)}回（最終 {s.get('last_check', '-')}）")
    if sells:
        lines.append("\n*■ 取引一覧*")
        for r in sells:
            lines.append(f"・{nm(r['ticker'])} {r['entry_time']}買 @{yen(float(r['entry_price']))} → {r['time']}売 "
                         f"@{yen(float(r['price']))}　{yen(float(r['pnl']))}（{float(r['pnl_pct']):+.2%}）{r['reason']}")

    facts = {"date": str(today), "day_pnl": round(day_pnl), "equity": round(equity), "total_return_pct": round(total_pct, 2),
             "topix_etf_day_pct": bench_pct, "trades_today": sells, "closed_trades_all_time": len(all_closed),
             "rules": {k: cfg[k] for k in ("ema_fast", "ema_slow", "stop_loss_pct", "take_profit_pct")}}
    comment = claude(facts)
    lines.append(f"\n🤖 *Claudeの振り返り*\n{comment}")
    lines.append("\n_※紙上トレードです。実際の売買はしていません。_")
    return "\n".join(lines)


def claude(facts: dict) -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return "（ANTHROPIC_API_KEY 未設定のためコメントなし）"
    try:
        import anthropic

        with open(BASE / "config.yaml", encoding="utf-8") as f:
            ccfg = yaml.safe_load(f)["claude"]
        msg = anthropic.Anthropic(api_key=key).messages.create(
            model=ccfg["model"], max_tokens=ccfg["max_tokens"], system=SUMMARY_PROMPT,
            messages=[{"role": "user", "content": json.dumps(facts, ensure_ascii=False, default=str)}])
        return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
    except Exception as e:
        return f"（Claudeコメント生成に失敗: {e}）"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--now", help="実行時刻を指定（YYYY-MM-DD HH:MM、JST）")
    sys.exit(run(ap.parse_args()))
