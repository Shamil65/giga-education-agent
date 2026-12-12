"""Часы считает код, а не модель (шаг 7).

Модель даёт только относительный вес тем. Здесь:
  allocate()       — раскладка целых часов по темам и видам работы с учётом правил запроса;
  build_calendar() — календарный график из лимита часов в день / длительности занятия;
  validate()       — проверка программы: суммы, доля практики, стажировка, очные/ДОТ, покрытие РО, порядок по графу.

Значения по умолчанию (если в запросе правил нет) взяты из образцов АЦР и являются ПАРАМЕТРАМИ,
которые методист видит на шаге утверждения и может поменять.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .models import HourRules, Hours, Module, Program, ProgramType, Topic

# Профили по умолчанию: доли видов работы внутри темы (лекции / практика / СРС).
# Из образцов АЦР: интенсив 24 ч = 4 ЛК + 4 ПР + 10 СРС + 6 ИА; стажировка = только СРС + 2 ИА, ≤4 ч/день.
DEFAULT_PROFILES: dict[str, dict] = {
    "ОРП_очная":       {"lecture": 0.4, "practice": 0.6, "srs": 0.0, "max_per_day": 2, "final": 2},
    "ПК_очная":        {"lecture": 0.4, "practice": 0.6, "srs": 0.0, "max_per_day": 8, "final": 2},
    "ПК_очно-заочная": {"lecture": 0.25, "practice": 0.35, "srs": 0.4, "max_per_day": 8, "final": 2},
    "ПК_заочная":      {"lecture": 0.15, "practice": 0.15, "srs": 0.7, "max_per_day": 8, "final": 2},
    # «с применением ДОТ» / «дистанционно» без слова «заочная» — это занятия онлайн (вебинары, практика с преподавателем),
    # а не заочная форма: прогон 18.10 (Docker, 32 ч) давал ПР 3 ч из 32 по профилю заочной формы
    "ПК_ДОТ":          {"lecture": 0.3, "practice": 0.45, "srs": 0.25, "max_per_day": 4, "final": 2},
    "стажировка":      {"lecture": 0.0, "practice": 0.0, "srs": 1.0, "max_per_day": 4, "final": 2},
}


@dataclass
class Issue:
    level: str          # "ошибка" | "предупреждение"
    code: str           # машинный код проверки
    message: str        # для методиста
    where: str = ""

    def __str__(self) -> str:
        return f"[{self.level}] {self.code}: {self.message}" + (f" ({self.where})" if self.where else "")


# Методические рамки структуры часов (доли от учебных часов без итоговой аттестации). Одна таблица и для раскладки
# (allocate доводит до рамок), и для проверки (validate → «hours.structure»), и для отчёта самопроверки.
# Рамки — по образцам АЦР и профилям выше с запасом; явные правила запроса (доля практики) имеют приоритет.
NORMS: dict[str, dict] = {
    "ОРП_очная":       {"lecture": (0.1, 0.5), "practice": (0.5, 1.0), "srs": (0.0, 0.1)},
    "ПК_очная":        {"lecture": (0.15, 0.5), "practice": (0.4, 0.85), "srs": (0.0, 0.2)},
    "ПК_очно-заочная": {"lecture": (0.1, 0.4), "practice": (0.25, 0.8), "srs": (0.1, 0.5)},
    "ПК_ДОТ":          {"lecture": (0.1, 0.45), "practice": (0.3, 0.8), "srs": (0.0, 0.4)},
    "ПК_заочная":      {"lecture": (0.05, 0.3), "practice": (0.1, 0.6), "srs": (0.3, 0.85)},
}
TOPIC_MIN = {"lecture": 3, "practice": 2}   # тема от 3 ч — с лекцией (если лекции по форме есть), от 2 ч — с практикой


def bounds(name: str, rules: HourRules, study: int, total: int) -> dict[str, tuple[float, float]]:
    """Рамки в часах. Явная доля практики из запроса главнее рамок формы: практика ≥ ⌈доля × объём⌉ (как в validate),
    а нижние рамки лекций и СРС ужимаются, чтобы оставить ей место."""
    b = {k: (lo * study, hi * study) for k, (lo, hi) in NORMS[name].items()}
    share = rules.practice_min_share
    if share:
        need = math.ceil(share * total)
        b["practice"] = (max(b["practice"][0], need), max(b["practice"][1], need + 0.1 * study))
        room = max(0.0, study - need)
        b["lecture"] = (min(b["lecture"][0], room / 2), b["lecture"][1])
        b["srs"] = (0.0, b["srs"][1])
    return b


def structure_issues(topics: list, name: str, rules: HourRules) -> list[Issue]:
    """Перекосы структуры: доли ЛК/ПР/СРС вне рамок формы, темы без лекции или практики."""
    if name == "стажировка" or name not in NORMS:
        return []
    study = sum(t.hours.total for t in topics)
    if not study:
        return []
    tot = {"lecture": sum(t.hours.lecture for t in topics), "practice": sum(t.hours.practice + t.hours.lab for t in topics),
           "srs": sum(t.hours.srs for t in topics)}
    ru = {"lecture": "лекций", "practice": "практики", "srs": "самостоятельной работы"}
    out = []
    total = rules.total or study
    for k, (lo, hi) in bounds(name, rules, study, total).items():
        if tot[k] < math.floor(lo) or tot[k] > math.ceil(hi):
            out.append(Issue("предупреждение", "hours.structure",
                             f"{ru[k]} {tot[k]} ч из {study}, для формы «{name}» ожидается {math.floor(lo)}–{math.ceil(hi)} ч"))
    room = study - math.ceil((rules.practice_min_share or 0) * total)
    if NORMS[name]["lecture"][0] > 0 and room >= len(topics):    # при высокой доле практики лекции есть не у всех тем
        no = [t.id for t in topics if t.hours.total >= TOPIC_MIN["lecture"] and not t.hours.lecture]
        if no:
            out.append(Issue("предупреждение", "hours.topic_no_lecture", "темы без лекции: " + ", ".join(no)))
    no = [t.id for t in topics if t.hours.total >= TOPIC_MIN["practice"] and not (t.hours.practice + t.hours.lab)]
    if no:
        out.append(Issue("предупреждение", "hours.topic_no_practice", "темы без практики: " + ", ".join(no)))
    return out


def _balance(topics: list, name: str, rules: HourRules) -> None:
    """Довести раскладку до рамок NORMS по одному часу, не трогая суммы тем: сначала минимумы в каждой теме
    (лекция, практика), затем доли по программе. Часы переносятся только внутри темы."""
    if name not in NORMS:
        return
    has_lk = NORMS[name]["lecture"][0] > 0

    def take(t, frm: tuple[str, ...], keep: dict) -> str | None:
        for f in frm:
            if getattr(t.hours, f) > keep.get(f, 0):
                setattr(t.hours, f, getattr(t.hours, f) - 1)
                return f
        return None
    for t in topics:                                       # минимумы в каждой теме
        if t.hours.total >= TOPIC_MIN["practice"] and not (t.hours.practice + t.hours.lab):
            if take(t, ("srs", "lecture"), {"lecture": 1}):
                t.hours.practice += 1
        if has_lk and t.hours.total >= TOPIC_MIN["lecture"] and not t.hours.lecture:
            if take(t, ("srs", "practice"), {"practice": 1}):
                t.hours.lecture += 1
    study = sum(t.hours.total for t in topics)
    bd = bounds(name, rules, study, rules.total or study)
    lo = {k: math.floor(v[0]) for k, v in bd.items()}
    hi = {k: math.ceil(v[1]) for k, v in bd.items()}
    if rules.practice_min_share:
        lo["practice"] = math.ceil(bd["practice"][0])
    get = {"lecture": lambda t: t.hours.lecture, "practice": lambda t: t.hours.practice, "srs": lambda t: t.hours.srs}
    for _ in range(study * 2):                             # каждая итерация переносит 1 ч; конечно
        tot = {k: sum(get[k](t) for t in topics) for k in get}
        low = [k for k in ("practice", "lecture", "srs") if tot[k] < lo[k]]
        high = [k for k in ("srs", "lecture", "practice") if tot[k] > hi[k]]
        if not low and not high:
            break
        dst = low[0] if low else next((k for k in ("practice", "lecture", "srs") if k not in high and tot[k] + 1 <= hi[k]), None)
        if dst is None:
            break
        srcs = high or [k for k in ("srs", "lecture", "practice") if k != dst and tot[k] - 1 >= lo[k]]
        moved = False
        for src in srcs:
            keep = 1 if (src == "lecture" and has_lk) or src == "practice" else 0
            cand = [t for t in topics if get[src](t) > keep]
            if cand:
                t = max(cand, key=get[src])
                setattr(t.hours, src, get[src](t) - 1)
                setattr(t.hours, dst, get[dst](t) + 1)
                moved = True
                break
        if not moved and dst == "practice" and rules.practice_min_share:
            # явная доля практики главнее «лекции в каждой теме»: снимаем и последний час лекции
            cand = [t for t in topics if t.hours.lecture > 0] or [t for t in topics if t.hours.srs > 0]
            if cand:
                t = cand[0]
                src = "lecture" if t.hours.lecture else "srs"
                setattr(t.hours, src, get[src](t) - 1)
                t.hours.practice += 1
                moved = True
        if not moved:
            break


def profile_name(program_type: ProgramType, form: str | None, rules: HourRules) -> str:
    if rules.internship:
        return "стажировка"
    f = (form or "").lower()
    if program_type == ProgramType.ORP:
        return "ОРП_очная"
    if "заоч" in f and "очно" in f:
        return "ПК_очно-заочная"
    if "заоч" in f:
        return "ПК_заочная"
    if "дистан" in f or "онлайн" in f or "дот" in f.split():
        return "ПК_ДОТ"
    return "ПК_очная"


def split_integer(total: int, weights: list[float], minimum: int = 0) -> list[int]:
    """Целые части, сумма ровно total, пропорционально весам (метод наибольших остатков)."""
    n = len(weights)
    if n == 0:
        return []
    if total < minimum * n:
        raise ValueError(f"нельзя разложить {total} ч на {n} частей по ≥{minimum} ч")
    rest = total - minimum * n
    s = sum(weights) or 1.0
    exact = [rest * w / s for w in weights]
    base = [math.floor(x) for x in exact]
    left = rest - sum(base)
    order = sorted(range(n), key=lambda i: (-(exact[i] - base[i]), i))
    for i in order[:left]:
        base[i] += 1
    return [b + minimum for b in base]


def allocate(modules: list[Module], total: int, program_type: ProgramType, form: str | None = None,
             rules: HourRules | None = None, profile: dict | None = None) -> tuple[list[Module], Hours, dict]:
    """Разложить total часов: итоговая аттестация + темы (по весам) + виды работы внутри тем.

    Возвращает (модули с часами, часы итоговой аттестации, использованный профиль).
    """
    rules = rules or HourRules()
    name = profile_name(program_type, form, rules)
    prof = dict(DEFAULT_PROFILES[name], **(profile or {}))
    prof["name"] = name

    final_h = rules.final_attestation_hours if rules.final_attestation_hours is not None else prof["final"]
    study = total - final_h
    topics: list[Topic] = [t for m in modules for t in m.topics]
    if not topics:
        raise ValueError("нет тем для раскладки")
    per_topic = split_integer(study, [t.weight for t in topics], minimum=1)

    p_share = prof["practice"]
    if rules.practice_min_share is not None and not rules.internship:
        p_share = max(p_share, rules.practice_min_share)
        # практика добирается сначала за счёт СРС, потом лекций: «практика ≥ половины» при очно-заочной форме
        # иначе съедала все лекции (прогон 18.10: 48 ч PostgreSQL — ЛК 0, ПР 26, СРС 20)
        rest = max(0.0, 1.0 - p_share)
        prof["lecture"] = min(prof["lecture"], rest)
        prof["srs"] = max(0.0, rest - prof["lecture"])
        prof["practice"] = p_share
    shares = [prof["lecture"], prof["practice"], prof["srs"]]

    for t, h in zip(topics, per_topic):
        lk, pr, srs = split_integer(h, shares) if sum(shares) > 0 else (0, 0, h)
        t.hours = Hours(lecture=lk, practice=pr, srs=srs)

    # гарантировать минимальную долю практики по программе в целом: переносим часы ЛК → ПР
    if rules.practice_min_share and not rules.internship:
        need = math.ceil(rules.practice_min_share * total)
        have = sum(t.hours.practice + t.hours.lab for t in topics)
        # сначала из СРС (по одному часу с самых «самостоятельных» тем), потом из лекций — чтобы у тем оставались лекции
        for field in ("srs", "lecture"):
            while have < need:
                cand = [t for t in topics if getattr(t.hours, field) > (0 if field == "srs" else 1)] or \
                       [t for t in topics if getattr(t.hours, field) > 0]
                if not cand:
                    break
                t = max(cand, key=lambda t: getattr(t.hours, field))
                setattr(t.hours, field, getattr(t.hours, field) - 1)
                t.hours.practice += 1
                have += 1

    if not rules.internship:
        _balance(topics, name, rules)
    # дистанционная часть: СРС и (для очно-заочной) часть лекций идут с ДОТ
    if rules.split_online_offline:
        for t in topics:
            t.online_hours = t.hours.srs
    final = Hours(control=final_h)
    return modules, final, prof


def spread_cap(total: int, cap: int, rules: HourRules, per_week: int) -> int:
    """Если в запросе задан срок в неделях («срок 4 недели»), а лимит часов в день и длительность занятия — нет,
    нагрузка распределяется на весь срок: часов в день = ⌈объём / (недели × учебных дней)⌉, но не больше лимита профиля.
    Иначе 72 ч по 8 ч/день укладывались в 2 недели вместо запрошенных 4 (прогон 18.10, Q3)."""
    if rules.weeks and not rules.lesson_hours and not rules.max_hours_per_day and total:
        return max(1, min(cap, math.ceil(total / (rules.weeks * per_week))))
    return cap


@dataclass
class Session:
    n: int
    week: int
    day: int
    hours: int
    items: list[str] = field(default_factory=list)   # «1.2 ПР 2 ч»


def build_calendar(program: Program, max_per_day: int, lesson_hours: int | None = None,
                   days_per_week: int = 5) -> list[Session]:
    """Последовательно раскладывает часы тем (в порядке плана) по занятиям/дням не больше лимита.
    Итоговая аттестация — последним занятием. Для стажировки дни идут по рабочим дням."""
    cap = lesson_hours or max_per_day
    queue: list[tuple[str, int]] = []
    for m in program.modules:
        for t in m.topics:
            for kind, label in (("lecture", "ЛК"), ("practice", "ПР"), ("lab", "ЛБ"), ("srs", "СРС"), ("control", "контроль")):
                v = getattr(t.hours, kind)
                if v:
                    queue.append((f"{t.id} {label}", v))
    if program.final_attestation.total:
        queue.append(("Итоговая аттестация", program.final_attestation.total))

    sessions: list[Session] = []
    cur: Session | None = None
    for label, hours in queue:
        while hours > 0:
            if cur is None or cur.hours >= cap or (label == "Итоговая аттестация" and cur.hours and cur.items[-1] != label):
                n = len(sessions) + 1
                cur = Session(n=n, week=(n - 1) // days_per_week + 1, day=(n - 1) % days_per_week + 1, hours=0)
                sessions.append(cur)
            take = min(hours, cap - cur.hours)
            cur.hours += take
            cur.items.append(f"{label} {take} ч")
            hours -= take
    return sessions


def validate(program: Program, rules: HourRules | None = None, max_per_day: int | None = None,
             sessions: list[Session] | None = None, days_per_week: int | None = None) -> list[Issue]:
    rules = rules or program.request.hour_rules
    issues: list[Issue] = []
    total = program.hours.total
    want = rules.total or program.request.hours

    # 1. общий объём
    if want and total != want:
        issues.append(Issue("ошибка", "hours.total", f"сумма часов {total} ≠ запрошенным {want}"))
    if rules.final_attestation_hours is not None and program.final_attestation.total != rules.final_attestation_hours:
        issues.append(Issue("ошибка", "hours.final",
                            f"итоговая аттестация {program.final_attestation.total} ч, в запросе {rules.final_attestation_hours} ч"))
    # 2. пустые темы и модули
    for m in program.modules:
        if m.hours.total == 0:
            issues.append(Issue("ошибка", "hours.empty_module", "в модуле 0 часов", m.id))
        for t in m.topics:
            if t.hours.total == 0:
                issues.append(Issue("ошибка", "hours.empty_topic", "в теме 0 часов", t.id))
            if t.online_hours > t.hours.total:
                issues.append(Issue("ошибка", "hours.online", "дистанционных часов больше, чем часов темы", t.id))
    # 3. доля практики
    if rules.practice_min_share:
        pr = program.hours.practice + program.hours.lab
        need = math.ceil(rules.practice_min_share * (want or total))
        if pr < need:
            issues.append(Issue("ошибка", "hours.practice_share", f"практики {pr} ч, требуется не меньше {need} ч"))
    # 4. стажировка: контактной работы нет
    if rules.internship:
        for m in program.modules:
            for t in m.topics:
                if t.hours.contact:
                    issues.append(Issue("ошибка", "hours.internship_contact",
                                        f"в стажировке ЛК/ПР/ЛБ должны быть 0, а здесь {t.hours.contact} ч", t.id))
    # 5. очные / дистанционные
    if rules.split_online_offline:
        online = sum(t.online_hours for m in program.modules for t in m.topics)
        if online == 0:
            issues.append(Issue("ошибка", "hours.online_split", "очные и дистанционные часы не разделены"))
    # 6. календарь
    if sessions is not None:
        cap = rules.lesson_hours or max_per_day or rules.max_hours_per_day
        if cap:
            for s in sessions:
                if s.hours > cap:
                    issues.append(Issue("ошибка", "calendar.day_limit", f"в занятии {s.n} {s.hours} ч > {cap}"))
        if rules.weeks:
            per_week = rules.lessons_per_week or days_per_week or 5
            weeks = math.ceil(len(sessions) / per_week)
            if weeks > rules.weeks:
                issues.append(Issue("ошибка", "calendar.weeks", f"график занимает {weeks} нед. > {rules.weeks}"))
            elif weeks < rules.weeks - 1:
                issues.append(Issue("предупреждение", "calendar.too_short",
                                    f"график занимает {weeks} нед., а в запросе срок {rules.weeks} нед."))
    # 7. покрытие результатов обучения
    used = {o for m in program.modules for t in m.topics for o in t.outcomes}
    for o in program.outcomes:
        if o.id not in used:
            issues.append(Issue("ошибка", "coverage.topic", "результат обучения не покрыт ни одной темой", o.id))
        if program.assessments:
            n = sum(1 for a in program.assessments if o.id in a.outcomes)
            if n < 2:
                issues.append(Issue("предупреждение", "coverage.assessment",
                                    f"результат проверяется {n} оценочным(и) средством(ами), нужно ≥2", o.id))
    known = {o.id for o in program.outcomes}
    for oid in sorted(used - known):
        issues.append(Issue("ошибка", "coverage.unknown", "тема ссылается на несуществующий результат обучения", oid))
    # 7б. структура часов по форме обучения (рамки NORMS)
    issues += structure_issues([t for m in program.modules for t in m.topics],
                               profile_name(program.program_type, program.request.form, rules), rules)
    # 8. порядок тем по графу знаний
    if program.graph:
        from .graph import order_violations
        issues += order_violations(program)
    # 9. реквизиты
    if program.order_number or program.order_date or program.signatures:
        issues.append(Issue("ошибка", "requisites", "реквизиты приказа и подписи должны остаться пустыми"))
    return issues
