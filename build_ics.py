#!/usr/bin/env python3
"""Собирает файл календаря schedule.ics из расписания РОСБИОТЕХ.

Что делает:
1. Скачивает расписание группы с dekanat.rosbiotech.ru (без пароля).
2. Превращает каждую пару в событие календаря.
3. Кладёт результат в public/schedule.ics (его потом публикует GitHub Pages).

Нужен только Python 3.10+, сторонние пакеты не нужны.

Запуск:  python build_ics.py
Проверка без сети:  python build_ics.py --input saved.json
"""

import argparse
import hashlib
from html import escape
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

# ---------------------------------------------------------------- настройки
GROUP_ID = 18257              # код группы (число после group= в адресе страницы)
GROUP_NAME = "26о-060301-ПБ/2"
SUBGROUP = 1              # 1 или 2: оставить только пары своей подгруппы.
                              # None: попадут пары обеих подгрупп.
API_URL = "https://dekanat.rosbiotech.ru/api/Rasp?idGroup={id}"
OUT_DIR = Path("public")
# --------------------------------------------------------------------------

TYPE_NAMES = {
    "лек": "лекция",
    "пр": "практика",
    "лаб": "лабораторная",
    "зч": "зачёт",
    "эк": "экзамен",
    "кпр": "курсовой проект",
    "кр": "курсовая работа",
    "конс": "консультация",
}

# Возможные названия полей в ответе сервера (регистр и «_» не важны).
KEYS_DATE = ("дата", "date")
KEYS_START = ("начало", "start", "timestart", "времяначала")
KEYS_END = ("конец", "end", "timeend", "времяокончания")
KEYS_SUBJECT = ("дисциплина", "discipline", "subject", "название", "title")
KEYS_TEACHER = ("преподаватель", "teacher", "фио")
KEYS_ROOM = ("аудитория", "audience", "auditory", "room")
KEYS_SUBGROUP = ("подгруппа", "subgroup")


def norm(key: str) -> str:
    return re.sub(r"[\s_\-]", "", str(key).lower())


def pick(item: dict, exact, contains=(), ok=lambda v: True):
    """Достаёт значение из словаря по одному из возможных названий поля."""
    keys = {norm(k): k for k in item}
    for name in exact:
        k = keys.get(name)
        if k is not None and item[k] not in (None, "") and ok(item[k]):
            return item[k]
    for nk, k in keys.items():
        if any(t in nk for t in contains) and item[k] not in (None, "") and ok(item[k]):
            return item[k]
    return None


def parse_date(value):
    s = str(value)
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return date(int(m[1]), int(m[2]), int(m[3]))
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", s)
    if m:
        return date(int(m[3]), int(m[2]), int(m[1]))
    return None


def parse_time(value):
    m = re.search(r"(\d{1,2}):(\d{2})", str(value))
    if not m:
        return None
    h, minute = map(int, m.groups())
    if h > 23 or minute > 59:
        raise ValueError(f"Некорректное время: {value}")
    return h, minute


def split_subject(raw: str):
    """'лаб Клеточная биология, п/г 2' -> ('лаб', 'Клеточная биология', 2)"""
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


def find_items(obj):
    """Ищет в ответе сервера список занятий (список словарей с полем даты)."""
    if isinstance(obj, list):
        dicts = [x for x in obj if isinstance(x, dict)]
        if dicts and any(pick(d, KEYS_DATE, ok=lambda v: parse_date(v)) for d in dicts[:20]):
            return dicts
        for x in obj:
            found = find_items(x)
            if found:
                return found
    elif isinstance(obj, dict):
        for v in obj.values():
            found = find_items(v)
            if found:
                return found
    return []


def parse_lessons(payload):
    lessons = []
    for item in find_items(payload):
        day = parse_date(pick(item, KEYS_DATE, ok=lambda v: parse_date(v)))
        if day is None:
            continue
        start = parse_time(pick(item, KEYS_START, ("начал",), ok=parse_time))
        end = parse_time(pick(item, KEYS_END, ("конец", "оконч"), ok=parse_time))
        raw_subject = pick(item, KEYS_SUBJECT, ("дисциплин",))
        if not raw_subject:
            continue
        kind, subject, sub = split_subject(str(raw_subject))
        sub_field = pick(item, KEYS_SUBGROUP)
        if sub is None and sub_field is not None:
            m = re.search(r"\d+", str(sub_field))
            sub = int(m[0]) if m else None
        teacher = pick(item, KEYS_TEACHER, ("преподав",))
        room = pick(item, KEYS_ROOM, ("аудитор",))
        lessons.append(
            {
                "date": day,
                "start": start,
                "end": end,
                "kind": kind,
                "subject": subject,
                "subgroup": sub,
                "teacher": str(teacher).strip() if teacher else "",
                "room": str(room).strip() if room else "",
            }
        )
    return lessons


