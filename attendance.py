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

イベント名や名前が名簿と少し違うとき（例: 冬メイン → 冬メインイベント）は、
Bot が確認の返信をする。投稿した本人が ✅ を押すか「はい」と返信したら、次の実行で反映する。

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
import unicodedata
from difflib import SequenceMatcher
from datetime import datetime, timedelta, timezone

import requests

API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com, 1.0)"
JST = timezone(timedelta(hours=9))
DISCORD_EPOCH_MS = 1420070400000
LOOKBACK_DAYS = 7
LOG_SHEET = "変更記録🐢"
LOG_PREFIX = "変更記録"  # この名前で始まるタブは、過去の記録としてまとめて読む
LOG_HEADERS = ["処理日時", "メッセージID", "投稿者", "イベント", "名前", "結果", "変更前", "変更後", "確認メッセージID", "投稿者ID"]
HISTORY_SHEET = "更新履歴"   # 人が読む履歴。追記だけして、書き換えない
HISTORY_HEADERS = ["日時", "イベント", "名前", "項目", "変更前", "変更後", "結果", "投稿者", "投稿者ID"]
NAME = "名前"
UPDATED = "更新日時"
CHANGES = "変更履歴"  # 名簿の右端の列。変更前の内容を、新しい順に残す
CHOICES = {"出欠": ["出席", "欠席"], "宿泊": ["あり", "なし"], "懇親会": ["出席", "欠席"]}
FREE = ["アレルギー", "備考"]
KEYS = ["イベント", NAME, *CHOICES, *FREE]
PRIVATE = set(FREE)  # 返信では中身を繰り返さない
MAX_VALUE_LENGTH = 200
PENDING = "確認待ち"
CONTACT = "イベント運営の奨学生に確認してください。なお運営者は、#春などのスレッドから確認可能です"
YES, NO = "%E2%9C%85", "%E2%9D%8C"  # ✅ ❌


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


def normalize(text: str) -> str:
    return re.sub(r"\s", "", unicodedata.normalize("NFKC", text)).lower()


def is_part(short: str, long: str) -> bool:
    """short の文字が、この順で long に含まれるか（冬メイン ⊂ 冬メインイベント）。"""
    rest = iter(long)
    return len(short) >= 2 and all(c in rest for c in short)


