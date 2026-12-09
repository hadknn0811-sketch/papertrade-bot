"""成績の集計・Claudeのコメント生成・Slack投稿。"""
from __future__ import annotations

import json
import os

import requests

SYSTEM_PROMPT = """あなたは紙上トレード（実際の売買はしていない想定トレード）の振り返り担当です。
渡されたJSONの事実だけを使って、日本語で短いコメントを書いてください。

ルール:
- 数字はJSONにあるものだけを使う。計算や推測で新しい数字を作らない。
- 将来の株価予測や「買い/売り推奨」はしない。
- 必ずベンチマーク（TOPIX ETF）と比べて評価する。
- 改善のアイデアは「仮説」として最大1つまで。決済済みの取引が20件未満なら
  「まだ判断できる件数ではない」と明記し、ルール変更は勧めない（過剰最適化を防ぐため）。
- 口調はカジュアル（です・ます調でOK、堅すぎない）。全体で5〜7行。
- 出力は以下の形式:
ひとこと: （今日の要約1行）
良かった点: （1行）
気になる点: （1行）
仮説メモ: （1行、または「なし」）
"""


def compute_metrics(equity_rows: list[dict], trades: list[dict], state: dict) -> dict:
    eqs = [float(r["equity"]) for r in equity_rows]
    peak, mdd = 0.0, 0.0
    for v in eqs:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    closed = [t for t in trades if t["side"] == "SELL" and t["pnl"] != ""]
    wins = [t for t in closed if float(t["pnl"]) > 0]
    bench = [float(r["benchmark_close"]) for r in equity_rows if r.get("benchmark_close")]
    init = state["initial_cash"]
    m = {
        "days_running": len(eqs),
        "equity": eqs[-1] if eqs else init,
        "total_return_pct": round((eqs[-1] / init - 1) * 100, 2) if eqs else 0.0,
        "day_change_pct": round((eqs[-1] / eqs[-2] - 1) * 100, 2) if len(eqs) >= 2 else 0.0,
        "max_drawdown_pct": round(mdd * 100, 2),
        "closed_trades": len(closed),
        "win_rate_pct": round(len(wins) / len(closed) * 100, 1) if closed else None,
        "realized_pnl": round(sum(float(t["pnl"]) for t in closed)),
    }
    if state.get("benchmark_start") and bench:
        b = round((bench[-1] / state["benchmark_start"] - 1) * 100, 2)
        m["benchmark_return_pct"] = b
        m["excess_return_pt"] = round(m["total_return_pct"] - b, 2)
    return m


def claude_comment(facts: dict, model: str, max_tokens: int) -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return "（ANTHROPIC_API_KEY 未設定のためコメントなし）"
    try:
        import anthropic

        client = anthropic.Anthropic(api_key=key)
        msg = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": json.dumps(facts, ensure_ascii=False, default=str)}],
        )
        return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
    except Exception as e:
        return f"（Claudeコメント生成に失敗: {e}）"


def _yen(v: float) -> str:
    return f"¥{v:,.0f}"


def build_message(date: str, m: dict, fills: list[dict], positions: dict,
                  next_orders: list[dict], comment: str, names: dict) -> str:
    def nm(t):
        return f"{t} {names.get(t, '')}".strip()

    lines = [f"📊 *紙上トレード日報 {date}*（{m['days_running']}日目）",
             f"資産 {_yen(m['equity'])}　前日比 {m['day_change_pct']:+.2f}%　通算 {m['total_return_pct']:+.2f}%"]
    if "benchmark_return_pct" in m:
        lines.append(f"TOPIX(1306) 通算 {m['benchmark_return_pct']:+.2f}% → 差 *{m['excess_return_pt']:+.2f}pt*")
    wr = "—" if m["win_rate_pct"] is None else f"{m['win_rate_pct']}%"
    lines.append(f"最大DD {m['max_drawdown_pct']:.2f}%　決済 {m['closed_trades']}件　勝率 {wr}　確定損益 {_yen(m['realized_pnl'])}")

    lines.append("\n*■ 本日の約定（寄付き）*")
    if fills:
        for f in fills:
            if f.get("status") == "約定":
                extra = f"　損益 {_yen(float(f['pnl']))}（{float(f['pnl_pct']):+.1%}）" if f["side"] == "SELL" else ""
                lines.append(f"・{nm(f['ticker'])} {f['side']} {f['shares']}株 @{_yen(f['price'])}{extra}")
            else:
                lines.append(f"・{nm(f['ticker'])} {f['side']} → {f['status']}")
    else:
        lines.append("・なし")

    lines.append("\n*■ 保有*")
    if positions:
        for t, p in positions.items():
            chg = p["last_price"] / p["avg_price"] - 1
            lines.append(f"・{nm(t)} {p['shares']}株 買値{_yen(p['avg_price'])} → {_yen(p['last_price'])}（{chg:+.1%}）")
    else:
        lines.append("・なし（全額現金）")

    lines.append("\n*■ 明日の寄付き注文（想定）*")
    if next_orders:
        for o in next_orders:
            lines.append(f"・{nm(o['ticker'])} {o['side']}：{o['reason']}")
    else:
        lines.append("・なし")

    lines.append(f"\n🤖 *Claudeの振り返り*\n{comment}")
    lines.append("\n_※紙上トレードです。実際の売買はしていません。_")
    return "\n".join(lines)


def post_slack(text: str) -> None:
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        print("[INFO] SLACK_WEBHOOK_URL 未設定。Slackには送らず表示のみ。")
        return
    r = requests.post(url, json={"text": text}, timeout=20)
    r.raise_for_status()