def keep(lesson, subgroup=SUBGROUP) -> bool:
    if not subgroup or lesson["subgroup"] in (None, 0):
        return True
    return lesson["subgroup"] == subgroup


# ---------------------------------------------------------------- iCalendar
def esc(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r", "")
        .replace("\n", "\\n")
    )


def fold(line: str) -> str:
    """Строки в .ics не длиннее 75 байт; длинные переносятся с пробелом."""
    data = line.encode("utf-8")
    parts, limit = [], 75
    while len(data) > limit:
        cut = limit
        while (data[cut] & 0xC0) == 0x80:  # не рубим символ посередине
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
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//rosbiotech-schedule//RU",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:Расписание {GROUP_NAME}",
        "X-WR-TIMEZONE:Europe/Moscow",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
        "BEGIN:VTIMEZONE",
        "TZID:Europe/Moscow",
        "BEGIN:STANDARD",
        "DTSTART:19700101T000000",
        "TZOFFSETFROM:+0300",
        "TZOFFSETTO:+0300",
        "TZNAME:MSK",
        "END:STANDARD",
        "END:VTIMEZONE",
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
        else:  # зачёты и экзамены без времени: событие на весь день
            lines.append(f"DTSTART;VALUE=DATE:{les['date']:%Y%m%d}")
            lines.append(f"DTEND;VALUE=DATE:{les['date'] + timedelta(days=1):%Y%m%d}")
        lines.append(f"SUMMARY:{esc(summary)}")
        if les["room"]:
            lines.append(f"LOCATION:{esc('ауд. ' + les['room'])}")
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
    req = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
            "Accept": "application/json",
        },
    )
    last = None
    for i in range(tries):
        try:
            with urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8")
        except (URLError, TimeoutError, OSError) as err:
            last = err
            if i + 1 < tries:
                time.sleep(5 * (i + 1))
    sys.exit(f"Не удалось скачать {url}: {last}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--subgroup", type=int, choices=[0, 1, 2], default=SUBGROUP,
                    help="1 или 2, 0 для всей группы")
    ap.add_argument("--alarm", type=int, default=0, help="напоминание за N минут, 0 отключает")
    ap.add_argument("--input", help="взять расписание из сохранённого JSON, без сети")
    ap.add_argument("--save-raw", help="сохранить ответ сервера в файл (для разбора проблем)")
    args = ap.parse_args()
    if args.alarm < 0:
        ap.error("Время напоминания должно быть положительным")

    if args.input:
        raw = Path(args.input).read_text(encoding="utf-8")
    else:
        raw = download(API_URL.format(id=GROUP_ID))
    if args.save_raw:
        Path(args.save_raw).write_text(raw, encoding="utf-8")

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print("Ответ сервера не похож на JSON. Начало ответа:")
        print(raw[:800])
        sys.exit(1)

    lessons = [x for x in parse_lessons(payload) if keep(x, args.subgroup)]
    if not lessons:
        # Старый файл расписания не трогаем: пустой календарь не должен его затереть.
        print("Занятий не найдено, файл не обновлён. Ответ сервера (начало):")
        print(raw[:800])
        items = find_items(payload)
        if items:
            print("Поля первого элемента:", list(items[0].keys()))
        sys.exit(1)

    merged = {}
    for lesson in lessons:
        start, end = lesson["start"], lesson["end"]
        if bool(start) != bool(end) or (start and start >= end):
            sys.exit(f"Проверьте время занятия {lesson['subject']} {lesson['date']}. Файл не обновлён.")
        key = tuple(lesson[k] for k in ("date","start","end","kind","subject","subgroup"))
        target = merged.setdefault(key, lesson.copy())
        for field in ("room", "teacher"):
            value = lesson[field]
            if value and value not in target[field].split(" / "):
                target[field] = " / ".join(filter(None, (target[field], value)))
    lessons = list(merged.values())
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
    print(f"Готово: {len(lessons)} занятий, с {days[0]} по {days[-1]}.")


if __name__ == "__main__":
    main()