def similar(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def match_event(typed: str, titles: list[str]) -> tuple[str, bool]:
    """(名簿のイベント名, 確認が必要か) を返す。"""
    key = normalize(typed)
    exact = [t for t in titles if normalize(t) == key]
    if len(exact) == 1:
        return exact[0], False
    near = [t for t in titles
            if is_part(key, normalize(t)) or is_part(normalize(t), key) or similar(key, normalize(t)) >= 0.85]
    if len(near) == 1:
        return near[0], True
    options = "、".join(f"「{t}」" for t in (near or titles))
    raise Rejected(f"どのイベントか分かりません。次の中の名前で書いてください: {options}")


def match_name(typed: str, names: list[str]) -> tuple[str, bool]:
    """(名簿の名前, 確認が必要か) を返す。"""
    key = normalize(re.sub(r"(さん|様)$", "", typed.strip()))
    exact = [n for n in names if normalize(n) == key]
    if len(exact) > 1:
        raise Rejected(f"同じ名前が複数あります。{CONTACT}")
    if exact:
        return exact[0], False
    near = [n for n in names
            if (len(key) >= 2 and key in normalize(n)) or similar(key, normalize(n)) >= 0.75]
    if len(near) == 1:
        return near[0], True
    # 候補が複数のときは、ほかの人の名前を並べない
    raise Rejected("名簿の名前と一致しません。名簿どおりのフルネームで書いてください")


def resolve(roster, fields: dict) -> tuple[dict, list[str]]:
    """名簿の表記にそろえた項目と、確認が必要な読み替えの一覧を返す。"""
    event, ask_event = match_event(fields["イベント"], roster.events())
    name, ask_name = match_name(fields[NAME], roster.names(event))
    notes = []
    if ask_event:
        notes.append(f"イベント「{fields['イベント']}」→「{event}」")
    if ask_name:
        notes.append(f"名前「{fields[NAME]}」→「{name}」")
    return {**fields, "イベント": event, NAME: name}, notes


# ---- 名簿 -----------------------------------------------------------------

class Roster:
    def __init__(self):
        import gspread

        if os.environ.get("GOOGLE_CREDENTIALS"):
            client = gspread.service_account_from_dict(json.loads(os.environ["GOOGLE_CREDENTIALS"]))
        else:
            client = gspread.service_account(filename=env("GOOGLE_CREDENTIALS_FILE"))
        self.book = client.open_by_key(env("ROSTER_SPREADSHEET_ID"))
        self.log, _ = self._tab(LOG_SHEET, LOG_HEADERS)
        self.history, created = self._tab(HISTORY_SHEET, HISTORY_HEADERS)
        self._places = []
        if created:  # これまでの記録も、履歴に書き写しておく
            self.add_history([line for row in self.logs() for line in history_rows(row)])

    def _tab(self, title: str, headers: list[str]):
        """タブを開く（なければ作る）。(タブ, 作ったかどうか) を返す。"""
        import gspread

        created = False
        try:
            sheet = self.book.worksheet(title)
        except gspread.WorksheetNotFound:
            sheet = self.book.add_worksheet(title=title, rows=1000, cols=len(headers))
            created = True
        # 列を増やした版に入れ替えたときも、見出しをそろえる
        if sheet.col_count < len(headers):
            sheet.resize(cols=len(headers))
        if sheet.row_values(1) != headers:
            sheet.update([headers], "A1", value_input_option="RAW")
            sheet.freeze(rows=1)
        return sheet, created

    def events(self) -> list[str]:
        return [s.title for s in self.book.worksheets() if not is_record_tab(s.title)]

    def event(self, title: str):
        """イベント名と同じタブを返す。なければ None。"""
        if is_record_tab(title):
            return None
        return next((s for s in self.book.worksheets() if s.title == title), None)

    def names(self, title: str) -> list[str]:
        values = self.event(title).get_all_values()
        header = [h.strip() for h in values[0]] if values else []
        if NAME not in header:
            raise Rejected(f"名簿の形が想定と違います。{CONTACT}")
        column = header.index(NAME)
        return [row[column] for row in values[1:] if len(row) > column and row[column].strip()]

    def logs(self) -> list[list[str]]:
        # 「変更記録」の名前を足して残した控え（例: 変更記録🐢）も読み、二重に処理しない
        rows, self._places = [], []
        for sheet in self.book.worksheets():
            if sheet.title.startswith(LOG_PREFIX):
                for number, row in enumerate(sheet.get_all_values()[1:], start=2):
                    rows.append((row + [""] * len(LOG_HEADERS))[:len(LOG_HEADERS)])
                    self._places.append((sheet, number))
        return rows

    def add_log(self, row: list[str]):
        self.log.append_row(row, value_input_option="RAW")

    def set_log(self, index: int, row: list[str]):
        sheet, number = self._places[index]
        sheet.update([row], f"A{number}", value_input_option="RAW")

    def add_history(self, rows: list[list[str]]):
        if rows:
            self.history.append_rows(rows, value_input_option="RAW")


def is_record_tab(title: str) -> bool:
    return title.startswith(LOG_PREFIX) or title == HISTORY_SHEET


def history_rows(log: list[str]) -> list[list[str]]:
    """記録の1行を、人が読む形にする。反映した項目は1項目1行。"""
    when, _, author, event, name, result, before, after = log[:8]
    author_id = log[9] if len(log) > 9 else ""

    def line(key="", old="", new=""):
        return [when, event, name, key, old, new, result, author, author_id]

    if result == "反映":
        old, new = json.loads(before or "{}"), json.loads(after or "{}")
        if new:
            return [line(key, old.get(key, ""), new[key]) for key in new]
    return [line()]


def update_roster(roster, fields: dict, now: datetime) -> tuple[dict, dict]:
    """名簿の1行を書き換えて、(変更前, 変更後) を返す。"""
    import gspread.utils

    sheet = roster.event(fields["イベント"])
    if sheet is None:
        raise Rejected("そのイベントの名簿がありません。イベント名を確認してください")
    values = sheet.get_all_values()
    header = [h.strip() for h in values[0]] if values else []
    if NAME not in header:
        raise Rejected(f"名簿の形が想定と違います。{CONTACT}")
    column = header.index(NAME)
    rows = [i for i, row in enumerate(values[1:], start=2)
            if len(row) > column and normalize(row[column]) == normalize(fields[NAME])]
    if len(rows) != 1:
        raise Rejected("名簿にその名前がありません" if not rows
                       else f"同じ名前が複数あります。{CONTACT}")
    number = rows[0]
    current = values[number - 1] + [""] * len(header)

    before, after, cells = {}, {}, []
    for key in [*CHOICES, *FREE]:
        if key not in fields:
            continue
        if key not in header:
            raise Rejected(f"名簿に「{key}」の列がありません。{CONTACT}")
        index = header.index(key)
        if current[index] != fields[key]:
            before[key], after[key] = current[index], fields[key]
            cells.append({"range": gspread.utils.rowcol_to_a1(number, index + 1), "values": [[fields[key]]]})
    if cells:
        if UPDATED in header:
            cells.append({"range": gspread.utils.rowcol_to_a1(number, header.index(UPDATED) + 1),
                          "values": [[now.strftime("%Y/%m/%d %H:%M")]]})
        if CHANGES in header:
            index = header.index(CHANGES)
        else:  # 列がなければ、右端に作る
            index = len(header)
            if sheet.col_count <= index:
                sheet.resize(cols=index + 1)
            cells.append({"range": gspread.utils.rowcol_to_a1(1, index + 1), "values": [[CHANGES]]})
        old = current[index] if index < len(current) else ""
        line = f"{now.strftime('%m/%d %H:%M')} " + "、".join(
            f"{key}: {before[key] or '(空)'}→{after[key] or '(空)'}" for key in after)
        cells.append({"range": gspread.utils.rowcol_to_a1(number, index + 1),
                      "values": [[f"{line}\n{old}".strip()]]})
        # RAW: 投稿に「=…」と書かれても、数式として実行しない
        sheet.batch_update(cells, value_input_option="RAW")
    return before, after


def success_reply(fields: dict, before: dict, after: dict) -> str:
    if not after:
        return "名簿はすでにその内容になっています。"
    lines = [f"名簿に反映しました🐢（{fields['イベント']}）。"]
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
            if res.status_code == 204:
                return None
            if res.status_code == 429:
                time.sleep(float(res.json().get("retry_after", 1)) + 0.5)
                continue
            raise RuntimeError(f"Discord API エラー {res.status_code}")
        raise RuntimeError("Discord が混んでいます")


def snowflake_time(message_id: str) -> datetime:
    return datetime.fromtimestamp(((int(message_id) >> 22) + DISCORD_EPOCH_MS) / 1000, timezone.utc)


def display_name(author: dict) -> str:
    return author.get("global_name") or author.get("username", "")


def send_reply(discord, channel_id: str, message_id: str, text: str):
    return discord.request("POST", f"/channels/{channel_id}/messages", json={
        "content": text[:2000],
        "message_reference": {"message_id": message_id, "fail_if_not_exists": False},
        "allowed_mentions": {"parse": [], "replied_user": True},
    })


def question_text(fields: dict, notes: list[str]) -> str:
    lines = ["次のように読み替えて、名簿に反映してよいですか？", *[f"・{n}" for n in notes]]
    lines += [f"・{k}: {fields[k]}" for k in CHOICES if k in fields]
    lines.append("よければ ✅ を押すか「はい」と返信してください。違う場合は ❌ か「いいえ」です。"
                 "（次の確認のときに反映します）")
    return "\n".join(lines)


def answer_of(discord, channel_id: str, question_id: str, author_id: str, messages: list) -> str:
    """投稿した本人の返事を "yes" / "no" / "" で返す。"""
    for m in messages:
        if (m["author"]["id"] == author_id
                and (m.get("message_reference") or {}).get("message_id") == question_id):
            text = m.get("content", "").strip()
            if text.startswith("いいえ"):
                return "no"
            if text.startswith("はい"):
                return "yes"
    for emoji, answer in ((NO, "no"), (YES, "yes")):
        users = discord.request("GET", f"/channels/{channel_id}/messages/{question_id}/reactions/{emoji}")
        if any(u["id"] == author_id for u in users or []):
            return answer
    return ""


def settle_pending(discord, roster, channel_id: str, messages: list, now: datetime) -> tuple[int, int]:
    """確認待ちのうち、返事があったものを処理する。(反映, 取り消し) を返す。"""
    by_id = {m["id"]: m for m in messages}
    logs = roster.logs()
    applied = cancelled = 0
    for index, row in enumerate(logs):
        if row[5] != PENDING:
            continue
        message_id, question_id = row[1], row[8]
        original = by_id.get(message_id)
        if original is None or snowflake_time(message_id) < now - timedelta(days=LOOKBACK_DAYS):
            row[5] = "期限切れか削除"
            roster.set_log(index, row)
            continue
        answer = answer_of(discord, channel_id, question_id, original["author"]["id"], messages)
        if not answer:
            continue
        fields = json.loads(row[7])
        before, after = {}, {}
        newer = any(r[5] == "反映" and r[3:5] == row[3:5] and int(r[1]) > int(message_id) for r in roster.logs())
        if answer == "no":
            row[5], text = "取り消し", "反映しませんでした。正しい内容で、新しく投稿してください。"
        elif newer:
            row[5], text = "取り消し: 新しい変更あり", "このあとの変更を反映済みなので、この投稿は反映しませんでした。"
        else:
            try:
                before, after = update_roster(roster, fields, now.astimezone(JST))
                row[5], text = "反映", success_reply(fields, before, after)
            except Rejected as reason:
                row[5], text = f"差し戻し: {reason}", f"反映できませんでした。{reason}。"
        row[0] = now.astimezone(JST).strftime("%Y/%m/%d %H:%M:%S")
        row[6], row[7] = json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False)
        roster.set_log(index, row)
        roster.add_history(history_rows(row))
        send_reply(discord, channel_id, message_id, text)
        if row[5] == "反映":
            applied += 1
        else:
            cancelled += 1
    return applied, cancelled


