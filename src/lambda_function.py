"""就活Action bot

1つのファイルで2つの役割を持つ。
- LINEからのメッセージ（関数URL経由） → 登録・一覧・完了などに返信する
- 決まった時間の実行（EventBridge）     → 朝と夜に予定を通知する

同じコードを job-deadline-notifier と line-webhook の両方に貼り付けて使う。
"""
import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import unicodedata
import urllib.parse
import urllib.request
import uuid

import boto3

# ---------- 環境変数 ----------
TABLE_NAME = os.environ["TABLE_NAME"]                           # job-deadlines
LINE_TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]            # チャネルアクセストークン
LINE_USER_ID = os.environ["LINE_USER_ID"]                       # 自分のユーザーID
LINE_SECRET = os.environ.get("LINE_CHANNEL_SECRET", "")         # 受付用の関数だけ必要
DAYS_AHEAD = int(os.environ.get("DAYS_AHEAD", "3"))             # 朝の通知で何日先まで出すか

JST = datetime.timezone(datetime.timedelta(hours=9))
WEEKDAYS = "月火水木金土日"
NO_TIME = "99:99"  # 時刻なしの予定を、同じ日の最後に並べるための値

table = boto3.resource("dynamodb").Table(TABLE_NAME)

HELP_TEXT = """【使い方】
■ 登録（ふつうの文章でOK・順番も自由）
・12月23日にDTSで説明会ある
・DTSが来週金曜の15時から一次面接
・ESの締め切り 12/10 Qsol
・12/4 14:00〜15:00 リボルブ・シス 説明会
（日付：12/23・12月23日・23日・明日・金曜・来週月曜
　時刻：14:00・14時・14時半・午後2時・〜16:30）

■ 聞く（ふつうに質問してOK）
・12月23日って予定あったっけ？
・DTSの説明会いつだっけ？
・来週なにある？　・次の予定は？

・DTSって何時から？　・説明会何件ある？
・サーバーワークスまであと何日？　・12月後半の予定は？
・来週の水曜空いてる？　・DTSの説明会終わったっけ？

■ まとめて・メールから登録
・案内メールの本文を丸ごと貼る → 日時と企業名を読み取って候補を表示
・日時部分を空行で区切って貼れば、何件でもまとめて登録

■ 報告する
・Qsolの面談終わった / 書類提出完了　→ 完了に
・登録していない予定 → 実績として記録を提案
・DTSの説明会を12/24に変更　→ 変更の確認
・DTSの説明会キャンセルになった　→ 削除の確認
・サーバーワークス通過した！　→ 完了の確認
・終わったやつ見せて　→ 実績

■ 見る
・一覧　・今日　・明日　・今週
・詳細 1　（変更・削除ボタン付きで表示）
・一覧の予定を押すと、日付・時刻・企業名・予定名・メモの変更や削除ができます
・実績　（完了した予定）

■ 操作（番号は「一覧」の番号）
・完了 1　/ 完了 サーバーワークス
・変更 1 12/20 15:00
・メモ 1 持ち物：履歴書
・削除 1
・戻す 1　（「実績」の番号。完了を取り消す）

■ 振り返り
・面接などを完了にすると、振り返りを聞きます
・同じ企業の次の選考の前日に、前回の振り返りを通知
・振り返り　（一覧）／振り返り 1 内容　（あとから追加）

■ 通知
・毎朝8時：今日と3日以内の予定、期限切れ
・毎晩21時：明日の予定があるときだけ"""


# ====================================================================
# LINEとのやり取り
# ====================================================================

def verify_signature(body_bytes, signature):
    """届いたリクエストが本当にLINEから来たものかを確かめる"""
    if not LINE_SECRET:
        return False
    mac = hmac.new(LINE_SECRET.encode("utf-8"), body_bytes, hashlib.sha256).digest()
    expected = base64.b64encode(mac).decode("utf-8")
    return hmac.compare_digest(expected, signature or "")


def quick_reply(labels_and_texts):
    """返信の下に出るボタン（最大13個）"""
    items = []
    for label, text in labels_and_texts[:13]:
        items.append({
            "type": "action",
            "action": {"type": "message", "label": label[:20], "text": text},
        })
    return {"items": items} if items else None


def text_message(content, quick=None):
    """文字列ならテキスト、dictならFlexメッセージとして送る"""
    if isinstance(content, dict):
        message = dict(content)
    else:
        message = {"type": "text", "text": content[:5000]}
    if quick:
        message["quickReply"] = quick
    return message


