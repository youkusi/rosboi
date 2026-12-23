#!/usr/bin/env python3
"""Собирает файл календаря schedule.ics из расписания РОСБИОТЕХ.

Запуск:  python build_ics.py
Проверка без сети:  python build_ics.py --input saved.html
"""

import argparse
from html import escape, unescape
import hashlib
from html import escape
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

# ---------------------------------------------------------------- настройки
GROUP_ID = 18257
GROUP_NAME = "26о-060301-ПБ/2"
SUBGROUP = 1
PAGE_URL = "https://dekanat.rosbiotech.ru/Rasp/Rasp.aspx?group=18257&sem=1"
OUT_DIR = Path("public")
# --------------------------------------------------------------------------

TYPE_NAMES = {
    "лек": "лекция", "пр": "практика", "лаб": "лабораторная",
    "зч": "зачёт", "эк": "экзамен", "кпр": "курсовой проект",
    "кр": "курсовая работа", "конс": "консультация",
}

KIND_RE = r"^(лек|пр|лаб|зч|эк|кпр|кр|конс)\b"


def split_subject(raw: str):
    s = raw.strip()
    kind = None
    m = re.match(r"^(лек|пр|лаб|зч|эк|кпр|кр|конс)\.?\s+(.*)$", s, re.I)
    if m:
        kind, s = m[1].lower(), m[2]
    sub = None
    m = re.search(r",?\s*п/г\s*(\d+)\s*$", s, re.I)
    if m:
        sub = int(m[1])
        s = s[: m.start()].strip()
    return kind, s, sub


def keep(lesson, subgroup=SUBGROUP) -> bool:
    if not subgroup or lesson["subgroup"] in (None, 0):
        return True
    return lesson["subgroup"] == subgroup


# ---------------------------------------------------------------- парсинг HTML
def _clean(cell: str) -> str:
    # <br> -> перенос, теги -> пусто, сущности (&nbsp; и т.п.) -> символы
    s = re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", cell))
    return unescape(s).strip()


def _is_time(s: str) -> bool:
    return bool(re.search(r"\d{2}:\d{2}", s))


def _is_date(s: str) -> bool:
    return bool(re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", s))


def _teacher_room(vals):
    for v in vals:
        if "ауд." in v:
            t, r = v.rsplit("ауд.", 1)
            return t.strip().rstrip("-").strip(), "ауд. " + r.strip()
    return "", ""


def parse_html(html: str) -> list[dict]:
    """Парсит расписание по содержимому ячеек (не по индексам).
    Ведущая пустая колонка и строки-продолжения без времени не мешают."""
    lessons, cur_date, cur_slot = [], None, None
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = [_clean(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
        vals = [c for c in cells if c]
        if not vals:
            continue
        row = " ".join(vals)

        # строка-дата: есть дата, но нет времени
        dm = re.search(r"\b(\d{2})\.(\d{2})\.(\d{4})\b", row)
        if dm and not _is_time(row):
            cur_date = date(int(dm[3]), int(dm[2]), int(dm[1]))
            cur_slot = None
            continue
        if cur_date is None:
            continue

        # дисциплина: первая ячейка, которая не время, не аудитория и не дата
        subj = next((v for v in vals if not _is_time(v) and "ауд." not in v and not _is_date(v)), None)
        if not subj:
            continue

        # время: если есть в строке — обновляем текущий слот, иначе наследуем
        tm = re.search(r"(\d{2}):(\d{2})\D+(\d{2}):(\d{2})", row)
        if tm:
            cur_slot = ((int(tm[1]), int(tm[2])), (int(tm[3]), int(tm[4])))
        start, end = cur_slot if cur_slot else (None, None)

        kind, subject, sub = split_subject(subj)
        teacher, room = _teacher_room(vals)
        lessons.append({
            "date": cur_date, "start": start, "end": end,
            "kind": kind, "subject": subject, "subgroup": sub,
            "teacher": teacher, "room": room,
        })
    return lessons


# ---------------------------------------------------------------- iCalendar
def esc(text: str) -> str:
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r", "").replace("\n", "\\n"))


def fold(line: str) -> str:
    data = line.encode("utf-8")
    parts, limit = [], 75
    while len(data) > limit:
        cut = limit
        while (data[cut] & 0xC0) == 0x80:
            cut -= 1
        parts.append(data[:cut])
        data = data[cut:]
        limit = 74
    parts.append(data)
    return "\r\n ".join(p.decode("utf-8") for p in parts)


def stamp(day: date, hm) -> str:
    return f"{day:%Y%m%d}T{hm[0]:02d}{hm[1]:02d}00"


def build_ics(lessons, alarm=0) -> str:
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//rosbiotech-schedule//RU",
        "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        f"X-WR-CALNAME:Расписание {GROUP_NAME}", "X-WR-TIMEZONE:Europe/Moscow",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H", "X-PUBLISHED-TTL:PT6H",
        "BEGIN:VTIMEZONE", "TZID:Europe/Moscow", "BEGIN:STANDARD",
        "DTSTART:19700101T000000", "TZOFFSETFROM:+0300", "TZOFFSETTO:+0300",
        "TZNAME:MSK", "END:STANDARD", "END:VTIMEZONE",
    ]
    seen = set()
    for les in sorted(lessons, key=lambda x: (x["date"], x["start"] or (0, 0), x["subject"])):
        key = (les["date"], les["start"], les["end"], les["kind"], les["subject"], les["subgroup"], les["room"])
        if key in seen:
            continue
        seen.add(key)
        kind_ru = TYPE_NAMES.get(les["kind"] or "", "")
        summary = les["subject"] + (f" ({kind_ru})" if kind_ru else "")
        description = []
        if les["teacher"]:
            description.append(les["teacher"])
        if les["subgroup"]:
            description.append(f"подгруппа {les['subgroup']}")
        uid_src = "|".join(map(str, key[:6]))
        uid = hashlib.sha1(uid_src.encode("utf-8")).hexdigest()[:20] + "@rosbiotech-schedule"
        lines += ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{now}"]
        if les["start"] and les["end"]:
            lines.append(f"DTSTART;TZID=Europe/Moscow:{stamp(les['date'], les['start'])}")
            lines.append(f"DTEND;TZID=Europe/Moscow:{stamp(les['date'], les['end'])}")
        else:
            lines.append(f"DTSTART;VALUE=DATE:{les['date']:%Y%m%d}")
            lines.append(f"DTEND;VALUE=DATE:{les['date'] + timedelta(days=1):%Y%m%d}")
        lines.append(f"SUMMARY:{esc(summary)}")
        if les["room"]:
            lines.append(f"LOCATION:{esc(les['room'])}")
        if description:
            lines.append(f"DESCRIPTION:{esc(chr(10).join(description))}")
        if alarm and les["start"] and les["end"]:
            lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"TRIGGER:-PT{alarm}M",
                      f"DESCRIPTION:{esc(summary)}", "END:VALARM"]
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(x) for x in lines) + "\r\n"