def run(discord, roster, channel_id: str, now: datetime) -> tuple[int, int, int, int]:
    """(反映, 確認中, 差し戻し・取り消し, 失敗) の件数を返す。"""
    messages = discord.request("GET", f"/channels/{channel_id}/messages", params={"limit": 100})
    messages.sort(key=lambda m: int(m["id"]))  # 古い順。同じ人の変更は後のものが残る
    asked = failed = 0
    applied, rejected = settle_pending(discord, roster, channel_id, messages, now)
    done = {row[1] for row in roster.logs()}
    oldest = now - timedelta(days=LOOKBACK_DAYS)

    for message in messages:
        author = message["author"]
        if author.get("bot") or message["id"] in done or snowflake_time(message["id"]) < oldest:
            continue
        fields, before, after, question_id = None, {}, {}, ""
        try:
            fields = parse(message.get("content", ""))
            if fields is None:
                continue
            validate(fields)
            fields, notes = resolve(roster, fields)
            if notes:
                result, reply, after = PENDING, question_text(fields, notes), fields
            else:
                before, after = update_roster(roster, fields, now.astimezone(JST))
                result, reply = "反映", success_reply(fields, before, after)
        except Rejected as reason:
            result, reply = f"差し戻し: {reason}", f"反映できませんでした。{reason}。直して、新しく投稿してください。"
        except Exception as error:  # 中身は公開ログに出さない
            failed += 1
            print(f"失敗しました（{type(error).__name__}）")
            break  # 順番が入れ替わらないように、残りは次の回に回す

        try:
            if result == PENDING:
                question_id = send_reply(discord, channel_id, message["id"], reply)["id"]
            row = [
                now.astimezone(JST).strftime("%Y/%m/%d %H:%M:%S"), message["id"], display_name(author),
                (fields or {}).get("イベント", ""), (fields or {}).get(NAME, ""), result,
                json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False), question_id,
                author["id"],
            ]
            roster.add_log(row)
            roster.add_history(history_rows(row))
            if result != PENDING:
                send_reply(discord, channel_id, message["id"], reply)
        except Exception as error:
            failed += 1
            print(f"記録か返信に失敗しました（{type(error).__name__}）")
            break

        if result == PENDING:
            asked += 1
            for emoji in (YES, NO):  # 押しやすいように先に付けておく（権限がなければ省略）
                try:
                    discord.request("PUT", f"/channels/{channel_id}/messages/{question_id}/reactions/{emoji}/@me")
                except Exception:
                    pass
        elif result == "反映":
            applied += 1
        else:
            rejected += 1
    return applied, asked, rejected, failed


def main():
    discord = Discord(env("DISCORD_TOKEN"))
    channel_id = env("ATTENDANCE_CHANNEL_ID")
    try:
        applied, asked, rejected, failed = run(discord, Roster(), channel_id, datetime.now(timezone.utc))
    except Exception as error:
        sys.exit(f"失敗しました（{type(error).__name__}）。名簿の共有設定とIDを確認してください。")
    print(f"反映: {applied}件 / 確認中: {asked}件 / 差し戻し: {rejected}件 / 失敗: {failed}件")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
