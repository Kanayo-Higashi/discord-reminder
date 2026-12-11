"""
出欠変更チャンネルの投稿を読んで、出欠名簿を書き換える（AI は使わない）。

投稿の書き方（1行に1項目）:
    イベント：冬メインイベント      ← 名簿のタブ名と同じ
    名前：テスト花子                ← 名簿の名前と同じ
    出欠：欠席
    宿泊：なし                      ← 以下は省略できる（省略した項目は変えない）
    懇親会：欠席
    アレルギー：あり
    備考：〇〇

公開リポジトリではログも公開されるので、ログには件数だけを出す。

環境変数:
    DISCORD_TOKEN            Discord Bot のトークン
    ATTENDANCE_CHANNEL_ID    出欠変更チャンネルのID
    ROSTER_SPREADSHEET_ID    出欠名簿のスプレッドシートのID
    GOOGLE_CREDENTIALS       サービスアカウントの鍵(JSON)の中身  ← GitHub Actions
    GOOGLE_CREDENTIALS_FILE  鍵ファイルのパス                    ← 自分のPC
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com, 1.0)"
JST = timezone(timedelta(hours=9))
DISCORD_EPOCH_MS = 1420070400000
LOOKBACK_DAYS = 7
LOG_SHEET = "変更記録"
LOG_HEADERS = ["処理日時", "メッセージID", "投稿者", "イベント", "名前", "結果", "変更前", "変更後"]
NAME = "名前"
UPDATED = "更新日時"
CHOICES = {"出欠": ["出席", "欠席"], "宿泊": ["あり", "なし"], "懇親会": ["出席", "欠席"]}
FREE = ["アレルギー", "備考"]
KEYS = ["イベント", NAME, *CHOICES, *FREE]
PRIVATE = set(FREE)  # 返信では中身を繰り返さない
MAX_VALUE_LENGTH = 200


class Rejected(ValueError):
    """投稿の内容が原因で反映できないとき。理由は投稿者への返信に使う。"""


def env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"{name} が設定されていません。")
    return value


# ---- 投稿の読み取り -------------------------------------------------------

def parse(content: str) -> dict | None:
    """書式の投稿なら項目の辞書を返す。ふつうの会話なら None。"""
    fields: dict[str, str] = {}
    doubled = False
    for line in content.splitlines():
        match = re.match(r"^\s*([^：:]+?)\s*[：:]\s*(.*?)\s*$", line)
        if match and match[1] in KEYS and match[2]:
            doubled = doubled or match[1] in fields
            fields[match[1]] = match[2]
    if not ({NAME, "イベント"} & fields.keys() and len(fields) >= 2):
        return None
    if doubled:
        raise Rejected("同じ項目が2回書かれています。1回の投稿は1人分にしてください")
    return fields


def validate(fields: dict):
    missing = [k for k in ("イベント", NAME, "出欠") if k not in fields]
    if missing:
        raise Rejected("「" + "」「".join(missing) + "」を書いてください")
    for key, allowed in CHOICES.items():
        if key in fields and fields[key] not in allowed:
            raise Rejected(f"「{key}」は「{'」か「'.join(allowed)}」で書いてください")
    if any(len(v) > MAX_VALUE_LENGTH for v in fields.values()):
        raise Rejected(f"1つの項目は{MAX_VALUE_LENGTH}文字までにしてください")


def normalize(name: str) -> str:
    return re.sub(r"\s", "", name)


# ---- 名簿 -----------------------------------------------------------------

class Roster:
    def __init__(self):
        import gspread

        if os.environ.get("GOOGLE_CREDENTIALS"):
            client = gspread.service_account_from_dict(json.loads(os.environ["GOOGLE_CREDENTIALS"]))
        else:
            client = gspread.service_account(filename=env("GOOGLE_CREDENTIALS_FILE"))
        self.book = client.open_by_key(env("ROSTER_SPREADSHEET_ID"))
        try:
            self.log = self.book.worksheet(LOG_SHEET)
        except gspread.WorksheetNotFound:
            self.log = self.book.add_worksheet(title=LOG_SHEET, rows=1000, cols=len(LOG_HEADERS))
        if not self.log.row_values(1):
            self.log.update([LOG_HEADERS], "A1", value_input_option="RAW")
            self.log.freeze(rows=1)

    def done(self) -> set[str]:
        return {row[1] for row in self.log.get_all_values()[1:] if len(row) > 1}

    def add_log(self, row: list[str]):
        self.log.append_row(row, value_input_option="RAW")

    def event(self, title: str):
        """イベント名と同じタブを返す。なければ None。"""
        if title == LOG_SHEET:
            return None
        return next((s for s in self.book.worksheets() if s.title.strip() == title), None)


def update_roster(roster, fields: dict, now: datetime) -> tuple[dict, dict]:
    """名簿の1行を書き換えて、(変更前, 変更後) を返す。"""
    import gspread.utils

    sheet = roster.event(fields["イベント"])
    if sheet is None:
        raise Rejected("そのイベントの名簿がありません。イベント名を確認してください")
    values = sheet.get_all_values()
    header = [h.strip() for h in values[0]] if values else []
    if NAME not in header:
        raise Rejected("名簿の形が想定と違います。管理者に確認してください")
    column = header.index(NAME)
    rows = [i for i, row in enumerate(values[1:], start=2)
            if len(row) > column and normalize(row[column]) == normalize(fields[NAME])]
    if len(rows) != 1:
        raise Rejected("名簿にその名前がありません" if not rows
                       else "同じ名前が複数あります。管理者に直接連絡してください")
    number = rows[0]
    current = values[number - 1] + [""] * len(header)

    before, after, cells = {}, {}, []
    for key in [*CHOICES, *FREE]:
        if key not in fields:
            continue
        if key not in header:
            raise Rejected(f"名簿に「{key}」の列がありません。管理者に確認してください")
        index = header.index(key)
        if current[index] != fields[key]:
            before[key], after[key] = current[index], fields[key]
            cells.append({"range": gspread.utils.rowcol_to_a1(number, index + 1), "values": [[fields[key]]]})
    if cells:
        if UPDATED in header:
            cells.append({"range": gspread.utils.rowcol_to_a1(number, header.index(UPDATED) + 1),
                          "values": [[now.strftime("%Y/%m/%d %H:%M")]]})
        # RAW: 投稿に「=…」と書かれても、数式として実行しない
        sheet.batch_update(cells, value_input_option="RAW")
    return before, after


def success_reply(fields: dict, before: dict, after: dict) -> str:
    if not after:
        return "名簿はすでにその内容になっています。"
    lines = [f"名簿に反映しました（{fields['イベント']}）。"]
    for key, value in after.items():
        lines.append(f"・{key}: 更新しました" if key in PRIVATE
                     else f"・{key}: {before[key] or '(空)'} → {value}")
    return "\n".join(lines)


# ---- Discord --------------------------------------------------------------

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


def snowflake_time(message_id: str) -> datetime:
    return datetime.fromtimestamp(((int(message_id) >> 22) + DISCORD_EPOCH_MS) / 1000, timezone.utc)


def run(discord, roster, channel_id: str, now: datetime) -> tuple[int, int, int]:
    """(反映, 差し戻し, 失敗) の件数を返す。"""
    messages = discord.request("GET", f"/channels/{channel_id}/messages", params={"limit": 100})
    messages.sort(key=lambda m: int(m["id"]))  # 古い順。同じ人の変更は後のものが残る
    done = roster.done()
    oldest = now - timedelta(days=LOOKBACK_DAYS)
    applied = rejected = failed = 0

    for message in messages:
        author = message["author"]
        if author.get("bot") or message["id"] in done or snowflake_time(message["id"]) < oldest:
            continue
        fields, before, after = None, {}, {}
        try:
            fields = parse(message.get("content", ""))
            if fields is None:
                continue
            validate(fields)
            before, after = update_roster(roster, fields, now.astimezone(JST))
            result, reply = "反映", success_reply(fields, before, after)
        except Rejected as reason:
            result, reply = f"差し戻し: {reason}", f"反映できませんでした。{reason}。直して、新しく投稿してください。"
        except Exception as error:  # 中身は公開ログに出さない
            failed += 1
            print(f"失敗しました（{type(error).__name__}）")
            break  # 順番が入れ替わらないように、残りは次の回に回す

        try:
            roster.add_log([
                now.astimezone(JST).strftime("%Y/%m/%d %H:%M:%S"), message["id"],
                author.get("global_name") or author.get("username", ""),
                (fields or {}).get("イベント", ""), (fields or {}).get(NAME, ""), result,
                json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
            ])
            discord.request("POST", f"/channels/{channel_id}/messages", json={
                "content": reply[:2000],
                "message_reference": {"message_id": message["id"]},
                "allowed_mentions": {"parse": [], "replied_user": True},
            })
        except Exception as error:
            failed += 1
            print(f"記録か返信に失敗しました（{type(error).__name__}）")
            break
        if result == "反映":
            applied += 1
        else:
            rejected += 1
    return applied, rejected, failed


def main():
    discord = Discord(env("DISCORD_TOKEN"))
    channel_id = env("ATTENDANCE_CHANNEL_ID")
    try:
        applied, rejected, failed = run(discord, Roster(), channel_id, datetime.now(timezone.utc))
    except Exception as error:
        sys.exit(f"失敗しました（{type(error).__name__}）。名簿の共有設定とIDを確認してください。")
    print(f"反映: {applied}件 / 差し戻し: {rejected}件 / 失敗: {failed}件")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