# ---------------------------------------------------------------- загрузка
def download(url: str, tries: int = 3) -> str:
    req = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml",
    })
    last = None
    for i in range(tries):
        try:
            with urlopen(req, timeout=60) as resp:
                data = resp.read()
                try:
                    return data.decode("utf-8")
                except UnicodeDecodeError:
                    return data.decode("cp1251")
        except (URLError, TimeoutError, OSError) as err:
            last = err
            if i + 1 < tries:
                time.sleep(5 * (i + 1))
    sys.exit(f"Не удалось скачать {url}: {last}")

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--subgroup", type=int, choices=[0, 1, 2], default=SUBGROUP)
    ap.add_argument("--alarm", type=int, default=0)
    ap.add_argument("--input", help="взять расписание из сохранённого HTML, без сети")
    ap.add_argument("--save-raw", help="сохранить ответ сервера в файл")
    args = ap.parse_args()
    if args.alarm < 0:
        ap.error("Время напоминания должно быть положительным")

    # 1. Загрузка
    if args.input:
        raw = Path(args.input).read_text(encoding="utf-8")
    else:
        raw = download(PAGE_URL)
    if args.save_raw:
        Path(args.save_raw).write_text(raw, encoding="utf-8")

    # 2. Парсинг
    lessons = [x for x in parse_html(raw) if keep(x, args.subgroup)]
    if not lessons:
        print("Занятий не найдено. Структура первых 40 строк таблицы:")
        shown = 0
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", raw, re.S):
            vals = [c for c in (_clean(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)) if c]
            if vals:
                print(shown, vals)
                shown += 1
                if shown >= 40:
                    break
        sys.exit(1)

    # 3. Вдохновляющие фразы на каждый день
    PHRASES = [
        "Ты сегодня очень хорошо выглядишь. Удачи в универе, любимая) 💕",
        "Доброе утро, красивая. Сегодня точно всё получится 🌸",
        "Просыпайся, соня — мир ждёт тебя ☀️",
        "Ты у меня умничка, не забывай об этом 🥰",
        "Сегодня будет классный день — я чувствую ✨",
        "Не забудь позавтракать, я переживаю 🥐",
        "Ты самая лучшая. Серьёзно 🫶",
        "Иди покоряй этот день, я в тебя верю 💪",
        "Улыбнись — тебе идёт 😊",
        "Сегодня ты точно всех очаруешь 💫",
        "Помни: ты справлялась со всем раньше, справишься и сейчас 🌟",
        "Обнимаю крепко. Хорошей пары! 🤗",
        "Ты сегодня особенно красивая, имей в виду 😏",
        "Не загоняйся — ты всё знаешь, просто волнуйся меньше 🧘‍♀️",
        "Я горжусь тобой. Даже если ты об этом не знаешь 🥹",
        "Выпей кофе и вперёд — ты сможешь ☕",
        "Ты моя мотивация, а я — твоя. Договорились? 🤝",
        "Сегодня отличный день, чтобы быть собой 💖",
        "Не забывай пить воду, пожалуйста 🫧",
        "Ты сильнее, чем думаешь. Напоминаю 🌷",
        "Удачи сегодня! Жду, когда расскажешь, как всё прошло 💌",
        "Ты невероятная. Просто так, к слову 🌺",
        "Сегодня твой день — иди и забери его 👑",
        "Мне повезло с тобой. Не забывай 🍀",
        "Дыши глубже. Ты справишься, я рядом 🫂",
        "Ты сегодня сияешь — даже через экран 🌞",
        "Всё, что ты делаешь — уже круто. Продолжай 🚀",
        "Люблю. Удачи на парах 💘",
        "Ты — лучшее, что со мной случилось. На учёбу! 🎓",
        "Сегодня будет хорошо. Потому что ты там есть 🌈",
    ]
    days_set = sorted({x["date"] for x in lessons})
    for day in days_set:
        phrase = PHRASES[day.timetuple().tm_yday % len(PHRASES)]
        lessons.append({
            "date": day,
            "start": (8, 0),
            "end": (8, 30),
            "kind": None,
            "subject": phrase,
            "subgroup": None,
            "teacher": "РОСБИОТЕХ · мотивация на день",
            "room": "",
        })

    # 4. Фиксированное событие: дата обновления календаря
    now_msk = datetime.now(timezone(timedelta(hours=3)))
    lessons.append({
        "date": date(2026, 12, 16),
        "start": None,
        "end": None,
        "kind": None,
        "subject": "Дата обновления",
        "subgroup": None,
        "teacher": f"Обновлено {now_msk:%d.%m.%Y в %H:%M} МСК",
        "room": "",
    })

    # 5. Объединение дубликатов (если в одном слоте две аудитории/препода)
    merged = {}
    for lesson in lessons:
        start, end = lesson["start"], lesson["end"]
        if bool(start) != bool(end) or (start and start >= end):
            sys.exit(f"Проверьте время занятия {lesson['subject']} {lesson['date']}. Файл не обновлён.")
        key = tuple(lesson[k] for k in ("date", "start", "end", "kind", "subject", "subgroup"))
        target = merged.setdefault(key, lesson.copy())
        for field in ("room", "teacher"):
            value = lesson[field]
            if value and value not in target[field].split(" / "):
                target[field] = " / ".join(filter(None, (target[field], value)))
    lessons = list(merged.values())

    # 6. Запись файлов
    OUT_DIR.mkdir(exist_ok=True)
    tmp = OUT_DIR / "schedule.ics.tmp"
    tmp.write_bytes(build_ics(lessons, args.alarm).encode())
    tmp.replace(OUT_DIR / "schedule.ics")

    label = f"Подгруппа {args.subgroup}" if args.subgroup else "Вся группа"
    page = f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Расписание РОСБИОТЕХ</title>
