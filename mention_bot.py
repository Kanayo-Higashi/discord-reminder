"""
Bot へのメンションを見つけて返事をする（段階1: AI を使わず決まった文で返す）。

GitHub Actions で数分おきに実行する。公開リポジトリではログも公開されるので、
ログには件数だけを出す。

環境変数:
    DISCORD_TOKEN            Discord Bot のトークン
    MENTION_CHANNEL_IDS      返事をしてよいチャンネルのID（複数ならカンマ区切り）
    SPREADSHEET_ID           返信記録を置くスプレッドシートのID
    GOOGLE_CREDENTIALS       サービスアカウントの鍵(JSON)の中身  ← GitHub Actions
    GOOGLE_CREDENTIALS_FILE  鍵ファイルのパス                    ← 自分のPC
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com, 1.0)"
JST = timezone(timedelta(hours=9))
DISCORD_EPOCH_MS = 1420070400000
LOG_SHEET = "返信記録"
HEADERS = ["返信した日時", "メッセージID", "チャンネルID"]
DAILY_LIMIT = 20          # 1日の返事の上限
MAX_REPLY_LENGTH = 500    # 返事の長さの上限
LOOKBACK_HOURS = 24       # これより古いメンションには返事をしない
FIXED_REPLY = "メンションを受け取りました。（テスト中のため、決まった文で返しています）"


def env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"{name} が設定されていません。")
    return value


class Discord:
    def __init__(self, token: str):
        self.headers = {"Authorization": f"Bot {token}", "User-Agent": USER_AGENT}

    def request(self, method: str, path: str, **kwargs):
        for _ in range(5):
            res = requests.request(method, API + path, headers=self.headers, timeout=30, **kwargs)
            if res.status_code == 200:
                return res.json()
            if res.status_code == 429:
                time.sleep(float(res.json().get("retry_after", 1)) + 0.5)
                continue
            raise RuntimeError(f"Discord API エラー {res.status_code}")
        raise RuntimeError("Discord が混んでいます")


class ReplyLog:
    """返事をしたメッセージの記録。二重返信の防止と、1日の回数の数え上げに使う。"""

    def __init__(self):
        import gspread

        if os.environ.get("GOOGLE_CREDENTIALS"):
            client = gspread.service_account_from_dict(json.loads(os.environ["GOOGLE_CREDENTIALS"]))
        else:
            client = gspread.service_account(filename=env("GOOGLE_CREDENTIALS_FILE"))
        book = client.open_by_key(env("SPREADSHEET_ID"))
        try:
            self.sheet = book.worksheet(LOG_SHEET)
        except gspread.WorksheetNotFound:
            self.sheet = book.add_worksheet(title=LOG_SHEET, rows=1000, cols=len(HEADERS))
        if not self.sheet.row_values(1):
            self.sheet.update([HEADERS], "A1", value_input_option="RAW")
            self.sheet.freeze(rows=1)

    def rows(self) -> list[list[str]]:
        return self.sheet.get_all_values()[1:]

    def add(self, now: datetime, message_id: str, channel_id: str):
        # RAW にしないと、長いIDが数字に丸められる
        self.sheet.append_row([now.strftime("%Y/%m/%d %H:%M:%S"), message_id, channel_id],
                              value_input_option="RAW")


def snowflake_time(message_id: str) -> datetime:
    return datetime.fromtimestamp(((int(message_id) >> 22) + DISCORD_EPOCH_MS) / 1000, timezone.utc)


def mentions_bot(message: dict, bot_id: str, bot_roles: set[str]) -> bool:
    content = message.get("content", "")
    if f"<@{bot_id}>" in content or f"<@!{bot_id}>" in content:
        return True
    # Bot と同じ名前のロールを選んでメンションした場合も拾う
    return bool(bot_roles & set(message.get("mention_roles", [])))


def find_mentions(discord, channel_id: str, bot_id: str, now: datetime) -> list[dict]:
    """まだ返事をしていないメンションを、古い順に返す。"""
    channel = discord.request("GET", f"/channels/{channel_id}")
    member = discord.request("GET", f"/guilds/{channel['guild_id']}/members/{bot_id}")
    # ボット専用のロールだけを対象にする（全員が持つロールへのメンションでは反応しない）
    roles = discord.request("GET", f"/guilds/{channel['guild_id']}/roles")
    own_roles = {r["id"] for r in roles
                 if r["id"] in member.get("roles", []) and (r.get("tags") or {}).get("bot_id") == bot_id}

    messages = discord.request("GET", f"/channels/{channel_id}/messages", params={"limit": 100})
    answered = {(m.get("message_reference") or {}).get("message_id")
                for m in messages if m["author"]["id"] == bot_id}
    oldest = now - timedelta(hours=LOOKBACK_HOURS)
    found = [
        m for m in messages
        if not m["author"].get("bot")
        and mentions_bot(m, bot_id, own_roles)
        and m["id"] not in answered
        and snowflake_time(m["id"]) >= oldest
    ]
    return sorted(found, key=lambda m: int(m["id"]))


def make_reply(message: dict) -> str:
    """段階2では、ここで AI を呼ぶ。"""
    return FIXED_REPLY


def run(discord, open_log, channel_ids: list[str], now: datetime) -> tuple[int, int]:
    bot_id = discord.request("GET", "/users/@me")["id"]
    pending = []
    failed = 0
    for number, channel_id in enumerate(channel_ids, start=1):
        try:
            pending += [(channel_id, m) for m in find_mentions(discord, channel_id, bot_id, now)]
        except Exception as error:
            failed += 1
            print(f"{number}番目のチャンネルを読めませんでした（{type(error).__name__}）")
    if not pending:
        return 0, failed

    log = open_log()  # 記録を開けないときは、返事をしない
    rows = log.rows()
    done = {row[1] for row in rows if len(row) > 1}
    today = now.astimezone(JST).strftime("%Y/%m/%d")
    count = sum(1 for row in rows if row and row[0].startswith(today))

    sent = 0
    for channel_id, message in pending:
        if message["id"] in done:
            continue
        if count >= DAILY_LIMIT:
            print("1日の上限に達したので、返事をしません")
            break
        try:
            discord.request("POST", f"/channels/{channel_id}/messages", json={
                "content": make_reply(message)[:MAX_REPLY_LENGTH],
                "message_reference": {"message_id": message["id"]},
                # @everyone などは飛ばさず、呼んだ本人にだけ通知する
                "allowed_mentions": {"parse": [], "replied_user": True},
            })
            log.add(now.astimezone(JST), message["id"], channel_id)
            sent += 1
            count += 1
        except Exception as error:
            failed += 1
            print(f"返事に失敗しました（{type(error).__name__}）")
    return sent, failed


def main():
    discord = Discord(env("DISCORD_TOKEN"))
    channel_ids = [c.strip() for c in env("MENTION_CHANNEL_IDS").split(",") if c.strip().isdigit()]
    if not channel_ids:
        sys.exit("MENTION_CHANNEL_IDS はチャンネルID（数字）で指定してください。")
    try:
        sent, failed = run(discord, ReplyLog, channel_ids, datetime.now(timezone.utc))
    except Exception as error:  # 中身は公開ログに出さない
        sys.exit(f"失敗しました（{type(error).__name__}）")
    print(f"返事: {sent}件 / 失敗: {failed}件")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
