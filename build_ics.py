#!/usr/bin/env python3
"""Собирает файл календаря schedule.ics из расписания РОСБИОТЕХ.

Что делает:
1. Скачивает расписание группы с dekanat.rosbiotech.ru (без пароля).
2. Превращает каждую пару в событие календаря.
3. Кладёт результат в public/schedule.ics (его потом публикует GitHub Pages).

Нужен только Python 3.10+, сторонние пакеты не нужны.

Запуск:  python build_ics.py
Проверка без сети:  python build_ics.py --input saved.html
"""

import argparse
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
GROUP_ID = 18257              # код группы (число после group= в адресе страницы)
GROUP_NAME = "26о-060301-ПБ/2"
SUBGROUP = 1              # 1 или 2: оставить только пары своей подгруппы.
                              # None: попадут пары обеих подгрупп.
PAGE_URL = "https://dekanat.rosbiotech.ru/Rasp/Rasp.aspx?group=18257&sem=1"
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


def keep(lesson, subgroup=SUBGROUP) -> bool:
    if not subgroup or lesson["subgroup"] in (None, 0):
        return True
    return lesson["subgroup"] == subgroup


# ---------------------------------------------------------------- парсинг HTML
def parse_html(html: str) -> list[dict]:
    """Парсит расписание из HTML-страницы dekanat.rosbiotech.ru."""
    lessons, cur_date = [], None
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = [
            re.sub(r"<br\s*/?>", "\n", re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)
        ]
        if not cells:
            continue
        # Строка-заголовок с датой
        if len(cells) == 1 and re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", cells[0]):
            cur_date = datetime.strptime(cells[0], "%d.%m.%Y").date()
            continue
        if cur_date is None or len(cells) < 2:
            continue
        m = re.search(r"(\d{2}):(\d{2})\s*\n?\s*(\d{2}):(\d{2})", cells[0])
        if not m:
            continue  # зачёты без времени — они дублируются в строке выше с временем
        start, end = (int(m[1]), int(m[2])), (int(m[3]), int(m[4]))
        kind, subject, sub = split_subject(cells[1])
        teacher, room = "", ""
        if len(cells) >= 3 and cells[2] and cells[2] != "--":
            if "ауд." in cells[2]:
                t, r = cells[2].rsplit("ауд.", 1)
                teacher = t.strip().rstrip("-").strip()
                room = "ауд. " + r.strip()
            else:
                teacher = cells[2].strip()
        lessons.append(
            {
                "date": cur_date,
                "start": start,
                "end": end,
                "kind": kind,
                "subject": subject,
                "subgroup": sub,
                "teacher": teacher,
                "room": room,
            }
        )
    return lessons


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
            "Accept": "text/html,application/xhtml+xml",
        },
    )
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
    ap.add_argument("--subgroup", type=int, choices=[0, 1, 2], default=SUBGROUP,
                    help="1 или 2, 0 для всей группы")
    ap.add_argument("--alarm", type=int, default=0, help="напоминание за N минут, 0 отключает")
    ap.add_argument("--input", help="взять расписание из сохранённого HTML, без сети")
    ap.add_argument("--save-raw", help="сохранить ответ сервера в файл (для разбора проблем)")
    args = ap.parse_args()
    if args.alarm < 0:
        ap.error("Время напоминания должно быть положительным")

    if args.input:
        raw = Path(args.input).read_text(encoding="utf-8")
    else:
        raw = download(PAGE_URL)
    if args.save_raw:
        Path(args.save_raw).write_text(raw, encoding="utf-8")

    lessons = [x for x in parse_html(raw) if keep(x, args.subgroup)]
    if not lessons:
        print("Занятий не найдено, файл не обновлён.")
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
    lessons = [x for x in parse_html(raw) if keep(x, args.subgroup)]
    if not lessons:
        print("Занятий не найдено. Начало ответа сервера:")
        print(raw[:1500])
        print("---")
        print("Количество <tr> в ответе:", raw.lower().count("<tr"))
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