<style>body{{font:18px system-ui;margin:10vh auto;padding:20px;max-width:480px;color:#143036}}
a{{color:#006958}}#subscribe{{display:block;background:#006958;color:white;padding:16px;border-radius:14px;text-align:center;text-decoration:none}}
#subscribe[hidden]{{display:none}}input{{width:100%;font-size:16px}}</style>
РОСБИОТЕХ · Москва<h1>{escape(GROUP_NAME)}</h1>
<p>{label} · Занятий — {len(lessons)}</p>
<a id="subscribe" hidden>Подписаться на iPhone</a>
<p id="info">Для подписки откройте опубликованную страницу через HTTPS.</p>
<input hidden readonly aria-label="Ссылка на календарь" onclick="this.select()">
<p><a href="schedule.ics">Скачать .ics один раз</a></p>
<script>
if(location.protocol==="https:"){{
 const url=new URL("schedule.ics",location.href).href;
 const link=document.querySelector("#subscribe"), box=document.querySelector("input");
 link.href=url.replace(/^https:/,"webcal:");
 link.hidden=box.hidden=false;
 box.value=url;
 document.querySelector("#info").textContent="Для ручной подписки скопируйте адрес";
}}
</script></html>"""
    (OUT_DIR / "index.html").write_text(page, encoding="utf-8")
    days = sorted({x["date"] for x in lessons})
    print(f"Готово: {len(lessons)} событий, с {days[0]} по {days[-1]}.")


if __name__ == "__main__":
    main()

