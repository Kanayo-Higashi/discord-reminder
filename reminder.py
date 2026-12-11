"""
締め切り一覧を読んで、期限の前に Discord へお知らせを投稿する。

公開リポジトリでは実行ログも公開されるので、ログには行番号と件数だけを出す。

環境変数:
    DISCORD_TOKEN            Discord Bot のトークン
    CHANNEL_ID               投稿先チャンネルのID
    SPREADSHEET_ID           締め切り一覧のスプレッドシートのID
    GOOGLE_CREDENTIALS       サービスアカウントの鍵(JSON)の中身  ← GitHub Actions
    GOOGLE_CREDENTIALS_FILE  鍵ファイルのパス                    ← 自分のPC
    DRY_RUN                  1 なら投稿も記録もしない
"""

import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import requests

API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com, 1.0)"
JST = timezone(timedelta(hours=9))
SHEET_NAME = "締め切り"
HEADERS = ["期限日", "内容", "通知する日(何日前)", "通知済み(自動)"]
DEFAULT_OFFSETS = [7, 3, 1, 0]


@dataclass
class Task:
    row: int          # 一覧の中の行番号
    due: str          # 例: 2026/12/20
    title: str
    offsets: str      # 例: "7,3,0"（空なら DEFAULT_OFFSETS）
    sent: str         # 例: "2026-12-20:7,3"


def env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"{name} が設定されていません。")
    return value


def from_serial(value: float) -> str:
    """スプレッドシートの日付の中身（1899/12/30 からの日数）を 2026/12/20 の形にする。"""
    return (date(1899, 12, 30) + timedelta(days=int(value))).strftime("%Y/%m/%d")


# ---- 一覧の置き場所 -------------------------------------------------------
# 別の置き場所（カレンダーなど）にするときは、tasks() と mark() を持つクラスを足す。

class SheetSource:
    def __init__(self):
        import gspread

        if os.environ.get("GOOGLE_CREDENTIALS"):
            client = gspread.service_account_from_dict(json.loads(os.environ["GOOGLE_CREDENTIALS"]))
        else:
            client = gspread.service_account(filename=env("GOOGLE_CREDENTIALS_FILE"))
        book = client.open_by_key(env("SPREADSHEET_ID"))
        try:
            self.sheet = book.worksheet(SHEET_NAME)
        except gspread.WorksheetNotFound:
            self.sheet = book.add_worksheet(title=SHEET_NAME, rows=200, cols=len(HEADERS))
        if not self.sheet.row_values(1):
            self.sheet.update([HEADERS], "A1", value_input_option="RAW")
            self.sheet.freeze(rows=1)

    def tasks(self) -> list[Task]:
        found = []
        # 日付のセルは表示形式（12/11 など）に左右されないように、中の値でも読む
        raw = self.sheet.get_values("A:A", value_render_option="UNFORMATTED_VALUE",
                                    date_time_render_option="SERIAL_NUMBER")
        for number, row in enumerate(self.sheet.get_all_values()[1:], start=2):
            due, title, offsets, sent = (row + [""] * 4)[:4]
            value = raw[number - 1][0] if len(raw) >= number and raw[number - 1] else None
            if isinstance(value, (int, float)):
                due = from_serial(value)
            if due.strip() or title.strip():
                found.append(Task(number, due.strip(), title.strip(), offsets.strip(), sent.strip()))
        return found

    def mark(self, task: Task, value: str):
        self.sheet.update([[value]], f"D{task.row}", value_input_option="RAW")


# ---- 通知するかどうかの判断 -----------------------------------------------

def parse_date(text: str) -> date:
    return datetime.strptime(text.replace("-", "/"), "%Y/%m/%d").date()


def parse_offsets(text: str) -> list[int]:
    if not text:
        return DEFAULT_OFFSETS
    for mark in ("、", "，"):
        text = text.replace(mark, ",")
    values = [int(part) for part in text.split(",") if part.strip()]
    if not values or min(values) < 0:
        raise ValueError("通知する日は 0 以上の数字です")
    return values


def plan(task: Task, today: date) -> tuple[str, str] | None:
    """送るべきなら (本文, 送ったあとの記録) を返す。"""
    if not task.title:
        raise ValueError("内容が空です")
    due = parse_date(task.due)
    left = (due - today).days
    if left < 0:
        return None

    # 記録は期限日とセット。期限日を変えたら、改めて通知する
    key, _, done_text = task.sent.partition(":")
    done = {int(x) for x in done_text.split(",") if x.isdigit()} if key == due.isoformat() else set()

    # 実行が抜けた日があっても取りこぼさないように、過ぎた分もまとめて1通にする
    reached = {n for n in parse_offsets(task.offsets) if n >= left and n not in done}
    if not reached:
        return None

    day = f"{due.month}/{due.day}"
    if left == 0:
        text = f"【リマインド】今日が{task.title}の締め切りです（{day}）"
    else:
        text = f"【リマインド】{task.title}の締め切りまであと{left}日です（{day}）"
    record = due.isoformat() + ":" + ",".join(str(n) for n in sorted(done | reached, reverse=True))
    return text, record


# ---- 投稿 -----------------------------------------------------------------

def post(token: str, channel_id: str, text: str):
    for _ in range(5):
        res = requests.post(
            f"{API}/channels/{channel_id}/messages",
            headers={"Authorization": f"Bot {token}", "User-Agent": USER_AGENT},
            # 内容に @everyone などが書かれていても、通知は飛ばさない
            json={"content": text[:2000], "allowed_mentions": {"parse": []}},
            timeout=30,
        )
        if res.status_code == 200:
            return
        if res.status_code == 429:
            time.sleep(float(res.json().get("retry_after", 1)) + 0.5)
            continue
        raise RuntimeError(f"Discord API エラー {res.status_code}")
    raise RuntimeError("Discord が混んでいて投稿できませんでした")


def run(source, send, today: date, dry_run: bool = False) -> tuple[int, int]:
    sent = failed = 0
    for task in source.tasks():
        try:
            result = plan(task, today)
            if result is None:
                continue
            text, record = result
            if not dry_run:
                send(text)
                source.mark(task, record)  # 1通ごとにすぐ記録して、二重送信を防ぐ
            sent += 1
            print(f"{task.row}行目: {'送る予定' if dry_run else '送信しました'}")
        except ValueError:
            failed += 1
            print(f"{task.row}行目: 期限日（例 2026/12/20）、内容、通知する日の書き方を確認してください")
        except Exception as error:  # 中身は公開ログに出さない
            failed += 1
            print(f"{task.row}行目: 失敗しました（{type(error).__name__}）")
    return sent, failed


def main():
    dry_run = os.environ.get("DRY_RUN", "").strip() in ("1", "true")
    token, channel_id = env("DISCORD_TOKEN"), env("CHANNEL_ID")
    try:
        source = SheetSource()
    except Exception as error:
        sys.exit(f"スプレッドシートを開けませんでした（{type(error).__name__}）。共有設定とIDを確認してください。")

    today = datetime.now(JST).date()
    sent, failed = run(source, lambda text: post(token, channel_id, text), today, dry_run)
    print(f"{'送る予定' if dry_run else '送信'}: {sent}件 / 失敗: {failed}件")
    if failed:
        sys.exit(1)  # 失敗は GitHub からメールで気づけるようにする


if __name__ == "__main__":
    main()
