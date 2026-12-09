# 紙上トレードBot（Slack日報つき）

実際の売買はせずに、固定ルールで想定売買を毎日まわして、結果をSlackに投稿します。
GitHub Actionsで動くので、PCを起動しっぱなしにする必要はありません。

## 仕組み

```
平日17:00 JST（GitHub Actions）
  ↓
株価取得（yfinance、日足）
  ↓
① 前日に決めた注文を、今日の寄付き価格で約定したとみなす（スリッページ込み）
② 今日の終値で資産を評価 → state/ に記録
③ 固定ルールで翌日の注文を決める        ← Claudeは関与しない
④ Claudeが振り返りコメントを書く        ← 事実の要約と仮説メモだけ
  ↓
Slackに日報を投稿
```

ルールの変更（config.yaml）は**人が判断して行います**。Claudeの「仮説メモ」は参考情報として扱ってください。

## セットアップ（15分くらい）

1. **GitHubで非公開（Private）リポジトリを作る**して、このフォルダの中身をpushする
2. **Slack Incoming Webhook を作る**
   - https://api.slack.com/apps → Create New App → Incoming Webhooks をON → 投稿先チャンネルを選ぶ → Webhook URLをコピー
3. **Claude APIキーを用意する**（https://console.anthropic.com）
4. GitHubリポジトリの **Settings → Secrets and variables → Actions** で次の2つを登録する
   - `ANTHROPIC_API_KEY`
   - `SLACK_WEBHOOK_URL`
5. **Actionsタブ → 紙上トレード日報 → Run workflow** で手動実行してみる → Slackに届けば完了

あとは平日の17:00ごろに自動で実行されます。

## ローカルで試す

```bash
pip install -r requirements.txt
python main.py --demo --dry-run                      # 擬似データで、Slackに送らず表示
python main.py --dry-run                             # 実データで、Slackに送らず表示
```

※ローカルで試したあとは `state/` の中身（.gitkeep以外）を消してからpushしてください。消さないと、テストの売買記録がそのまま残ります。

## ファイル

| ファイル | 役割 |
|---|---|
| `config.yaml` | 銘柄・元手・ルールのパラメータ |
| `strategy.py` | 売買ルール（25日/75日移動平均＋8%損切り） |
| `broker.py` | 想定口座（約定・記録） |
| `report.py` | 成績集計・Claudeコメント・Slack投稿 |
| `state/` | 口座の状態・約定履歴・資産推移（毎日自動でコミット） |

## 運用ルール（過剰最適化を防ぐために）

- **ルールは最低3か月、または決済20件までは変えない**
- 変えるときは「なぜ変えるか」をコミットメッセージに書く
- 成績は**必ずTOPIX（1306）と比べる**。プラスでもTOPIXに負けていたら、何もしないほうが良かったということ

## 注意

- yfinanceはYahoo Financeの非公式なデータ取得ライブラリです。仕様変更で止まることがあります
- 1306（TOPIX ETF）は配当を含まない価格で比べています
- 本番の売買に移すときは、データ取得と発注をkabuステーションAPI（Windows＋kabuステーションの常時起動が必要）に置き換えます
