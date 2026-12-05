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

■ 報告する
・Qsolの面談終わった　→ 完了に
・DTSの説明会を12/24に変更　→ 変更の確認
・DTSの説明会キャンセルになった　→ 削除の確認
・サーバーワークス通過した！　→ 完了の確認
・終わったやつ見せて　→ 実績

■ 見る
・一覧　・今日　・明日　・今週
・詳細 1　（メモも表示）
・実績　（完了した予定）

■ 操作（番号は「一覧」の番号）
・完了 1　/ 完了 サーバーワークス
・変更 1 12/20 15:00
・メモ 1 持ち物：履歴書
・削除 1
・戻す 1　（「実績」の番号。完了を取り消す）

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


def text_message(text, quick=None):
    message = {"type": "text", "text": text[:5000]}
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
    text = re.sub(r"株式会社|\(株\)|㈱|有限会社", " ", text)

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

def cmd_register(text):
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
    return text_out, quick_reply([("一覧", "一覧"), ("今週", "今週"), ("取り消す", f"削除 {number}")])


def view(title, items_with_index, empty_text):
    if not items_with_index:
        return empty_text, quick_reply([("一覧", "一覧"), ("ヘルプ", "ヘルプ")])
    lines = [title]
    buttons = []
    for i, d, item in items_with_index:
        lines.append(line_for(i, d, item))
        buttons.append((f"完了{i} {item.get('company', '')}", f"完了 {i}"))
    buttons += [("今週", "今週"), ("実績", "実績")]
    return "\n".join(lines), quick_reply(buttons)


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
    lines = [line_for(int(index_text), d, item)]
    if item.get("memo"):
        lines.append(f"\n📝 {item['memo']}")
    return "\n".join(lines), quick_reply([("完了", f"完了 {index_text}"), ("一覧", "一覧")])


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
    return (f"✅ 完了にしました。お疲れさまでした！\n{line_for(None, d, item, show_when=False)}\n\n残りの予定：{remaining}件",
            quick_reply([("一覧", "一覧"), ("取り消す", "戻す 1"), ("実績", "実績")]))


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
DONE_RE = re.compile(r"終わった|おわった|終わりました|行ってきた|いってきた|受けてきた|出した|提出した|済んだ|すんだ|完了した|やった")
CANCEL_RE = re.compile(r"なくなった|無くなった|キャンセル|中止|辞退|取りやめ|やめた")


def words_in(text):
    """企業名さがし用に、ひらがな以外のかたまりを取り出す"""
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
        body, buttons = view(title, pool, empty)
        return f"{len(pool)}件です。\n\n{body}", buttons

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
    if not used or not hits:
        return None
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


def handle_text(text):
    """メッセージ1通に対する返事（文字列, ボタン）を返す"""
    text = unicodedata.normalize("NFKC", text).strip()
    text = re.sub(r"\s+", " ", text)

    simple = {
        "一覧": lambda: cmd_list("all"), "いちらん": lambda: cmd_list("all"), "list": lambda: cmd_list("all"),
        "今日": lambda: cmd_list("today"), "きょう": lambda: cmd_list("today"),
        "明日": lambda: cmd_list("tomorrow"), "あした": lambda: cmd_list("tomorrow"),
        "今週": lambda: cmd_list("week"),
        "実績": cmd_record, "完了済み": cmd_record,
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
    if DONE_RE.search(text):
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
        if ev.get("type") != "message" or ev.get("message", {}).get("type") != "text":
            continue
        try:
            if ev.get("source", {}).get("userId") != LINE_USER_ID:
                answer, quick = "このbotは管理者専用です。", None
            else:
                answer, quick = handle_text(ev["message"]["text"])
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
