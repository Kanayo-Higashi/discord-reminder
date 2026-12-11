# deadline reminder

スプレッドシートの締め切り一覧を読み、期限の前に Discord へお知らせを投稿します（GitHub Actions）。

## 一覧の書き方（「締め切り」タブ）

| 期限日 | 内容 | 通知する日(何日前) | 通知済み(自動) |
|---|---|---|---|
| 2026/12/20 | 〇〇の提出 | （空なら 7,3,1,0） | 書かない |

## Secrets

`DISCORD_TOKEN` / `CHANNEL_ID` / `SPREADSHEET_ID` / `GOOGLE_CREDENTIALS`

値はコードやファイルに書かないでください。

## 注意

公開リポジトリは、60日間変更がないと定期実行が止まります。
