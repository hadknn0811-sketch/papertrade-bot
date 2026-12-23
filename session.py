"""常駐型ランナー：起動したら、その場（前場 or 後場）が終わるまで5分ごとに intraday.py を実行する。

GitHub Actions から1日数回起動される想定。
  - 9:00前に起動 → 9:05まで待って前場を開始、11:35まで
  - 昼休みに起動 → 12:30まで待って後場を開始、15:50まで（15:30以降の回でまとめを投稿）
  - 15:50以降に起動 → 何もせず終了（予備の起動が遅れて届いた場合）

テスト用:
  python session.py --demo --fast --no-git --start "2026-12-09 08:47"
"""
from __future__ import annotations

import argparse
import subprocess
import time as systime
import traceback
from argparse import Namespace
from datetime import datetime, time, timedelta

import intraday

JST = intraday.JST
SESSIONS = [  # (待ち始めの時刻, 開始, 終了)
    (time(0, 0), time(9, 5), time(11, 35)),
    (time(11, 35), time(12, 30), time(15, 50)),
]
INTERVAL_MIN = 5


def git_save(now: datetime) -> None:
    def sh(*cmd):
        return subprocess.run(cmd, capture_output=True, text=True)

    sh("git", "add", "state/")
    if sh("git", "diff", "--cached", "--quiet").returncode == 0:
        return
    sh("git", "commit", "-m", f"intraday: {now:%Y-%m-%d_%H:%M}")
    sh("git", "pull", "--rebase")
    r = sh("git", "push")
    print("[git] push", "OK" if r.returncode == 0 else f"失敗: {r.stderr.strip()}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--fast", action="store_true", help="待たずに時計を進める（テスト用）")
    ap.add_argument("--no-git", action="store_true")
    ap.add_argument("--start", help="開始時刻を指定（テスト用、YYYY-MM-DD HH:MM）")
    a = ap.parse_args()

    clock = datetime.strptime(a.start, "%Y-%m-%d %H:%M").replace(tzinfo=JST) if a.start else datetime.now(JST)

    def now() -> datetime:
        return clock if a.fast else datetime.now(JST)

    def sleep_until(t: datetime) -> None:
        nonlocal clock
        if a.fast:
            clock = max(clock, t)
            return
        while (d := (t - datetime.now(JST)).total_seconds()) > 0:
            systime.sleep(min(d, 60))

    n = now()
    if n.weekday() >= 5:
        print("[SESSION] 土日なので終了")
        return 0
    sess = next(((s, e) for w, s, e in SESSIONS if w <= n.time() < e), None)
    if not sess:
        print(f"[SESSION] {n:%H:%M} 本日の場は終了済み。何もしません")
        return 0
    start = datetime.combine(n.date(), sess[0], JST)
    end = datetime.combine(n.date(), sess[1], JST)
    msg = f"[SESSION] {n:%H:%M} 起動 → {start:%H:%M}〜{end:%H:%M} を{INTERVAL_MIN}分ごとにチェック"
    print(msg)
    if not a.dry_run:
        try:
            intraday.report.post_slack(f"🔔 紙上デイトレ：{'前場' if start.hour < 12 else '後場'}の監視を開始しました（{start:%H:%M}〜{end:%H:%M}、{INTERVAL_MIN}分ごと）")
        except Exception as e:
            print(f"[WARN] 開始通知の送信に失敗: {e}")
    sleep_until(start)

    # その日の流れに合わせて監視銘柄を選ぶ（同じ場で選定済みならやり直さない）
    try:
        import json
        import yaml
        import screen

        sess_key = "am" if start.hour < 12 else "pm"
        w = json.loads(screen.WATCH.read_text(encoding="utf-8")) if screen.WATCH.exists() else {}
        if w.get("date") == str(start.date()) and w.get("session") == sess_key:
            print(f"[SCREEN] {sess_key} は選定済み：{w.get('tickers')}")
        else:
            with open(intraday.BASE / "config.yaml", encoding="utf-8") as f:
                cfg = yaml.safe_load(f)["intraday"]
            codes, text = screen.select(sess_key, now(), cfg, demo=a.demo)
            print(text)
            if not a.dry_run:
                intraday.report.post_slack(text)
    except Exception:
        traceback.print_exc()  # 選定に失敗しても、設定の銘柄リストで監視を続ける

    nxt = start
    while now() <= end:
        t = now()
        try:
            intraday.run(Namespace(dry_run=a.dry_run, demo=a.demo,
                                   now=t.strftime("%Y-%m-%d %H:%M") if a.fast else None))
        except Exception:
            traceback.print_exc()  # 1回の失敗でループを止めない
        if not a.no_git:
            git_save(t)
        nxt += timedelta(minutes=INTERVAL_MIN)
        while nxt <= now():
            nxt += timedelta(minutes=INTERVAL_MIN)
        if nxt > end:
            break
        sleep_until(nxt)
    print(f"[SESSION] {now():%H:%M} 終了")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