def call_line_api(path, payload):
    request = urllib.request.Request(
        f"https://api.line.me/v2/bot/message/{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {LINE_TOKEN}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status


def reply(reply_token, text, quick=None):
    """返信（無料。月の送信数に数えられない）"""
    return call_line_api("reply", {"replyToken": reply_token, "messages": [text_message(text, quick)]})


def push(text, quick=None):
    """こちらから送る通知（月200通までの無料枠に数えられる）"""
    return call_line_api("push", {"to": LINE_USER_ID, "messages": [text_message(text, quick)]})


# ====================================================================
# 日付と表示
# ====================================================================

def now():
    return datetime.datetime.now(JST)


def today():
    return now().date()


def fmt_date(d):
    return f"{d.month}/{d.day}({WEEKDAYS[d.weekday()]})"


def when_label(d):
    days_left = (d - today()).days
    if days_left < 0:
        return f"{-days_left}日超過"
    if days_left == 0:
        return "今日"
    if days_left == 1:
        return "明日"
    return f"あと{days_left}日"


def line_for(index, d, item, show_when=True):
    """1件分の表示"""
    time_part = f" {item['time']}" if item.get("time") else ""
    memo_mark = " 📝" if item.get("memo") else ""
    when = f"【{when_label(d)}】" if show_when else ""
    head = f"{index}. " if index else "・"
    return f"{head}{fmt_date(d)}{time_part} {item.get('company', '')}：{item.get('task', '')}{when}{memo_mark}"


DATE_PATTERNS = [
    # 2026/12/17、2026-12-17、12/17、12-17
    (re.compile(r"^(?:(\d{4})[/\-])?(\d{1,2})[/\-](\d{1,2})(?=\s|$)"), "md"),
    # 12月17日
    (re.compile(r"^(\d{1,2})月(\d{1,2})日"), "jp"),
    # 今日・明日・明後日
    (re.compile(r"^(今日|きょう|明日|あした|明後日|あさって)(?=\s|$)"), "rel"),
    # 金曜、金曜日、来週月曜
    (re.compile(r"^(来週)?(月|火|水|木|金|土|日)曜日?(?=\s|$)"), "wd"),
]
TIME_PATTERN = re.compile(r"^(\d{1,2})(?::(\d{2})|時(?:(\d{1,2})分)?|時半)(?=\s|$)")


def parse_date_and_time(text):
    """先頭の日付（と時刻）を読み取る。戻り値: (日付, 時刻 or None, 残りの文字列)。
    日付がなければ (None, None, text)。日付が不正なら ValueError。"""
    t = today()
    for pattern, kind in DATE_PATTERNS:
        m = pattern.match(text)
        if not m:
            continue
        rest = text[m.end():].strip()
        if kind == "md":
            year, month, day = m.groups()
            if year:
                d = datetime.date(int(year), int(month), int(day))
            else:
                d = datetime.date(t.year, int(month), int(day))
                if d < t - datetime.timedelta(days=7):  # 1週間以上前なら来年とみなす
                    d = datetime.date(t.year + 1, int(month), int(day))
        elif kind == "jp":
            month, day = m.groups()
            d = datetime.date(t.year, int(month), int(day))
            if d < t - datetime.timedelta(days=7):
                d = datetime.date(t.year + 1, int(month), int(day))
        elif kind == "rel":
            word = m.group(1)
            offset = {"今日": 0, "きょう": 0, "明日": 1, "あした": 1, "明後日": 2, "あさって": 2}[word]
            d = t + datetime.timedelta(days=offset)
        else:  # 曜日
            next_week, wd_char = m.groups()
            wd = WEEKDAYS.index(wd_char)
            if next_week:
                next_monday = t + datetime.timedelta(days=7 - t.weekday())
                d = next_monday + datetime.timedelta(days=wd)
            else:
                d = t + datetime.timedelta(days=(wd - t.weekday()) % 7)

        time_str = None
        tm = TIME_PATTERN.match(rest)
        if tm:
            hour = int(tm.group(1))
            minute = int(tm.group(2) or tm.group(3) or (30 if tm.group(0).endswith("半") else 0))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError("bad time")
            time_str = f"{hour:02d}:{minute:02d}"
            rest = rest[tm.end():].strip()
        return d, time_str, rest
    return None, None, text


# ====================================================================
# 自由な文章からの読み取り（順番バラバラでもOK）
#   例：「12月23日にDTSで説明会ある」「DTSが12月23日に説明会がある」
#       「来週金曜の15時からボードルアの一次面接」「ESの締め切り 12/10 Qsol」
# ====================================================================

# 予定の種類。長いものから順に探す（「一次面接」を「面接」より先に）
TASK_WORDS = [
    "カジュアル面談", "グループディスカッション", "グループ面接", "エントリーシート",
    "会社説明会", "オンライン説明会", "合同説明会", "座談会", "説明会", "セミナー",
    "一次面接", "二次面接", "三次面接", "最終面接", "役員面接", "1次面接", "2次面接", "3次面接",
    "人事面接", "技術面接", "面接", "面談",
    "1dayインターン", "1dayインターンシップ", "インターンシップ", "インターン", "1day", "ワークショップ",
    "webテスト", "Webテスト", "WEBテスト", "適性検査", "SPI", "TAP", "玉手箱", "テストセンター", "筆記試験", "筆記",
    "ES提出", "ES", "書類提出", "書類", "履歴書", "エントリー", "本エントリー", "応募",
    "締切", "提出", "申込", "GD", "OB訪問", "内定者懇親会", "懇親会", "選考", "結果連絡", "内定",
]
TASK_WORDS.sort(key=len, reverse=True)

# 場所や形式。予定の種類のうしろに付け足す
MODIFIER_WORDS = ["オンライン", "対面", "現地", "Zoom", "zoom", "Teams", "Meet", "本社", "福岡", "東京", "那覇"]

# 企業名とまちがえやすい語
STOP_WORDS = {
    "予定", "参加", "日程", "時間", "開始", "終了", "当日", "今度", "次", "本番", "株式会社", "(株)", "有限会社",
    "来週", "今週", "今月", "来月", "午前", "午後", "朝", "昼", "夜", "夕方", "受", "行", "出", "必須", "必要",
    "マジ", "絶対", "忘", "登録", "追加", "メモ", "宜", "よろしく",
    "入", "決", "済", "取", "予約", "確定", "今日", "明日", "全部", "何", "次",
    "何件", "何個", "何時", "何日", "一番", "忙", "空", "暇", "前半", "後半", "中旬", "上旬", "下旬", "今年中", "年内",
    "受", "合格", "通過", "不合格", "変", "変更", "延期", "移動", "前倒", "結果",
}

# 表記ゆれをそろえる
NORMALIZE = [
    (r"締め切り|締切り|〆切り|〆切|しめきり|〆", "締切"),
    (r"申し込み|申込み", "申込"),
    (r"せつめいかい", "説明会"),
    (r"めんせつ", "面接"),
    (r"(\d)次面接", r"\1次面接"),
]

def _future_year(month, day, t):
    d = datetime.date(t.year, month, day)
    if d < t - datetime.timedelta(days=7):  # 1週間以上前の日付なら来年のこと
        d = datetime.date(t.year + 1, month, day)
    return d


def find_date(text):
    """文中のどこにあっても日付を探す。(日付, 取り除いた後の文) を返す。不正な日付は ValueError"""
    t = today()
    rules = [
        # 2026/12/23、12/23、12-23
        (r"(?<![\d/])(?:(\d{4})[/\-])?(\d{1,2})[/\-](\d{1,2})(?![\d/])", "md"),
        # 12月23日
        (r"(\d{1,2})月(\d{1,2})日?", "jp"),
        # 今日・明日・明後日
        (r"明々後日|明明後日|しあさって|明後日|あさって|今日|きょう|明日|あした", "rel"),
        # 金曜、来週の金曜日、今週金曜、(金)
        (r"(来週|再来週|今週)?の?(月|火|水|木|金|土|日)曜日?", "wd"),
        # 23日（月を省略）。「3日間」は除く
        (r"(?<![\d月/])(\d{1,2})日(?!間)", "day"),
    ]
    for pattern, kind in rules:
        m = re.search(pattern, text)
        if not m:
            continue
        if kind == "md":
            year, month, day = m.groups()
            d = datetime.date(int(year), int(month), int(day)) if year else _future_year(int(month), int(day), t)
        elif kind == "jp":
            d = _future_year(int(m.group(1)), int(m.group(2)), t)
        elif kind == "rel":
            offset = {"今日": 0, "きょう": 0, "明日": 1, "あした": 1, "明後日": 2, "あさって": 2,
                      "明々後日": 3, "明明後日": 3, "しあさって": 3}[m.group(0)]
            d = t + datetime.timedelta(days=offset)
        elif kind == "wd":
            week, wd_char = m.groups()
            wd = WEEKDAYS.index(wd_char)
            if week in ("来週", "再来週"):
                monday = t + datetime.timedelta(days=7 - t.weekday())
                if week == "再来週":
                    monday += datetime.timedelta(days=7)
                d = monday + datetime.timedelta(days=wd)
            else:
                d = t + datetime.timedelta(days=(wd - t.weekday()) % 7)
        else:  # day
            day = int(m.group(1))
            d = datetime.date(t.year, t.month, day)
            if d < t - datetime.timedelta(days=7):  # 過ぎていたら来月
                y, mo = (t.year + 1, 1) if t.month == 12 else (t.year, t.month + 1)
                d = datetime.date(y, mo, day)
        return d, text[:m.start()] + " " + text[m.end():]
    return None, text


_ONE_TIME = r"(午前|午後)?(\d{1,2})(?::(\d{2})|時(?:(\d{1,2})分|(半))?)"
TIME_RANGE = re.compile(_ONE_TIME + r"(?:\s*(?:から)?\s*[〜~\-ー－]\s*" + _ONE_TIME + r"(?:まで)?)?")


def _to_hhmm(ampm, hour, mm, mm2, half):
    hour = int(hour)
    minute = int(mm or mm2 or (30 if half else 0))
    if ampm == "午後" and hour < 12:
        hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("bad time")
    return f"{hour:02d}:{minute:02d}"


def find_time(text):
    """開始時刻と終了時刻（あれば）を探す。(開始, 終了, 取り除いた後の文)"""
    m = TIME_RANGE.search(text)
    if not m:
        return None, None, text
    g = m.groups()
    start = _to_hhmm(*g[0:5])
    end = _to_hhmm(*g[5:10]) if g[6] else None
    # 「〜16:30」のように終わりだけ別に書かれた場合
    rest = text[:m.start()] + " " + text[m.end():]
    if end is None:
        m2 = re.search(r"[〜~\-ー－]\s*(\d{1,2}):(\d{2})", rest)
        if m2:
            end = _to_hhmm(None, m2.group(1), m2.group(2), None, None)
            rest = rest[:m2.start()] + " " + rest[m2.end():]
    return start, end, rest


def parse_free(text):
    """自由な文章から (日付, 開始時刻, 終了時刻, 企業名, 予定) を読み取る。
    日付がなければ None。企業名が見つからなければ company は ""。"""
    for pattern, repl in NORMALIZE:
        text = re.sub(pattern, repl, text)
    bracket = re.search(r"【([^】]+)】", text)
    bracket_company = ""
    if bracket:
        bracket_company = re.sub(r"株式会社|\(株\)|㈱|有限会社", "", bracket.group(1)).strip()
        text = text[:bracket.start()] + " " + text[bracket.end():]
    text = re.sub(r"株式会社|\(株\)|㈱|有限会社", " ", text)
    text = re.sub(r"(?:様|御中)(?=\s|$)", " ", text)
    text = re.sub(r"(?:予約|申込|申し込み|応募|エントリー)?(?:完了|済み?)", " ", text)

    d, text = find_date(text)
    if d is None:
        return None
    start, end, text = find_time(text)

    # 予定の種類を、文中に出てきた順に集める（「ESの締切」→「ES 締切」）
    found = []
    for word in TASK_WORDS:
        for m in re.finditer(re.escape(word), text):
            found.append((m.start(), word))
            text = text[:m.start()] + " " * len(word) + text[m.end():]
    found.sort()
    tasks = [w for _, w in found]

    # 残りから、ひらがな以外のかたまり（カタカナ・漢字・英字など）を取り出す
    tokens = re.findall(r"[^\sぁ-ゖ、。，．,.!?！？「」()（）:]+", text)
    tokens = [x.strip("・-") for x in tokens]
    tokens = [x for x in tokens if x and x not in STOP_WORDS and not re.fullmatch(r"[\d〜~\-]+", x)]

    modifiers = [x for x in tokens if x in MODIFIER_WORDS]
    others = [x for x in tokens if x not in MODIFIER_WORDS]
    if bracket_company:
        others = [bracket_company] + others
    company = others[0] if others else ""
    extra = others[1:]

    if not company:
        # ひらがなだけの企業名（例：ぐるなび）への保険。助詞などを落として残ったもの
        rest = re.sub(r"(があります|がある|あります|ある|って|から|まで|では|には|です|ます|が|は|に|で|の|を|と|へ|も)", " ", text)
        words = [w for w in rest.split() if len(w) >= 3 and w not in STOP_WORDS]
        company = words[0] if words else ""

    task = " ".join(tasks + modifiers + extra) or "予定"
    if end:
        task += f" 〜{end}"
    return d, start, company, task


# ====================================================================
# DynamoDB
# ====================================================================

def all_items():
    items = []
    response = table.scan()
    items.extend(response.get("Items", []))
    while "LastEvaluatedKey" in response:
        response = table.scan(ExclusiveStartKey=response["LastEvaluatedKey"])
        items.extend(response.get("Items", []))
    return items


def with_date(items):
    result = []
    for item in items:
        try:
            d = datetime.date.fromisoformat(item["deadline"])
        except (KeyError, ValueError):
            continue
        result.append((d, item))
    return result


def active_items():
    """未完了の予定を日付・時刻順に。番号はこの順番で振る"""
    result = [x for x in with_date(all_items()) if x[1].get("status") != "done"]
    result.sort(key=lambda x: (x[0], x[1].get("time") or NO_TIME))
    return result


def done_items():
    """完了した予定を、完了した日時が新しい順に"""
    result = [x for x in with_date(all_items()) if x[1].get("status") == "done"]
    result.sort(key=lambda x: x[1].get("done_at", ""), reverse=True)
    return result


def pick(items, index_text):
    if not index_text.isdigit():
        return None
    index = int(index_text) - 1
    return items[index] if 0 <= index < len(items) else None


# ====================================================================
# 各コマンド
# ====================================================================

FORCE_PREFIX = "それでも登録 "


def find_similar(d, time_str, company):
    """同じ日に、同じ企業か同じ開始時刻の予定があれば返す"""
    key = squash(company)
    similar = []
    for x_d, x in active_items():
        if x_d != d:
            continue
        other = squash(x.get("company", ""))
        same_company = key and other and (key in other or other in key)
        same_time = time_str and x.get("time") == time_str
        if same_company or same_time:
            similar.append((x, "同じ企業" if same_company else "同じ時刻"))
    return similar


def similar_warning(text, d, time_str, company, task, similar):
    lines = ["⚠️ 似た予定がすでに登録されています。"]
    for x, why in similar[:3]:
        lines.append(f"・{fmt_date(d)} {x.get('time', '')} {x.get('company', '')}：{x.get('task', '')}（{why}）")
    lines.append(f"\n登録しようとした予定：\n・{fmt_date(d)} {time_str or ''} {company}：{task}")
    lines.append("\n重複なら「登録しない」、別の予定なら「それでも登録」を押してください。")
    items = [{"type": "action", "action": {"type": "message", "label": "それでも登録", "text": (FORCE_PREFIX + text)[:300]}},
             {"type": "action", "action": {"type": "message", "label": "登録しない", "text": "一覧"}}]
    for x, _ in similar[:3]:
        items.append({"type": "action", "action": pb(f"前の予定を見る"[:20], f"act=detail&id={x['id']}", "前の予定を見る")})
    return "\n".join(lines), {"items": items}


def cmd_register(text):
    force = text.startswith(FORCE_PREFIX)
    if force:
        text = text[len(FORCE_PREFIX):]
    dates, _ = find_all_dates(unicodedata.normalize("NFKC", text))
    if len(dates) >= 2:
        shown = "、".join(fmt_date(d) for d in dates)
        return (f"日付が2つ（{shown}）あるので、どちらで登録するかわかりませんでした。\n"
                "日付を1つにして送り直してください。\n例：1/5 サーバーワークス 二次面接"), quick_reply([("一覧", "一覧")])
    parsed = parse_free(text)
    if parsed is None:
        return None
    d, time_str, company, task = parsed
    if not company:
        # 「明日の予定は？」のような質問なら、その日の予定を見せる
        day_items = [(i, dd, x) for i, (dd, x) in enumerate(active_items(), start=1) if dd == d]
        if day_items:
            return view(f"{fmt_date(d)}の予定", day_items, "")
        if "?" in text or "予定" in text:
            return f"{fmt_date(d)}の予定はありません。", quick_reply([("一覧", "一覧"), ("今週", "今週")])
        return ("企業名が読み取れませんでした。\n例：12月23日にDTSで説明会", None)
    if not force:
        similar = find_similar(d, time_str, company)
        if similar:
            return similar_warning(text, d, time_str, company, task, similar)
    item = {
        "id": uuid.uuid4().hex[:8],
        "company": company,
        "task": task,
        "deadline": d.isoformat(),
        "status": "active",
        "created_at": now().isoformat(timespec="seconds"),
    }
    if time_str:
        item["time"] = time_str
    table.put_item(Item=item)

    items = active_items()
    number = next((i for i, (_, x) in enumerate(items, start=1) if x["id"] == item["id"]), None)
    text_out = (f"登録しました。\n{line_for(number, d, item)}\n\n"
                f"読み間違いなら「取り消す」を押して、\n「{fmt_date(d)[:-3]} 企業名 予定」の形で送り直してください。")
    past = reviews_text(company)
    if past:
        text_out += "\n" + "\n".join(past)
    return text_out, quick_reply([("一覧", "一覧"), ("今週", "今週"), ("取り消す", f"削除 {number}")])


def urgency_color(d):
    days_left = (d - today()).days
    if days_left <= 0:
        return "#E5484D"   # 今日・期限切れ：赤
    if days_left <= 3:
        return "#F59E0B"   # 3日以内：オレンジ
    return "#8B93A1"       # それ以降：グレー


def flex_list(title, items_with_index, max_items=25):
    """予定一覧を、日付ごとにまとめたカードにする"""
    shown = items_with_index[:max_items]
    body = []
    current = None
    for i, d, item in shown:
        if d != current:
            if current is not None:
                body.append({"type": "separator", "margin": "lg", "color": "#E6E8EC"})
            current = d
            body.append({
                "type": "box", "layout": "horizontal", "margin": "lg", "alignItems": "center",
                "contents": [
                    {"type": "text", "text": fmt_date(d), "weight": "bold", "size": "md",
                     "color": "#111827", "flex": 0},
                    {"type": "box", "layout": "vertical", "flex": 1, "contents": []},
                    {"type": "box", "layout": "vertical", "flex": 0, "cornerRadius": "10px",
                     "backgroundColor": urgency_color(d), "paddingStart": "8px", "paddingEnd": "8px",
                     "paddingTop": "2px", "paddingBottom": "2px",
                     "contents": [{"type": "text", "text": when_label(d), "size": "xxs",
                                   "color": "#FFFFFF", "weight": "bold"}]},
                ],
            })
        sub = item.get("task", "") + ("　📝" if item.get("memo") else "")
        body.append({
            "type": "box", "layout": "horizontal", "margin": "md", "spacing": "md",
            "action": {"type": "postback", "label": "詳細", "data": f"act=detail&id={item['id']}",
                       "displayText": f"{item.get('company', '')} {item.get('task', '')}"[:40]},
            "contents": [
                {"type": "box", "layout": "vertical", "width": "22px", "height": "22px",
                 "cornerRadius": "11px", "backgroundColor": "#EEF1F5", "justifyContent": "center",
                 "contents": [{"type": "text", "text": str(i), "size": "xxs", "align": "center",
                               "color": "#4B5563"}]},
                {"type": "box", "layout": "vertical", "width": "44px",
                 "contents": [{"type": "text", "text": item.get("time") or "終日", "size": "sm",
                               "color": "#111827" if item.get("time") else "#9CA3AF"}]},
                {"type": "box", "layout": "vertical", "flex": 1,
                 "contents": [
                     {"type": "text", "text": item.get("company", "") or "（企業名なし）", "size": "sm",
                      "weight": "bold", "color": "#111827", "wrap": True},
                     {"type": "text", "text": sub or "予定", "size": "xs", "color": "#6B7280", "wrap": True},
                 ]},
            ],
        })
    if len(items_with_index) > max_items:
        body.append({"type": "text", "text": f"…ほか{len(items_with_index) - max_items}件", "size": "xs",
                     "color": "#6B7280", "margin": "lg"})
    body.append({"type": "text", "text": "予定を押すと、変更・削除ができます", "size": "xxs",
                 "color": "#9CA3AF", "margin": "xl", "align": "center"})

    alt_lines = [title] + [line_for(i, d, x) for i, d, x in shown]
    return {
        "type": "flex",
        "altText": "\n".join(alt_lines)[:400],
        "contents": {
            "type": "bubble", "size": "giga",
            "header": {
                "type": "box", "layout": "vertical", "backgroundColor": "#0E1628", "paddingAll": "16px",
                "contents": [
                    {"type": "text", "text": title.strip("【】"), "color": "#FFFFFF", "weight": "bold",
                     "size": "lg", "wrap": True},
                    {"type": "text", "text": f"全{len(items_with_index)}件", "color": "#9FB0C8",
                     "size": "xs", "margin": "sm"},
                ],
            },
            "body": {"type": "box", "layout": "vertical", "paddingAll": "16px", "paddingTop": "4px",
                     "contents": body},
        },
    }


def pb(label, data, display=None):
    action = {"type": "postback", "label": label, "data": data}
    if display:
        action["displayText"] = display
    return action


def picker(label, act, item_id, mode, initial):
    action = {"type": "datetimepicker", "label": label, "data": f"act={act}&id={item_id}", "mode": mode}
    if initial:
        action["initial"] = initial
    return action


def button(action, style="secondary", color=None):
    b = {"type": "button", "style": style, "height": "sm", "action": action}
    if color:
        b["color"] = color
    return b


def info_row(label, value, value_color="#111827"):
    return {"type": "box", "layout": "horizontal", "margin": "md", "contents": [
        {"type": "text", "text": label, "size": "sm", "color": "#6B7280", "flex": 2},
        {"type": "text", "text": value, "size": "sm", "color": value_color, "flex": 5, "wrap": True},
    ]}


def detail_card(item):
    """1件の予定を、変更・削除ボタン付きのカードにする"""
    d = datetime.date.fromisoformat(item["deadline"])
    iid = item["id"]
    body = [
        info_row("日付", f"{fmt_date(d)}　{when_label(d)}", urgency_color(d) if (d - today()).days <= 3 else "#111827"),
        info_row("時刻", item.get("time") or "未設定", "#111827" if item.get("time") else "#9CA3AF"),
        info_row("メモ", item.get("memo") or "なし", "#111827" if item.get("memo") else "#9CA3AF"),
    ]
    past = reviews_for(item.get("company", ""))[:1]
    if past:
        pd, px = past[0]
        body.append({"type": "separator", "margin": "lg"})
        body.append({"type": "text", "text": f"📝 前回の振り返り（{fmt_date(pd)} {px.get('task', '')}）",
                     "size": "xs", "color": "#6B7280", "margin": "lg", "wrap": True})
        body.append({"type": "text", "text": px["review"], "size": "sm", "color": "#111827",
                     "margin": "sm", "wrap": True})
    def row(*buttons):
        return {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": list(buttons)}
    footer = [
        row(button(picker("📅 日付を変更", "date", iid, "date", d.isoformat())),
            button(picker("⏰ 時刻を変更", "time", iid, "time", item.get("time") or "10:00"))),
        row(button(pb("✏️ 企業名を変更", f"act=rename_company&id={iid}")),
            button(pb("✏️ 予定名を変更", f"act=rename_task&id={iid}"))),
        row(button(pb("📝 メモ", f"act=memo&id={iid}")),
            button(pb("✅ 完了", f"act=done&id={iid}", "完了にする"), style="primary", color="#06C755")),
        button(pb("🗑 削除", f"act=delete_confirm&id={iid}"), style="link", color="#E5484D"),
    ]
    if item.get("time"):
        footer.insert(1, button(pb("時刻をなしにする", f"act=notime&id={iid}"), style="link"))
    return {
        "type": "flex",
        "altText": f"{fmt_date(d)} {item.get('time', '')} {item.get('company', '')} {item.get('task', '')}",
        "contents": {
            "type": "bubble", "size": "mega",
            "header": {"type": "box", "layout": "vertical", "backgroundColor": "#0E1628", "paddingAll": "16px",
                       "contents": [
                           {"type": "text", "text": item.get("company", "") or "（企業名なし）", "color": "#FFFFFF",
                            "weight": "bold", "size": "lg", "wrap": True},
                           {"type": "text", "text": item.get("task", "") or "予定", "color": "#9FB0C8",
                            "size": "sm", "margin": "sm", "wrap": True},
                       ]},
            "body": {"type": "box", "layout": "vertical", "paddingAll": "16px", "contents": body},
            "footer": {"type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "12px",
                       "contents": footer},
        },
    }


def get_item_by_id(item_id):
    item = table.get_item(Key={"id": item_id}).get("Item")
    return item if item and item.get("deadline") else None


def update_fields(item_id, set_fields=None, remove_fields=None):
    set_fields, remove_fields = set_fields or {}, remove_fields or []
    names, values, parts = {}, {}, []
    for n, (k, v) in enumerate(set_fields.items()):
        names[f"#s{n}"], values[f":v{n}"] = k, v
        parts.append(f"#s{n} = :v{n}")
    expression = ("SET " + ", ".join(parts)) if parts else ""
    if remove_fields:
        for n, k in enumerate(remove_fields):
            names[f"#r{n}"] = k
        expression += (" " if expression else "") + "REMOVE " + ", ".join(f"#r{n}" for n in range(len(remove_fields)))
    kwargs = {"Key": {"id": item_id}, "UpdateExpression": expression, "ExpressionAttributeNames": names}
    if values:
        kwargs["ExpressionAttributeValues"] = values
    table.update_item(**kwargs)


EDIT_PROMPTS = {
    "rename_company": "新しい企業名を送ってください。\n例：サーバーワークス",
    "rename_task": "新しい予定名を送ってください。\n例：二次面接",
    "memo": "メモを送ってください。\n例：持ち物：履歴書、Zoom URLはメール",
}


def handle_postback(data, params):
    """カードのボタンが押されたとき"""
    q = {k: v[0] for k, v in urllib.parse.parse_qs(data).items()}
    act, item_id = q.get("act"), q.get("id", "")
    item = get_item_by_id(item_id)
    if not item:
        return "この予定は見つかりませんでした（削除済みかもしれません）。", quick_reply([("一覧", "一覧")])
    label = f"{item.get('company', '')}：{item.get('task', '')}"

    if act == "detail":
        return detail_card(item), quick_reply([("一覧", "一覧")])
    if act == "date" and params.get("date"):
        update_fields(item_id, {"deadline": params["date"]})
        return detail_card(get_item_by_id(item_id)), quick_reply([("一覧", "一覧")])
    if act == "time" and params.get("time"):
        update_fields(item_id, {"time": params["time"]})
        return detail_card(get_item_by_id(item_id)), quick_reply([("一覧", "一覧")])
    if act == "notime":
        update_fields(item_id, remove_fields=["time"])
        return detail_card(get_item_by_id(item_id)), quick_reply([("一覧", "一覧")])
    if act in EDIT_PROMPTS:
        set_state({"mode": act, "target": item_id,
                   "expires": (now() + datetime.timedelta(minutes=10)).isoformat(timespec="seconds")})
        return f"【{label}】\n{EDIT_PROMPTS[act]}", quick_reply([("やめる", "今はしない")])
    if act == "done":
        number = next((i for i, (_, x) in enumerate(active_items(), start=1) if x["id"] == item_id), None)
        if number is None:
            return "この予定はすでに完了しています。", quick_reply([("実績", "実績")])
        return cmd_done(str(number))
    if act == "delete_confirm":
        return (f"本当に削除しますか？\n{label}\n（削除すると元に戻せません）",
                {"items": [
                    {"type": "action", "action": pb("削除する", f"act=delete&id={item_id}", "削除する")},
                    {"type": "action", "action": pb("やめる", f"act=detail&id={item_id}", "やめる")},
                ]})
    if act == "delete":
        table.delete_item(Key={"id": item_id})
        return f"🗑 削除しました。\n{label}", quick_reply([("一覧", "一覧")])
    return "この操作には対応していません。", quick_reply([("一覧", "一覧")])


def apply_edit(state, text):
    """名前の変更・メモの入力待ちに届いた文字を反映する"""
    mode, item_id = state["mode"], state["target"]
    if not get_item_by_id(item_id):
        return "この予定は見つかりませんでした。", quick_reply([("一覧", "一覧")])
    field = {"rename_company": "company", "rename_task": "task", "memo": "memo"}[mode]
    update_fields(item_id, {field: text[:500] if field == "memo" else text[:60]})
    return detail_card(get_item_by_id(item_id)), quick_reply([("一覧", "一覧")])


def view(title, items_with_index, empty_text):
    if not items_with_index:
        return empty_text, quick_reply([("一覧", "一覧"), ("ヘルプ", "ヘルプ")])
    buttons = [(f"完了{i} {item.get('company', '')}", f"完了 {i}") for i, d, item in items_with_index]
    buttons = buttons[:10] + [("今週", "今週"), ("実績", "実績")]
    return flex_list(title, items_with_index), quick_reply(buttons)


def cmd_list(scope):
    items = active_items()
    numbered = [(i, d, item) for i, (d, item) in enumerate(items, start=1)]
    t = today()
    if scope == "all":
        return view("【今後の予定】", numbered, "登録されている予定はありません。")
    if scope == "today":
        return view(f"【今日 {fmt_date(t)}】", [x for x in numbered if x[1] <= t],
                    "今日の予定はありません。")
    if scope == "tomorrow":
        tm = t + datetime.timedelta(days=1)
        return view(f"【明日 {fmt_date(tm)}】", [x for x in numbered if x[1] == tm],
                    "明日の予定はありません。")
    # 今週：今日から7日間（期限切れも含める）
    limit = t + datetime.timedelta(days=6)
    return view("【今週（7日間）】", [x for x in numbered if x[1] <= limit],
                "7日以内の予定はありません。")


def cmd_detail(index_text):
    target = pick(active_items(), index_text)
    if not target:
        return "その番号の予定はありません。「一覧」で番号を確認してください。", None
    d, item = target
    return detail_card(item), quick_reply([("一覧", "一覧")])


def cmd_done(arg):
    items = active_items()
    if arg.isdigit():
        target = pick(items, arg)
        targets = [target] if target else []
    else:
        targets = [x for x in items if arg in x[1].get("company", "")]
    if not targets:
        return "見つかりませんでした。「一覧」で番号を確認して「完了 1」のように送ってください。", None
    if len(targets) > 1:
        buttons = []
        lines = ["複数あります。どれを完了にしますか？"]
        for d, item in targets:
            i = items.index((d, item)) + 1
            lines.append(line_for(i, d, item))
            buttons.append((f"完了{i} {item.get('task', '')}", f"完了 {i}"))
        return "\n".join(lines), quick_reply(buttons)

    d, item = targets[0]
    table.update_item(
        Key={"id": item["id"]},
        UpdateExpression="SET #s = :done, #da = :at",
        ExpressionAttributeNames={"#s": "status", "#da": "done_at"},
        ExpressionAttributeValues={":done": "done", ":at": now().isoformat(timespec="seconds")},
    )
    remaining = len(items) - 1
    head = f"✅ 完了にしました。お疲れさまでした！\n{line_for(None, d, item, show_when=False)}\n\n残りの予定：{remaining}件"
    if REVIEW_TASK_RE.search(item.get("task", "")):
        set_state({"mode": "review", "target": item["id"],
                   "expires": (now() + datetime.timedelta(minutes=30)).isoformat(timespec="seconds")})
        return (head + "\n\n📝 忘れないうちに振り返りを残しましょう。\n聞かれた質問・手応え・次に直したいことを、このまま送ってください。"
                "\n次に同じ企業の選考があるとき、前日にお知らせします。",
                quick_reply([("今はしない", "今はしない"), ("取り消す", "戻す 1")]))
    return head, quick_reply([("一覧", "一覧"), ("取り消す", "戻す 1"), ("実績", "実績")])


def cmd_undo(index_text):
    target = pick(done_items(), index_text)
    if not target:
        return "その番号の完了済みの予定はありません。「実績」で番号を確認してください。", None
    d, item = target
    table.update_item(
        Key={"id": item["id"]},
        UpdateExpression="SET #s = :active REMOVE #da",
        ExpressionAttributeNames={"#s": "status", "#da": "done_at"},
        ExpressionAttributeValues={":active": "active"},
    )
    return f"未完了に戻しました。\n{line_for(None, d, item)}", quick_reply([("一覧", "一覧")])


def cmd_delete(index_text):
    target = pick(active_items(), index_text)
    if not target:
        return "その番号の予定はありません。「一覧」で番号を確認して「削除 1」のように送ってください。", None
    d, item = target
    table.delete_item(Key={"id": item["id"]})
    return f"🗑 削除しました。\n{line_for(None, d, item, show_when=False)}", quick_reply([("一覧", "一覧")])


def cmd_change(index_text, rest):
    target = pick(active_items(), index_text)
    if not target:
        return "その番号の予定はありません。「一覧」で番号を確認してください。", None
    d_old, item = target
    d, time_str, extra = parse_date_and_time(rest)
    if d is None:
        # 時刻だけの変更（例：変更 1 15:00）
        tm = TIME_PATTERN.match(rest)
        if not tm:
            return "新しい日付か時刻を入れてください。\n例：変更 1 12/20 15:00", None
        d, time_str, _ = parse_date_and_time(f"{d_old.month}/{d_old.day} {rest}")

    names = {"#dl": "deadline"}
    values = {":d": d.isoformat()}
    if time_str:
        expression = "SET #dl = :d, #tm = :t"
        names["#tm"] = "time"
        values[":t"] = time_str
        item["time"] = time_str
    else:
        expression = "SET #dl = :d"
    table.update_item(Key={"id": item["id"]}, UpdateExpression=expression,
                      ExpressionAttributeNames=names, ExpressionAttributeValues=values)
    return (f"変更しました。\n{fmt_date(d_old)} → {line_for(None, d, item)}",
            quick_reply([("一覧", "一覧")]))


def cmd_memo(index_text, memo):
    target = pick(active_items(), index_text)
    if not target:
        return "その番号の予定はありません。「一覧」で番号を確認してください。", None
    d, item = target
    table.update_item(
        Key={"id": item["id"]},
        UpdateExpression="SET #m = :m",
        ExpressionAttributeNames={"#m": "memo"},
        ExpressionAttributeValues={":m": memo[:500]},
    )
    return f"📝 メモを付けました。\n{line_for(None, d, item, show_when=False)}\n{memo[:500]}", quick_reply([("一覧", "一覧")])


def cmd_record():
    items = done_items()
    if not items:
        return "まだ完了した予定はありません。最初の1件を終わらせましょう。", quick_reply([("一覧", "一覧")])
    week_ago = (now() - datetime.timedelta(days=7)).isoformat()
    this_week = sum(1 for _, x in items if x.get("done_at", "") >= week_ago)
    lines = [f"【実績】これまでに{len(items)}件完了（この7日間で{this_week}件）", ""]
    for i, (d, item) in enumerate(items[:15], start=1):
        lines.append(line_for(i, d, item, show_when=False))
    if len(items) > 15:
        lines.append(f"…ほか{len(items) - 15}件")
    lines.append("\n間違えて完了にしたものは「戻す 番号」で戻せます。")
    return "\n".join(lines), quick_reply([("一覧", "一覧")])



# ====================================================================
# 会話っぽい質問・報告への対応
#   「12月23日って予定あったっけ？」「DTSの説明会いつだっけ」「来週なにある？」
#   「Qsolの面談終わった」「DTSの説明会キャンセルになった」
# ====================================================================

QUESTION_RE = re.compile(r"[?？]|っけ|かな|教えて|いつ|何が|なにが|何ある|なにある|ある\?|確認|見せて|何時|何件|いくつ|何日|空いてる|あいてる|暇|ひま|予定は$")
DONE_RE = re.compile(
    r"終わった|おわった|終わりました|終わり$|終了|行ってきた|いってきた|行きました|受けてきた|受けた|受けました"
    r"|出した|出しました|提出(?:した|しました|済み?|完了)|送った|送りました|送信(?:した|済み?|完了)"
    r"|応募(?:した|しました|済み?|完了)|参加(?:した|しました|済み?)|済んだ|すんだ|済み?$|完了"
    r"|やった|おわり$")
NOT_DONE_RE = re.compile(r"予約|申込|申し込|エントリー(?:した|完了)")   # 「説明会予約完了」は完了ではなく登録
GUESS_STRIP_RE = re.compile(r"完了|済み?|終了|終わった|終わりました|おわった|行ってきた|受けてきた|しました|した|ました|おわり")
CANCEL_RE = re.compile(r"なくなった|無くなった|キャンセル|中止|辞退|取りやめ|やめた")


def words_in(text):
    """企業名さがし用に、ひらがな以外のかたまりを取り出す"""
    # 「説明会何件」のように予定の種類や質問の言葉とくっついていても切り離す
    for w in sorted([w for w in TASK_WORDS + list(STOP_WORDS) if len(w) >= 2], key=len, reverse=True):
        text = text.replace(w, " ")
    tokens = re.findall(r"[^\sぁ-ゖ、。，．,.!?！？「」()（）:/〜~\d]+", text)
    return [x for x in tokens if len(x) >= 2 and x not in STOP_WORDS and x not in TASK_WORDS]


def squash(s):
    """比較用：・やスペースを消して小文字に（リボルブ・シス = リボルブシス）"""
    return re.sub(r"[\s・･_\-]", "", s).lower()


def match_items(text, numbered):
    """文に出てくる企業名・予定の種類で絞り込む。(結果, 絞り込んだか)"""
    low = squash(text)
    hits = [x for x in numbered if x[2].get("company") and squash(x[2]["company"]) in low]
    if not hits:
        tokens = [squash(w) for w in words_in(text)]
        tokens = [w for w in tokens if w]
        hits = [x for x in numbered if any(w in squash(x[2].get("company", "")) for w in tokens)]
        if tokens and not hits:
            # 企業名らしき語があるのに見つからない（例：まだ登録していない企業）
            return [], True
    tasks = [w for w in TASK_WORDS if w in text]
    if tasks:
        base = hits if hits else numbered
        narrowed = [x for x in base if any(w in x[2].get("task", "") for w in tasks)]
        if narrowed or not hits:
            hits = narrowed
            return hits, True
    return (hits, True) if hits else (numbered, False)


def cmd_ask(text):
    numbered = [(i, d, x) for i, (d, x) in enumerate(active_items(), start=1)]
    t = today()
    title, pool, empty = "【今後の予定】", numbered, "登録されている予定はありません。"

    dates, rest = find_all_dates(text)
    d = dates[0] if dates else None
    if d:
        label = "・".join(fmt_date(x) for x in dates)
        title, pool, empty = f"【{label}】", [x for x in numbered if x[1] in dates], f"{label}の予定はありません。"
    elif "来週" in text:
        mon = t + datetime.timedelta(days=7 - t.weekday())
        sun = mon + datetime.timedelta(days=6)
        title, empty = f"【来週 {fmt_date(mon)}〜{fmt_date(sun)}】", "来週の予定はありません。"
        pool = [x for x in numbered if mon <= x[1] <= sun]
    elif "今週" in text:
        title, empty = "【今週（7日間）】", "7日以内の予定はありません。"
        pool = [x for x in numbered if x[1] <= t + datetime.timedelta(days=6)]
    elif "来月" in text:
        y, m = (t.year + 1, 1) if t.month == 12 else (t.year, t.month + 1)
        title, empty = f"【{m}月】", f"{m}月の予定はありません。"
        pool = [x for x in numbered if (x[1].year, x[1].month) == (y, m)]
    elif re.search(r"(\d{1,2})月", text):
        mo = int(re.search(r"(\d{1,2})月", text).group(1))
        y = t.year if mo >= t.month else t.year + 1
        lo, hi, label = 1, 31, f"{mo}月"
        if re.search(r"前半|上旬|初め|はじめ", text):
            lo, hi, label = 1, 15, f"{mo}月前半"
        elif re.search(r"中旬", text):
            lo, hi, label = 11, 20, f"{mo}月中旬"
        elif re.search(r"後半|下旬|終わり|末", text):
            lo, hi, label = 16, 31, f"{mo}月後半"
        title, empty = f"【{label}】", f"{label}の予定はありません。"
        pool = [x for x in numbered if (x[1].year, x[1].month) == (y, mo) and lo <= x[1].day <= hi]
    elif "今月" in text:
        title, empty = f"【{t.month}月】", f"{t.month}月の予定はありません。"
        pool = [x for x in numbered if (x[1].year, x[1].month) == (t.year, t.month)]
    elif re.search(r"今年|年内", text):
        title, empty = "【年内】", "年内の予定はありません。"
        pool = [x for x in numbered if x[1].year == t.year]

    rest = re.sub(r"\d{1,2}月(前半|後半|中旬|上旬|下旬|末|初め|はじめ|終わり)?|今年中?|年内|来週|今週|来月|今月", " ", rest)
    filtered, used = match_items(rest, pool)

    # 「終わったっけ？」→ 完了済みかどうか（完了済みの予定から探す）
    if DONE_RE.search(text) or "完了" in text:
        done_pool = [(None, dd, x) for dd, x in done_items()]
        done_hits, used2 = match_items(rest, done_pool)
        if used2 and done_hits:
            _, dd, x = done_hits[0]
            return f"はい、完了済みです。\n{line_for(None, dd, x, show_when=False)}", quick_reply([("実績", "実績")])
        if used and filtered:
            i, dd, x = filtered[0]
            return f"まだ完了になっていません。\n{line_for(i, dd, x)}", quick_reply([("完了にする", f"完了 {i}"), ("一覧", "一覧")])

    if used:
        pool = filtered
        if not pool:
            return "該当する予定は登録されていません。", quick_reply([("一覧", "一覧"), ("今週", "今週")])

    # 「持ち物なんだった？」→ メモを見せる
    if re.search(r"持ち物|もちもの|メモ|服装|場所|URL|url|リンク", text) and pool:
        lines = []
        for i, dd, x in pool[:5]:
            lines.append(line_for(i, dd, x))
            lines.append(f"📝 {x['memo']}" if x.get("memo") else f"（メモなし。「メモ {i} 内容」で追加できます）")
        return "\n".join(lines), quick_reply([("一覧", "一覧")])

    if re.search(r"何件|いくつ|何個|なんけん", text):
        if not pool:
            return f"{title.strip('【】')}：0件です。", quick_reply([("一覧", "一覧")])
        return view(f"{title.strip('【】')}：{len(pool)}件", pool, empty)

    if re.search(r"何時|なんじ", text) and pool:
        lines = []
        for i, dd, x in pool[:5]:
            when = f"{x['time']}から" if x.get("time") else "時刻は未登録"
            lines.append(f"{i}. {x.get('company', '')} {x.get('task', '')}：{fmt_date(dd)} {when}")
        return "\n".join(lines), quick_reply([(f"時刻を直す{pool[0][0]}", f"詳細 {pool[0][0]}"), ("一覧", "一覧")])

    if re.search(r"あと何日|何日後|まで何日|あと何日", text) and pool:
        lines = []
        for i, dd, x in pool[:5]:
            left = (dd - t).days
            lines.append(f"{x.get('company', '')} {x.get('task', '')}（{fmt_date(dd)}）まで" + (f"あと{left}日" if left > 0 else ("今日です" if left == 0 else f"{-left}日過ぎています")))
        return "\n".join(lines), quick_reply([("一覧", "一覧")])

    if re.search(r"暇|ひま|空いて|あいて|空き", text) and not pool:
        return f"{title.strip('【】')}は予定が入っていません。空いています。", quick_reply([("一覧", "一覧")])

    if re.search(r"次|つぎ", text) and pool and not d:
        future = [x for x in pool if x[1] >= t] or pool
        i, dd, x = future[0]
        return f"次の予定はこれです。\n{line_for(i, dd, x)}", quick_reply([("詳細", f"詳細 {i}"), ("一覧", "一覧")])
    return view(title, pool, empty)


CHANGE_RE = re.compile(r"変え|変更|ずれ|ずらし|移動|延期|に変わ|リスケ|前倒")
RESULT_RE = re.compile(r"受かった|合格|通過|内定(?:もらった|出た|きた)|落ちた|不合格|お祈り|ダメだった")
RECORD_RE = re.compile(r"(終わった|完了した|済んだ)(やつ|もの|の|予定)|実績|完了済み|やったこと")


def find_all_dates(text):
    """文中の日付をすべて (日付, 文中の位置) で返す"""
    found, rest = [], text
    while True:
        try:
            d, new_rest = find_date(rest)
        except ValueError:
            break
        if d is None:
            break
        found.append(d)
        rest = new_rest
    return found, rest


def cmd_change_natural(text):
    numbered = [(i, d, x) for i, (d, x) in enumerate(active_items(), start=1)]
    dates, rest = find_all_dates(text)
    new_time = None
    try:
        while True:
            t1, t2, rest2 = find_time(rest)
            if t1 is None:
                break
            new_time, rest = (t2 or t1), rest2
    except ValueError:
        return "時刻が正しくありません。", None
    pool = numbered
    # 「12/23の説明会を12/24に」→ 元の日付で候補を絞る
    if len(dates) >= 2:
        same_day = [x for x in pool if x[1] == dates[0]]
        pool = same_day or pool
    hits, used = match_items(rest, pool)
    if not used:
        hits = pool if len(dates) >= 2 else []
    if not hits:
        return "どの予定を変えるかわかりませんでした。\n例：DTSの説明会を12/24に変更", quick_reply([("一覧", "一覧")])
    new_date = dates[-1] if dates else None
    if new_date is None and new_time is None:
        if re.search(r"\d{1,2}月", text):
            return "何日になったか教えてください。\n例：DTSの説明会を1/8に変更", quick_reply([("一覧", "一覧")])
        return "新しい日付か時刻を入れてください。\n例：DTSの説明会を12/24 15時に変更", quick_reply([("一覧", "一覧")])
    buttons, lines = [], ["これを変更しますか？（ボタンで確定）"]
    for i, d, x in hits[:5]:
        nd = new_date if new_date and new_date != d else d
        new_text = f"{nd.month}/{nd.day}" + (f" {new_time}" if new_time else "")
        lines.append(f"{line_for(i, d, x, show_when=False)}\n　→ {fmt_date(nd)}" + (f" {new_time}" if new_time else ""))
        buttons.append((f"変更{i} {x.get('company', '')}", f"変更 {i} {new_text}"))
    return "\n".join(lines), quick_reply(buttons + [("やめる", "一覧")])


def cmd_result(text):
    numbered = [(i, d, x) for i, (d, x) in enumerate(active_items(), start=1)]
    hits, used = match_items(text, numbered)
    passed = re.search(r"受かった|合格|通過|内定", text) and not re.search(r"不合格", text)
    head = "🎉 おめでとうございます！" if passed else "おつかれさまでした。切り替えて次に行きましょう。"
    follow = "\n次の日程が決まったら「1/8 企業名 二次面接」のように送ってください。" if passed else ""
    if used and hits:
        lines = [head, "この予定を完了にしますか？"] + [line_for(i, d, x) for i, d, x in hits[:5]]
        return "\n".join(lines) + follow, quick_reply([(f"完了{i} {x.get('task', '')}", f"完了 {i}") for i, d, x in hits[:5]] + [("一覧", "一覧")])
    return head + follow, quick_reply([("一覧", "一覧"), ("実績", "実績")])


def cmd_done_natural(text):
    numbered = [(i, d, x) for i, (d, x) in enumerate(active_items(), start=1)]
    hits, used = match_items(text, numbered)
    tasks_said = [w for w in TASK_WORDS if w in text]
    # 予定の種類を言っているのに、その種類の予定が登録されていない（例：説明会しか登録がないのに「書類提出完了」）
    def task_fits(x):
        task = x.get("task", "")
        return task.startswith("予定") or any(w in task for w in tasks_said)
    if hits and tasks_said and not any(task_fits(x) for _, _, x in hits):
        hits = []
    if not hits:
        guess = parse_free(f"{today().month}/{today().day} " + GUESS_STRIP_RE.sub(" ", text))
        if not guess or not guess[2]:
            return None
        _, _, company, task = guess
        lines = ["その予定は登録されていませんでした。", f"今日の実績として記録しますか？\n・{company}：{task}"]
        buttons = [("実績として記録", f"実績登録 {company} {task}")]
        same = [x for x in numbered if squash(company) and squash(company) in squash(x[2].get("company", ""))]
        if same:
            lines.append("\n同じ企業の登録済みの予定を完了にする場合はこちら：")
            lines += [line_for(i, d, x) for i, d, x in same[:5]]
            buttons += [(f"完了{i} {x.get('task', '')}", f"完了 {i}") for i, d, x in same[:5]]
        return "\n".join(lines), quick_reply(buttons + [("やめる", "一覧")])
    if len(hits) == 1:
        return cmd_done(str(hits[0][0]))
    # 同じ企業が複数あれば、今日に近い過去〜今日のものを優先
    t = today()
    recent = [x for x in hits if x[1] <= t]
    if len(recent) == 1:
        return cmd_done(str(recent[0][0]))
    lines = ["どれを完了にしますか？"] + [line_for(i, d, x) for i, d, x in hits]
    return "\n".join(lines), quick_reply([(f"完了{i} {x.get('task', '')}", f"完了 {i}") for i, d, x in hits])


def cmd_cancel_natural(text):
    numbered = [(i, d, x) for i, (d, x) in enumerate(active_items(), start=1)]
    hits, used = match_items(text, numbered)
    if not used or not hits:
        return None
    lines = ["消すのはこれで合っていますか？（ボタンで削除）"] + [line_for(i, d, x) for i, d, x in hits]
    return "\n".join(lines), quick_reply([(f"削除{i} {x.get('company', '')}", f"削除 {i}") for i, d, x in hits] + [("やめる", "一覧")])


# ====================================================================
# 会話の状態（振り返りの入力待ちなど）
#   id="__state__" の1行だけをDynamoDBに置く。日付を持たないので一覧には出ない。
# ====================================================================

REVIEW_TASK_RE = re.compile(r"面接|面談|GD|グループ|選考|インターン|テスト|SPI|座談会|説明会")
COMMAND_RE = re.compile(r"^(一覧|今日|明日|今週|実績|ヘルプ|使い方|完了|戻す|削除|詳細|変更|メモ|振り返り|実績登録|今はしない|それでも登録)")


def get_state():
    try:
        item = table.get_item(Key={"id": "__state__"}).get("Item")
    except Exception as e:
        print(f"状態の読み込みエラー: {e!r}")
        return None
    if not item or item.get("expires", "") < now().isoformat(timespec="seconds"):
        return None
    return item


def set_state(state):
    table.put_item(Item={"id": "__state__", **state})


def clear_state():
    try:
        table.delete_item(Key={"id": "__state__"})
    except Exception:
        pass


def save_review(item_id, review):
    table.update_item(
        Key={"id": item_id},
        UpdateExpression="SET #r = :r",
        ExpressionAttributeNames={"#r": "review"},
        ExpressionAttributeValues={":r": review[:1000]},
    )


def reviews_for(company):
    """同じ企業の、振り返りが残っている完了済みの予定（新しい順）"""
    key = squash(company)
    if not key:
        return []
    return [(d, x) for d, x in done_items()
            if x.get("review") and (key in squash(x.get("company", "")) or squash(x.get("company", "")) in key)]


def reviews_text(company, limit=2):
    found = reviews_for(company)[:limit]
    if not found:
        return []
    lines = ["", "📝 前回の振り返り"]
    for d, x in found:
        lines.append(f"・{fmt_date(d)} {x.get('task', '')}：{x['review']}")
    return lines


def cmd_review(index_text, review):
    target = pick(done_items(), index_text)
    if not target:
        return "その番号の完了済みの予定はありません。「実績」で番号を確認してください。", None
    d, item = target
    save_review(item["id"], review)
    return f"📝 振り返りを保存しました。\n{line_for(None, d, item, show_when=False)}\n{review[:1000]}", quick_reply([("実績", "実績")])


def cmd_review_list():
    found = [(d, x) for d, x in done_items() if x.get("review")]
    if not found:
        return ("まだ振り返りはありません。\n面接などを完了にすると、振り返りを聞きます。\n"
                "あとから残すときは「振り返り 実績の番号 内容」と送ってください。"), quick_reply([("実績", "実績")])
    lines = ["【振り返り】"]
    for d, x in found[:10]:
        lines.append(f"\n■ {fmt_date(d)} {x.get('company', '')}：{x.get('task', '')}\n{x['review']}")
    return "\n".join(lines), quick_reply([("実績", "実績"), ("一覧", "一覧")])


def cmd_record_new(rest):
    """登録していなかった予定を、今日の完了済みとして記録する"""
    parsed = parse_free(f"{today().month}/{today().day} {rest}")
    if not parsed or not parsed[2]:
        return "企業名が読み取れませんでした。\n例：実績登録 リボルブ・シス 書類提出", None
    d, time_str, company, task = parsed
    stamp = now().isoformat(timespec="seconds")
    item = {"id": uuid.uuid4().hex[:8], "company": company, "task": task, "deadline": d.isoformat(),
            "status": "done", "done_at": stamp, "created_at": stamp}
    table.put_item(Item=item)
    return f"✅ 実績として記録しました。\n{line_for(None, d, item, show_when=False)}", quick_reply([("実績", "実績"), ("一覧", "一覧")])


# ====================================================================
# 何件もまとめて登録（企業からの案内メールの貼り付けなど）
#   【ボードルア】様
#   2026/12/04 15:00 ~ 16:30
#
#   【インフォテック】様
#   2026/12/10 13:30 ~ 15:30
# ====================================================================

def split_entries(raw):
    """空行で区切られたかたまり、または日付を含む行ごとに分ける"""
    raw = unicodedata.normalize("NFKC", raw).strip()
    blocks = [b.strip() for b in re.split(r"\n\s*\n", raw) if b.strip()]
    if len(blocks) >= 2:
        return blocks
    lines = [l.strip() for l in raw.split("\n") if l.strip()]
    dated = [l for l in lines if find_date(l)[0]]
    if len(lines) >= 2 and len(dated) == len(lines):
        return lines
    return [raw]


def register_item(d, time_str, company, task):
    item = {"id": uuid.uuid4().hex[:8], "company": company, "task": task, "deadline": d.isoformat(),
            "status": "active", "created_at": now().isoformat(timespec="seconds")}
    if time_str:
        item["time"] = time_str
    table.put_item(Item=item)
    return item


def try_multi_register(raw):
    entries = split_entries(raw)
    if len(entries) < 2:
        return None
    parsed = []
    for entry in entries:
        p = parse_free(re.sub(r"\s+", " ", entry))
        if not p or not p[2]:
            return None   # 1件でも読めなければ、まとめて登録はしない
        parsed.append(p)
    created, skipped = [], []
    for p in parsed:
        if find_similar(p[0], p[1], p[2]):
            skipped.append(p)
        else:
            created.append(register_item(*p))
    ids = {x["id"] for x in created}
    numbered = [(i, d, x) for i, (d, x) in enumerate(active_items(), start=1) if x["id"] in ids]
    lines = [f"{len(numbered)}件まとめて登録しました。"] + [line_for(i, d, x) for i, d, x in numbered]
    if skipped:
        lines.append("\n⚠️ 似た予定がすでにあるため、登録しなかったもの：")
        lines += [f"・{fmt_date(d)} {t or ''} {c}：{k}" for d, t, c, k in skipped]
        lines.append("別の予定なら、1件ずつ送り直してください。")
    buttons = [("一覧", "一覧")] + [(f"取消{i} {x.get('company', '')}", f"削除 {i}") for i, d, x in numbered[:12]]
    return "\n".join(lines), quick_reply(buttons)


# ====================================================================
# 案内メールの本文を貼り付けて登録
#   説明会の申し込み完了メールなどを丸ごと貼ると、開催日時と企業名を探して候補を出す
# ====================================================================

SKIP_LINE_RE = re.compile(r"予約日|申込日|申し込み日|受付日|送信日|発行日|作成日|更新日|Copyright|©")
NAME_CHARS = r"[^\s、。<>＜＞「」『』()（）【】:：/・\n]"
COMPANY_HINTS = [
    re.compile(r"(" + NAME_CHARS + r"{2,30}?)\s*(?:株式会社|\(株\)|㈱)"),      # KDDIアイレット株式会社
    re.compile(r"(?:株式会社|\(株\)|㈱)\s*(" + NAME_CHARS + r"{2,30})"),        # 株式会社ボードルア
    re.compile(r"【([^】]{2,30})】"),                                              # 【ボードルア】様
    re.compile(r"(?:企業名|会社名)\s*[:：]\s*(" + NAME_CHARS + r"{2,30})"),
]
# 【】の中でも、企業名ではないもの
NOT_COMPANY_RE = re.compile(r"オンライン|対面|重要|再送|ご案内|案内|日程|確定|変更|新卒|採用|年度|卒|説明会|面接|選考|インターン|締切|お知らせ")


def guess_company(text):
    """案内メールやスクショの文字から企業名を推定する（行の途中で改行されていても読めるようにつなげる）"""
    # まず行ごとに探し、見つからなければ改行をつなげて探す（「KDDI\nアイレット株式会社」のような折り返し対策）
    def search(source):
        for pattern in COMPANY_HINTS:
            for m in pattern.finditer(source):
                name = m.group(1).strip()
                if name and not NOT_COMPANY_RE.search(name):
                    return name
        return ""
    by_line, joined = search(text), search(re.sub(r"\n", "", text))
    if by_line and joined and joined != by_line and joined.endswith(by_line):
        return joined   # 「アイレット」より「KDDIアイレット」
    return by_line or joined


def candidates_from_text(text):
    """読み取った文字から、登録できそうな予定の候補を作る"""
    text = unicodedata.normalize("NFKC", text)
    company = guess_company(text)
    task = next((w for w in TASK_WORDS if w in re.sub(r"\n", "", text)), "")
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    found, seen = [], set()
    for n, line in enumerate(lines):
        if SKIP_LINE_RE.search(line):
            continue
        try:
            d, rest = find_date(line)
        except ValueError:
            continue
        if not d:
            continue
        nearby = rest + " " + (lines[n + 1] if n + 1 < len(lines) else "")
        try:
            start, end, _ = find_time(nearby)
        except ValueError:
            start, end = None, None
        if not company:
            p = parse_free(re.sub(r"\s+", " ", line))
            company = p[2] if p else ""
        key = (d, start)
        if key in seen:
            continue
        seen.add(key)
        when = f"{d.month}/{d.day}" + (f" {start}" if start else "") + (f"〜{end}" if end else "")
        found.append((f"{when} {company or '企業名'} {task or '予定'}".strip(), f"登録 {d.month}/{d.day} {company}"))
        if len(found) >= 5:
            break
    return found


def cmd_from_mail(raw):
    """長い文章（案内メールの本文など）から、登録候補をボタンで出す"""
    candidates = candidates_from_text(raw)
    if not candidates:
        return None
    lines = ["✉️ 本文から読み取りました。登録するものを押してください。"] + [f"・{c}" for c, _ in candidates]
    if any("企業名" in c for c, _ in candidates):
        lines.append("\n企業名が読めなかったものは、「日付 企業名 予定」の形で送ってください。")
    buttons = [(label, c) for c, label in candidates if "企業名" not in c]
    return "\n".join(lines), quick_reply(buttons + [("やめる", "一覧")])


IMAGE_REPLY = ("画像には対応していません。\n"
               "案内メールの本文をコピーしてそのまま貼り付けると、日時と企業名を読み取って登録できます。")


def handle_message(raw):
    """届いた文字のメッセージ1通に返事をする（状態・まとめて登録・通常の順に見る）"""
    norm = unicodedata.normalize("NFKC", raw).strip()
    state = get_state()
    if state and state.get("mode") in EDIT_PROMPTS:
        clear_state()
        if norm in ("今はしない", "やめる", "キャンセル"):
            return "変更をやめました。", quick_reply([("一覧", "一覧")])
        if not COMMAND_RE.match(norm):
            return apply_edit(state, norm)
    if state and state.get("mode") == "review":
        if norm in ("今はしない", "スキップ", "あとで", "なし"):
            clear_state()
            return "了解です。あとで残すときは「振り返り 実績の番号 内容」と送ってください。", quick_reply([("一覧", "一覧")])
        short_question = QUESTION_RE.search(norm) and len(norm) < 40
        if short_question:
            return handle_text(raw)   # 振り返りの入力待ちのまま、質問には答える
        if not COMMAND_RE.match(norm):
            save_review(state["target"], norm)
            clear_state()
            return ("📝 振り返りを保存しました。\n次に同じ企業の選考があるときは、前日の夜にこの内容をお知らせします。",
                    quick_reply([("振り返り", "振り返り"), ("一覧", "一覧")]))
        clear_state()
    result = try_multi_register(raw)
    if result:
        return result
    if len([l for l in raw.split("\n") if l.strip()]) >= 4:   # 何行もある文章はメールの本文とみなす
        result = cmd_from_mail(raw)
        if result:
            return result
    return handle_text(raw)


def handle_text(text):
    """メッセージ1通に対する返事（文字列, ボタン）を返す"""
    text = unicodedata.normalize("NFKC", text).strip()
    text = re.sub(r"\s+", " ", text)

    if text.startswith(FORCE_PREFIX):   # 似た予定の確認で「それでも登録」が押された
        return cmd_register(text) or ("登録できませんでした。", None)

    simple = {
        "一覧": lambda: cmd_list("all"), "いちらん": lambda: cmd_list("all"), "list": lambda: cmd_list("all"),
        "今日": lambda: cmd_list("today"), "きょう": lambda: cmd_list("today"),
        "明日": lambda: cmd_list("tomorrow"), "あした": lambda: cmd_list("tomorrow"),
        "今週": lambda: cmd_list("week"),
        "実績": cmd_record, "完了済み": cmd_record,
        "振り返り": cmd_review_list, "ふりかえり": cmd_review_list,
        "今はしない": lambda: ("了解です。", quick_reply([("一覧", "一覧")])),
        "ヘルプ": lambda: (HELP_TEXT, quick_reply([("一覧", "一覧"), ("今週", "今週")])),
        "使い方": lambda: (HELP_TEXT, None), "help": lambda: (HELP_TEXT, None),
    }
    if text in simple:
        return simple[text]()

    patterns = [
        (r"^完了 ?(.+)$", lambda m: cmd_done(m.group(1).strip())),
        (r"^戻す ?(\d+)$", lambda m: cmd_undo(m.group(1))),
        (r"^削除 ?(\d+)$", lambda m: cmd_delete(m.group(1))),
        (r"^詳細 ?(\d+)$", lambda m: cmd_detail(m.group(1))),
        (r"^変更 ?(\d+) (.+)$", lambda m: cmd_change(m.group(1), m.group(2))),
        (r"^メモ ?(\d+) (.+)$", lambda m: cmd_memo(m.group(1), m.group(2))),
        (r"^振り返り ?(\d+) (.+)$", lambda m: cmd_review(m.group(1), m.group(2))),
        (r"^実績登録 (.+)$", lambda m: cmd_record_new(m.group(1))),
    ]
    for pattern, func in patterns:
        m = re.match(pattern, text)
        if m:
            return func(m)

    if RECORD_RE.search(text) and re.search(r"見せ|教え|一覧|[?？]|は$|実績", text):
        return cmd_record()
    if QUESTION_RE.search(text):
        return cmd_ask(text)
    if RESULT_RE.search(text):
        return cmd_result(text)
    if CHANGE_RE.search(text):
        return cmd_change_natural(text)
    if CANCEL_RE.search(text):
        result = cmd_cancel_natural(text)
        if result:
            return result
    if DONE_RE.search(text) and not NOT_DONE_RE.search(text):
        result = cmd_done_natural(text)
        if result:
            return result

    result = cmd_register(text)
    if result:
        return result
    return "うまく読み取れませんでした。\n\n" + HELP_TEXT, quick_reply([("一覧", "一覧")])


# ====================================================================
# 定時の通知
# ====================================================================

def build_morning():
    items = active_items()
    t = today()
    limit = t + datetime.timedelta(days=DAYS_AHEAD)
    numbered = [(i, d, item) for i, (d, item) in enumerate(items, start=1)]
    overdue = [x for x in numbered if x[1] < t]
    today_items = [x for x in numbered if x[1] == t]
    soon = [x for x in numbered if t < x[1] <= limit]

    lines = [f"おはようございます。{fmt_date(t)}です。"]
    buttons = []
    if today_items:
        lines += ["", "🔴 今日"] + [line_for(i, d, x, show_when=False) for i, d, x in today_items]
        buttons += [(f"完了{i} {x.get('company', '')}", f"完了 {i}") for i, d, x in today_items]
    if soon:
        lines += ["", f"🟡 {DAYS_AHEAD}日以内"] + [line_for(i, d, x) for i, d, x in soon]
    if overdue:
        lines += ["", "⚠️ 期限切れ（終わったら完了に）"] + [line_for(i, d, x) for i, d, x in overdue]
        buttons += [(f"完了{i} {x.get('company', '')}", f"完了 {i}") for i, d, x in overdue]
    if not (today_items or soon or overdue):
        later = [x for x in numbered if x[1] > limit]
        if later:
            i, d, x = later[0]
            lines += ["", f"{DAYS_AHEAD}日以内の予定はありません。", f"次の予定：{line_for(i, d, x)}"]
        else:
            lines += ["", "登録されている予定はありません。今のうちに次の企業を進めましょう。"]
    buttons += [("一覧", "一覧"), ("今週", "今週")]
    return "\n".join(lines), quick_reply(buttons)


def build_evening():
    """明日の予定があるときだけ通知する（無料の送信数を節約するため）"""
    items = active_items()
    tm = today() + datetime.timedelta(days=1)
    numbered = [(i, d, item) for i, (d, item) in enumerate(items, start=1) if d == tm]
    if not numbered:
        return None, None
    lines = ["🌙 明日の予定です。準備は大丈夫ですか？", ""]
    for i, d, item in numbered:
        lines.append(line_for(i, d, item, show_when=False))
        if item.get("memo"):
            lines.append(f"　📝 {item['memo']}")
        for extra in reviews_text(item.get("company", ""))[1:]:
            lines.append(f"　{extra.replace('📝 ', '')}" if extra != "📝 前回の振り返り" else "　📝 前回の振り返り")
    return "\n".join(lines), quick_reply([("一覧", "一覧"), ("明日", "明日")])


def handle_schedule(event):
    # テストでは {"mode": "morning"} や {"mode": "evening"} で指定できる。
    # 指定がなければ、日本時間の15時より前なら朝、後なら夜の通知とみなす。
    mode = event.get("mode") or ("morning" if now().hour < 15 else "evening")
    text, quick = build_morning() if mode == "morning" else build_evening()
    if text is None:
        print(f"{mode}: 送る内容がないので通知しません")
        return {"statusCode": 200, "body": "skipped"}
    status = push(text, quick)
    print(f"{mode}: LINE送信ステータス {status}\n{text}")
    return {"statusCode": status, "body": text}


# ====================================================================
# 入口
# ====================================================================

def handle_webhook(event):
    body = event.get("body") or ""
    body_bytes = base64.b64decode(body) if event.get("isBase64Encoded") else body.encode("utf-8")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    if not verify_signature(body_bytes, headers.get("x-line-signature")):
        print("署名の検証に失敗しました")
        return {"statusCode": 403, "body": "invalid signature"}

    payload = json.loads(body_bytes.decode("utf-8") or "{}")
    for ev in payload.get("events", []):
        kind = "postback" if ev.get("type") == "postback" else ev.get("message", {}).get("type")
        if ev.get("type") not in ("message", "postback") or kind not in ("text", "image", "postback"):
            continue
        try:
            if ev.get("source", {}).get("userId") != LINE_USER_ID:
                answer, quick = "このbotは管理者専用です。", None
            elif kind == "postback":
                answer, quick = handle_postback(ev["postback"].get("data", ""), ev["postback"].get("params") or {})
            elif kind == "image":
                answer, quick = IMAGE_REPLY, None
            else:
                answer, quick = handle_message(ev["message"]["text"])
        except ValueError:
            answer, quick = "日付か時刻が正しくありません。\n例：12/17 14:00 サーバーワークス 一次面接", None
        except Exception as e:  # 想定外のエラーでもLINEには返事をする
            print(f"エラー: {e!r}")
            answer, quick = "エラーが発生しました。時間をおいてもう一度試してください。", None
        try:
            reply(ev["replyToken"], answer, quick)
        except Exception as e:
            print(f"返信エラー: {e!r}")
    return {"statusCode": 200, "body": "OK"}


def lambda_handler(event, context):
    event = event or {}
    if "body" in event or "requestContext" in event:
        return handle_webhook(event)   # LINEからのメッセージ
    return handle_schedule(event)      # EventBridgeの定時実行、またはコンソールからのテスト
