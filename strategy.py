"""売買ルール（固定ルール）。

ここはClaudeに自動で書き換えさせない部分です。
ルールを変えるときは、人が判断して config.yaml を変更します。

ルール:
  - 買い: 短期MA > 長期MA かつ 終値 > 長期MA（上昇トレンド）で未保有なら買う
  - 売り: 保有中に短期MAが長期MAを下回ったら売る
  - 損切り: 終値が買値から stop_loss_pct 以上下がったら売る
  シグナルはその日の終値で判定し、翌営業日の寄付きで約定したとみなす
  （当日の終値を見てから当日の終値で買う、という「未来の情報を使う」ズルを防ぐため）
"""
from __future__ import annotations

import pandas as pd


def trend_state(df: pd.DataFrame, short_w: int, long_w: int) -> dict | None:
    if len(df) < long_w + 1:
        return None
    close = df["Close"]
    sma_s = close.rolling(short_w).mean().iloc[-1]
    sma_l = close.rolling(long_w).mean().iloc[-1]
    last = close.iloc[-1]
    return {
        "close": float(last),
        "sma_short": float(sma_s),
        "sma_long": float(sma_l),
        "uptrend": bool(sma_s > sma_l and last > sma_l),
    }


def decide(hist: dict[str, pd.DataFrame], positions: dict, params: dict) -> list[dict]:
    """翌営業日の寄付きに出す注文のリストを返す。"""
    orders = []
    sw, lw = params["short_window"], params["long_window"]
    stop = params["stop_loss_pct"]
    for code, df in hist.items():
        st = trend_state(df, sw, lw)
        if st is None:
            continue
        held = code in positions
        if held:
            avg = positions[code]["avg_price"]
            if st["close"] <= avg * (1 - stop):
                orders.append({"ticker": code, "side": "SELL",
                               "reason": f"損切り（買値比 {st['close'] / avg - 1:+.1%}）"})
            elif st["sma_short"] < st["sma_long"]:
                # 買い条件より売り条件を緩くして、売買の往復ビンタ（ダマシ）を減らす
                orders.append({"ticker": code, "side": "SELL", "reason": "上昇トレンド終了（短期MAが長期MAを下回った）"})
        elif st["uptrend"]:
            orders.append({"ticker": code, "side": "BUY",
                           "reason": f"上昇トレンド（短期MA {st['sma_short']:,.0f} > 長期MA {st['sma_long']:,.0f}）"})
    return orders
