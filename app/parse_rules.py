"""Детерминированный разбор запроса (без LLM): то, что надёжно вынимается регулярками.

Используется (1) как подсказка и сверка для LLM-разбора (шаг 2), (2) для выбора шаблона кодом (шаг 3),
(3) как запасной режим, если шлюз недоступен. Поле source показывает, откуда значение.
"""
from __future__ import annotations

import re

from .models import HourRules, ParsedRequest, ProgramType

_NUM_WORDS = {"один": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6,
              "семь": 7, "восемь": 8}


def choose_template(text: str) -> ProgramType | None:
    """Шаг 3: шаблон выбирает код. ПК — повышение квалификации/стажировка/профстандарт; ОРП — школьники/общеразвивающая."""
    t = text.lower()
    pk = any(k in t for k in ("повышени", "квалификац", "стажировк", "профстандарт", "дпп", "дополнительн профессиональ"))
    orp = any(k in t for k in ("общеразвива", "школьник", " класс", "детей", "дети ", "подрост"))
    if pk and not orp:
        return ProgramType.PK
    if orp and not pk:
        return ProgramType.ORP
    return None   # не определилось однозначно → уточняющий вопрос


_SHARE_WORDS = {"половин": 0.5, "трети": 1 / 3, "треть": 1 / 3, "четверт": 0.25, "двух трет": 2 / 3}


def practice_share(t: str) -> float | None:
    """«практики не меньше половины / 60 % / двух третей всех часов» → доля; иначе None."""
    m = re.search(r"практи\w*[^.\n]{0,40}?(?:не\s*меньше|не\s*менее|минимум|как\s*минимум|от)\s*([^.\n]{1,30})", t)
    if not m:
        return None
    tail = m.group(1)
    pm = re.search(r"(\d{1,3})\s*(?:%|процент)", tail)
    if pm:
        return min(1.0, int(pm.group(1)) / 100)
    for w, v in sorted(_SHARE_WORDS.items(), key=lambda x: -len(x[0])):
        if w in tail:
            return v
    return None


def _int(s: str) -> int | None:
    s = s.lower()
    return int(s) if s.isdigit() else _NUM_WORDS.get(s)


def extract(text: str) -> ParsedRequest:
    t = text.lower()
    src: dict[str, str] = {}
    r = HourRules()

    hours = None
    m = re.search(r"(?:объ[её]м\w*|на)\s*(\d{2,4})\s*(?:академ\w*\s*)?час", t) or re.search(r"\b(\d{2,4})\s*(?:академ\w*\s*)?час(?:а|ов)\b", t)
    if m:
        hours = int(m.group(1))
        r.total = hours
        src["hours"] = "из запроса"

    m = re.search(r"по\s*(\w+)\s*час\w*\s*(\w+)\s*раз\w*\s*в\s*неделю", t)
    if m:
        r.lesson_hours, r.lessons_per_week = _int(m.group(1)), _int(m.group(2))
    m = re.search(r"(?:не\s*больше|не\s*более|до|максимум)\s*(\d+)\s*(?:ак\w*\s*)?час\w*\s*(?:в\s*день|в\s*сутки|ежедневно)", t)
    if m:
        r.max_hours_per_day = int(m.group(1))
    share = practice_share(t)
    if share is not None:
        r.practice_min_share = share
    m = re.search(r"(?:итогов\w*\s*аттестац\w*|экзамен\w*|защит\w*)[^.\n]{0,40}?(\d+)\s*(?:ак\w*\s*)?час", t)
    if m and int(m.group(1)) <= 40:
        r.final_attestation_hours = int(m.group(1))
    if "стажировк" in t:
        r.internship = True
    if ("очно-заочн" in t or "дистанцион" in t) and "очно" in t:
        r.split_online_offline = True
    m = re.search(r"срок\s*(\d+|один|два|две|три|четыре)\s*недел", t)
    if m:
        r.weeks = _int(m.group(1))
    elif r.lesson_hours and r.lessons_per_week and hours:
        r.weeks = -(-hours // (r.lesson_hours * r.lessons_per_week))

    form = None
    if "очно-заочн" in t:
        form = "очно-заочная с применением ДОТ" if "дистанцион" in t else "очно-заочная"
    elif "заочн" in t:
        form = "заочная"
    elif "стажировк" in t:
        no_class = re.search(r"аудиторн\w*\s*(занят\w*\s*)?(нет|не\s*предусм|не\s*будет)|без\s*аудиторн", t)
        form = "стажировка (без аудиторных занятий)" if no_class else "стажировка"
    elif re.search(r"\bочн(о|ая|ой|ую|ое|ом|ые|ых)\b", t):
        form = "очная"
    elif re.search(r"дистанцион|\bдот\b|онлайн|удал[её]нн", t):
        form = "с применением дистанционных образовательных технологий"
    if form:
        src["form"] = "из запроса"

    fa = None
    m = re.search(r"(итогов\w*\s*аттестац[^.\n]*|(?:в\s*конце|по\s*итогам|в\s*завершени\w*)\s*[^.\n]*)(\.|\n|$)", text, re.I)
    if m:
        fa = m.group(1).strip()
        src["final_attestation"] = "из запроса"

    audience = None
    m = re.search(r"(?:для|слушатели\s*[—-]?)\s*([^,.]{5,120}?)(?:,|\.|\s+без\s|\s+котор)", text)
    if m:
        audience = m.group(1).strip()
        src["audience"] = "из запроса"
    entry = None
    m = re.search(r"\b(без\s+(?:опыта|знани|навык|подготовк)[^,.\n]{0,60}|с\s+нуля)", text, re.I)
    if m:
        entry = m.group(0).strip()
    else:   # «которые сейчас работают в …», «знают основы …», «умеют …», «уровень: …» — фраза из запроса как есть
        m = re.search(r"\b(?:котор\w+\s+(?:уже\s+|сейчас\s+)?)?(знают|умеют|владеют|работают\s+в|пишут\s+на|имеют\s+опыт|"
                      r"уровень[:\s])[^.\n]{3,120}", text, re.I)
        if m:
            entry = re.sub(r"^котор\w+\s+(?:уже\s+|сейчас\s+)?", "", m.group(0).strip(), flags=re.I)
    if entry:
        src["entry_level"] = "из запроса"

    title = None
    m = re.search(r"«([^»]{3,120})»", text)
    if m:
        title = m.group(1)

    # ответы методиста на наши же вопросы («Входной уровень: пишут на Python») — значение без подписи поля
    ans = {k.lower(): v.strip() for k, v in re.findall(
        r"^(Слушатели|Входной уровень|Форма обучения|Итоговая аттестация)\s*:\s*(.+?)\s*$", text, re.M | re.I) if v.strip()}
    audience = ans.get("слушатели", audience)
    entry = ans.get("входной уровень", entry)
    fa = ans.get("итоговая аттестация", fa)
    for k, f in (("слушатели", "audience"), ("входной уровень", "entry_level"), ("итоговая аттестация", "final_attestation")):
        if k in ans:
            src[f] = "ответ методиста"

    ptype = choose_template(text)
    if ptype:
        src["program_type"] = "по правилам"
    return ParsedRequest(program_type=ptype, title=title, hours=hours, audience=audience, entry_level=entry,
                         form=form, final_attestation=fa, hour_rules=r, source=src)
