"""Выгрузка программы в .docx по шаблону АЦР (шаг 12).

Структура документа берётся из data/curated/templates_acr.json — схемы двух образцов АЦР (ПК и ОРП): разделы идут
в том же порядке и с теми же номерами. Каждый раздел заполняет функция-«заполнитель» по данным каркаса:
часы, календарь, РО, ТФ и приказы ПС — только из проверенных кодом данных и базы, без генерации текста моделью.

Разделы, данных для которых ещё нет (оценочные материалы, литература — шаги «Содержание» и «Источники»), не
остаются молча пустыми: в документе стоит пометка, а в отчёте полноты (возвращается и пишется в JSON) — список.
Реквизиты приказа, ФИО преподавателей и подписи — всегда поля для заполнения человеком.
В конце — «Лист проверки» для методиста: допущения агента, автоподтверждения, замечания самопроверки.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Cm, Pt

from . import norms

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "data" / "curated" / "templates_acr.json"

ORG = "Наименование образовательной организации"
ORG_REQ = "ОГРН __________  ИНН/КПП __________"
ORG_ADDR = "Адрес: ___________________________________"
APPROVAL = "УТВЕРЖДЕНО\nПриказом № ____-ОБР от «___» __________ 20__ г."
PENDING = {"content": "Содержание комплекта", "sources": "Проверка источников"}

KINDS = (("lecture", "ЛК"), ("practice", "ПР"), ("lab", "ЛБ"), ("srs", "СРС"))


# ---------------------------------------------------------------- данные

class Ctx:
    def __init__(self, res: dict):
        self.res = res
        self.p = res["program"]
        self.req = self.p.get("request") or {}
        self.type = self.p["program_type"]
        self.modules = self.p["modules"]
        self.outcomes = self.p["outcomes"]
        self.cal = res.get("calendar") or []
        self.tf = {f"{t['ps_code']} {t['tf_code']}": t for t in res.get("tf_info") or []}
        self.ps = res.get("ps_info") or []
        self.labels = {n["id"]: n["label"] for n in (self.p.get("graph") or {}).get("nodes", [])}
        self.form = self.req.get("form") or ""
        self.internship = bool((self.req.get("hour_rules") or {}).get("internship"))
        self.norms = norms.program_norms(self.type, self.form)
        self.content = res.get("content") or {}
        self.extras = self.content.get("extras") or {}

    def h(self, topics) -> dict:
        s = {k: 0 for k, _ in KINDS}
        for t in topics:
            for k, _ in KINDS:
                s[k] += t["hours"][k]
        s["total"] = sum(s.values())
        return s

    def all_topics(self):
        return [t for m in self.modules for t in m["topics"]]

    @property
    def total(self) -> int:
        return self.res.get("hours_total") or 0

    @property
    def final_h(self) -> int:
        return self.p["final_attestation"]["control"]

    def weeks_days(self) -> tuple[int, int, int]:
        days = len(self.cal)
        weeks = max((s["week"] for s in self.cal), default=0)
        per_day = max((s["hours"] for s in self.cal), default=0)
        return weeks, days, per_day

    def level(self) -> str:
        e = (self.req.get("entry_level") or "").lower()
        return "стартовый" if any(k in e for k in ("без опыта", "нул", "с нуля", "не умеют", "начина")) else "базовый"


def _nodes(ctx: Ctx, t: dict) -> str:
    return "; ".join(ctx.labels.get(n, n) for n in t.get("graph_nodes", [])) or t["title"]


# ---------------------------------------------------------------- оформление

def _para(doc, text: str = "", bold=False, italic=False, align=None, size=None, style=None):
    p = doc.add_paragraph(style=style)
    for i, line in enumerate(text.split("\n")):
        r = p.add_run(line)
        r.bold, r.italic = bold, italic
        if size:
            r.font.size = Pt(size)
        if i < len(text.split("\n")) - 1:
            r.add_break()
    if align:
        p.alignment = align
    return p


def _list(doc, items: list[str]):
    for it in items:
        doc.add_paragraph(it, style="List Bullet")


def _table(doc, header: list[str], rows: list[list], bold_rows: set[int] = frozenset(), wide: int | None = None):
    """wide — номер «текстового» столбца (название раздела/содержание): он получает основную ширину страницы."""
    t = doc.add_table(rows=1, cols=len(header))
    t.style = "Table Grid"
    t.autofit = False
    for i, h in enumerate(header):
        c = t.rows[0].cells[i]
        c.text = ""
        c.paragraphs[0].add_run(str(h)).bold = True
    for ri, row in enumerate(rows):
        cells = t.add_row().cells
        for i, v in enumerate(row):
            cells[i].text = ""
            run = cells[i].paragraphs[0].add_run("" if v is None else str(v))
            run.bold = ri in bold_rows
    if wide is not None:
        n, page = len(header), 17.0
        narrow = 1.4 if n > 4 else 3.0
        widths = [narrow] * n
        if n >= 7 and wide != n - 1:          # «Форма аттестации/контроля» — текст, ему нужна ширина
            widths[-1] = 2.8
        widths[wide] = max(4.0, page - sum(w for i, w in enumerate(widths) if i != wide))
        for i, col in enumerate(t.columns):
            col.width = Cm(widths[i])
        for row in t.rows:
            for i, c in enumerate(row.cells):
                c.width = Cm(widths[i])
    for row in t.rows:
        for c in row.cells:
            for p in c.paragraphs:
                for r in p.runs:
                    r.font.size = Pt(10)
    return t


def _pending(doc, step: str):
    _para(doc, f"⟨Раздел будет заполнен на шаге «{PENDING[step]}» после утверждения каркаса методистом.⟩", italic=True)


# ---------------------------------------------------------------- общие заполнители

def title_page(doc, ctx: Ctx):
    _para(doc, ORG, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
    _para(doc, ORG_REQ + "\n" + ORG_ADDR, align=WD_ALIGN_PARAGRAPH.CENTER, size=9)
    _para(doc, "")
    _para(doc, APPROVAL, align=WD_ALIGN_PARAGRAPH.RIGHT)
    _para(doc, "")
    kind = ("ДОПОЛНИТЕЛЬНАЯ ПРОФЕССИОНАЛЬНАЯ ПРОГРАММА ПОВЫШЕНИЯ КВАЛИФИКАЦИИ" + (" В ФОРМЕ СТАЖИРОВКИ" if ctx.internship else "")
            if ctx.type == "ПК" else "ДОПОЛНИТЕЛЬНАЯ ОБЩЕОБРАЗОВАТЕЛЬНАЯ ОБЩЕРАЗВИВАЮЩАЯ ПРОГРАММА")
    _para(doc, kind, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
    _para(doc, f"«{ctx.p['title']}»", bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, size=14)
    _para(doc, f"Объём: {ctx.total} ак. ч", align=WD_ALIGN_PARAGRAPH.CENTER)
    _para(doc, "")
    _para(doc, "Магас\n20__", align=WD_ALIGN_PARAGRAPH.CENTER)
    doc.add_page_break()


def calendar_text(ctx: Ctx) -> str:
    w, d, per = ctx.weeks_days()
    unit = "дней стажировки" if ctx.internship else "занятий"
    return (f"Срок обучения — {w} нед. ({d} {unit}). Режим: не более {per} ак. ч в день. "
            f"Итоговая аттестация — в последний день обучения ({ctx.final_h} ак. ч).")


def calendar_table(doc, ctx: Ctx):
    rows = [[s["n"], s["week"], s["day"], s["hours"], "; ".join(s["items"])] for s in ctx.cal]
    _table(doc, ["№", "Неделя", "День недели", "Часы", "Темы и виды работы"], rows, wide=4)


def final_form(ctx: Ctx) -> str:
    return (ctx.p.get("final_attestation_form") or ctx.req.get("final_attestation") or "итоговая аттестация").strip().rstrip(".")


# ---------------------------------------------------------------- ПК

def pk_filler(sid: str):
    return {
        "1.1": pk_annotation, "1.2": pk_goal, "1.3": pk_competency_map, "1.4": pk_basis, "1.5": pk_competences,
        "1.6": pk_listeners, "1.7": lambda d, c: _para(d, c.form or "очная"), "1.8": pk_volume,
        "1.9": lambda d, c: _para(d, "Удостоверение о повышении квалификации установленного образца."),
        "2.1": pk_curriculum, "2.2": pk_thematic, "2.3": lambda d, c: (_para(d, calendar_text(c)), calendar_table(d, c)),
        "2.4": pk_work_program, "2.5.1": pk_forms, "2.5.2": assessments, "2.5.3": satisfaction,
        "3.1": material, "3.2.1": lambda d, c: _list(d, [n["citation"] for n in c.norms]),
        "3.2.2": books_main, "3.2.3": books_extra, "3.2.4": internet, "3.2.5": software,
        "3.3": organisation, "3.4": staff_text, "A1": current_control_examples, "A2": final_materials,
    }.get(sid)


def _lower1(s: str) -> str:
    return s[:1].lower() + s[1:] if s and not s[:2].isupper() else s


def _sent(s: str | None) -> str:
    s = (s or "").strip()
    return s if not s or s[-1] in ".!?…" else s + "."


def pk_annotation(doc, ctx: Ctx):
    mods = ", ".join(f"«{m['title']}»" for m in ctx.modules)
    _para(doc, f"Программа «{ctx.p['title']}» предназначена для слушателей категории: {ctx.req.get('audience') or '—'}. "
               f"{_sent(ctx.p.get('goal'))} Объём программы — {ctx.total} ак. ч, форма обучения — {ctx.form or 'очная'}. "
               f"Программа включает разделы: {mods}. Итоговая аттестация — {_lower1(final_form(ctx))}.")


def pk_goal(doc, ctx: Ctx):
    _para(doc, ctx.p.get("goal") or "")
    _para(doc, "Задачи программы:")
    tasks = ctx.p.get("tasks") or [f"сформировать результаты обучения раздела «{m['title']}»" for m in ctx.modules]
    _list(doc, tasks)


def _o_text(o: dict) -> str:
    return f"{o['id']}. {o['text']}"


def pk_competency_map(doc, ctx: Ctx):
    groups: dict[str, list[dict]] = {}
    for o in ctx.outcomes:
        groups.setdefault(o["tf_codes"][0] if o["tf_codes"] else "", []).append(o)
    rows = []
    for code, outs in groups.items():
        info = ctx.tf.get(code, {})
        rows.append([info.get("otf_name") or ("—" if code else "ТФ не определена — укажите"),
                     f"{code} {info.get('tf_name', '')}".strip() if code else "—",
                     "\n".join(_o_text(o) for o in outs if o["kind"] == "навык") or "—",
                     "\n".join(_o_text(o) for o in outs if o["kind"] == "умение") or "—",
                     "\n".join(_o_text(o) for o in outs if o["kind"] == "знание") or "—"])
    _table(doc, ["Виды деятельности", "Профессиональные компетенции", "Практический опыт", "Умения", "Знания"], rows)


def pk_basis(doc, ctx: Ctx):
    items = [n["citation"] for n in ctx.norms]
    for ps in ctx.ps:
        if ps.get("name"):
            items.append(f"Профессиональный стандарт {ps['code']} «{ps['name']}», утверждённый приказом Минтруда России "
                         f"от {ps.get('order_date') or '__.__.____'} № {ps.get('order_number') or '____'}.")
        else:
            items.append(f"Профессиональный стандарт {ps['code']} (реквизиты приказа — уточнить по реестру).")
    _list(doc, items)


def pk_competences(doc, ctx: Ctx):
    _list(doc, [f"{c} {t.get('tf_name', '')}".strip() for c, t in ctx.tf.items()] or ["ТФ не определены — укажите профстандарт"])


def _audience(req: dict, who: str) -> str:
    """Аудитория из запроса взята после «для …» (родительный падеж: «для школьников 8 и 9 классов») — так и пишем;
    из ответа методиста — именительный («бэкенд-разработчики») — как категорию."""
    a = (req.get("audience") or "").strip()
    if not a:
        return f"Категория {who}: —"
    if (req.get("_source") or {}).get("audience") == "из запроса":
        return f"Программа предназначена для {a}"
    return f"Категория {who}: {a}"


def pk_listeners(doc, ctx: Ctx):
    _para(doc, "К освоению программы допускаются лица, имеющие среднее профессиональное и (или) высшее образование, а также "
               "лица, получающие среднее профессиональное и (или) высшее образование (ч. 3 ст. 76 Федерального закона "
               "от 29.12.2012 № 273-ФЗ «Об образовании в Российской Федерации»).")
    _para(doc, f"{_audience(ctx.req, 'слушателей')}. Входной уровень: {ctx.req.get('entry_level') or '—'}.")


def pk_volume(doc, ctx: Ctx):
    h = ctx.h(ctx.all_topics())
    contact = h["lecture"] + h["practice"] + h["lab"]
    online = sum(t.get("online_hours", 0) for t in ctx.all_topics())
    w, d, per = ctx.weeks_days()
    txt = (f"Общий объём программы — {ctx.total} ак. ч, из них контактная работа — {contact} ак. ч "
           f"(лекции — {h['lecture']}, практические занятия — {h['practice']}, лабораторные — {h['lab']}), "
           f"самостоятельная работа — {h['srs']} ак. ч, итоговая аттестация — {ctx.final_h} ак. ч.")
    if online:
        txt += f" С применением дистанционных образовательных технологий — {online} ак. ч, очно — {ctx.total - online} ак. ч."
    _para(doc, txt + f" Срок обучения — {w} нед., не более {per} ак. ч в день.")


def _module_form(m: dict) -> str:
    forms = [t.get("control_form") for t in m["topics"] if t.get("control_form")]
    return forms[-1] if forms else "текущий контроль"


def pk_curriculum(doc, ctx: Ctx):
    rows = []
    for m in ctx.modules:
        h = ctx.h(m["topics"])
        rows.append([m["id"], m["title"], h["total"], h["lecture"], h["practice"], h["lab"], h["srs"], _module_form(m)])
    rows.append(["", "Итоговая аттестация", ctx.final_h, 0, 0, 0, 0, final_form(ctx)])
    h = ctx.h(ctx.all_topics())
    rows.append(["", "Итого (час.)", h["total"] + ctx.final_h, h["lecture"], h["practice"], h["lab"], h["srs"], ""])
    _table(doc, ["№ п/п", "Наименование разделов программы", "Трудоёмкость, всего (час.)", "ЛК", "ПР", "ЛБ", "СРС (час.)",
                 "Форма аттестации"], rows, bold_rows={len(rows) - 1}, wide=1)


def pk_thematic(doc, ctx: Ctx):
    rows, bold = [], set()
    for m in ctx.modules:
        h = ctx.h(m["topics"])
        bold.add(len(rows))
        rows.append([m["id"], m["title"], h["total"], h["lecture"], h["practice"], h["lab"], h["srs"], _module_form(m)])
        for t in m["topics"]:
            th = t["hours"]
            rows.append([t["id"], t["title"], sum(th[k] for k, _ in KINDS), th["lecture"], th["practice"], th["lab"],
                         th["srs"], t.get("control_form") or ""])
    rows.append(["", "Итоговая аттестация", ctx.final_h, 0, 0, 0, 0, final_form(ctx)])
    h = ctx.h(ctx.all_topics())
    bold.add(len(rows))
    rows.append(["", "Итого (час.)", h["total"] + ctx.final_h, h["lecture"], h["practice"], h["lab"], h["srs"], ""])
    _table(doc, ["№ п/п", "Наименование разделов, тем программы", "Трудоёмкость, всего (час.)", "ЛК", "ПР", "ЛБ",
                 "СРС (час.)", "Форма контроля"], rows, bold_rows=bold, wide=1)


WORK = {"lecture": "Лекция", "practice": "Практическое занятие", "lab": "Лабораторная работа", "srs": "Самостоятельная работа"}


def pk_work_program(doc, ctx: Ctx):
    rows, bold = [], set()
    for m in ctx.modules:
        bold.add(len(rows))
        rows.append([f"Раздел {m['id']}. {m['title']}", "", ctx.h(m["topics"])["total"]])
        for t in m["topics"]:
            rows.append([f"Тема {t['id']}. {t['title']}", f"Рассматриваемые вопросы: {_nodes(ctx, t)}.",
                         sum(t["hours"][k] for k, _ in KINDS)])
            for k, _ in KINDS:
                if t["hours"][k]:
                    rows.append(["", f"{WORK[k]}: {_nodes(ctx, t)}.", t["hours"][k]])
    rows.append(["Итоговая аттестация", final_form(ctx), ctx.final_h])
    _table(doc, ["Наименование компонентов программы", "Содержание учебного материала и формы организации деятельности "
                 "обучающихся", "Всего (час.)"], rows, bold_rows=bold, wide=1)


def pk_forms(doc, ctx: Ctx):
    cur = sorted({t.get("control_form") for t in ctx.all_topics() if t.get("control_form")})
    _para(doc, "Текущий контроль: " + (", ".join(cur) if cur else "проводится по каждому разделу по результатам практических "
                                                                       "заданий") + ".")
    _para(doc, "Промежуточная аттестация не предусмотрена.")
    _para(doc, f"Итоговая аттестация: {final_form(ctx)} ({ctx.final_h} ак. ч).")


def assessments(doc, ctx: Ctx):
    """Матрица «РО → оценочные средства» (каждый РО ≥ 2) + состав банка. Полный банк с ключами — kit.docx и tests.gift."""
    items = ctx.p.get("assessments") or []
    if not items:
        return False
    tests = sum(1 for a in items if a["kind"] == "тест")
    tasks = sum(1 for a in items if a["kind"] == "задание")
    _para(doc, f"Оценочные материалы включают {tasks} практических заданий с критериями оценки и {tests} тестовых "
               "вопросов с ключами. Каждый результат обучения проверяется не менее чем двумя оценочными средствами. "
               "Полный банк — в комплекте материалов (kit.docx); тесты — в формате GIFT для загрузки в LMS (tests.gift).")
    ft = ctx.content.get("final_test") or []
    if ft:
        _para(doc, f"Итоговый тест — {len(ft)} вопросов с ключами ({', '.join(ft)}), каждый привязан к результату обучения; "
                   "в tests.gift — отдельной категорией «Итоговый тест».")
    rows = []
    for o in ctx.outcomes:
        ids = [a["id"] for a in items if o["id"] in a["outcomes"]]
        rows.append([o["id"], o["text"], ", ".join(ids) or "—", len(ids)])
    _table(doc, ["РО", "Результат обучения", "Оценочные средства", "Кол-во"], rows, wide=1)


def _tasks_by_module(ctx: Ctx) -> list[tuple[dict, dict]]:
    out = []
    for m in ctx.content.get("modules", []):
        for t in m["topics"]:
            if t.get("seminar"):
                out.append((m, t))
                break
    return out


def current_control_examples(doc, ctx: Ctx):
    pairs = _tasks_by_module(ctx)
    if not pairs:
        return False
    for m, t in pairs:
        sem = t["seminar"]
        _para(doc, f"Раздел {m['module_id']}, тема {t['topic_id']}. {sem['title']}", bold=True)
        _para(doc, sem["text"])
        _para(doc, f"Проверяемые результаты: {', '.join(sem['outcomes'])}. Критерии оценки:")
        _list(doc, sem["criteria"])


def final_materials(doc, ctx: Ctx):
    f = ctx.extras.get("final") or {}
    if not (f.get("requirements") or f.get("criteria") or f.get("example")):
        return False
    _para(doc, f"Форма итоговой аттестации: {final_form(ctx)} ({ctx.final_h} ак. ч).")
    if f.get("requirements"):
        _para(doc, "Требования к итоговой работе:", bold=True)
        _list(doc, f["requirements"])
    if f.get("example"):
        _para(doc, "Пример задания:", bold=True)
        _para(doc, f["example"])
    if f.get("criteria"):
        _para(doc, "Критерии оценки:", bold=True)
        _table(doc, ["Критерий", "Баллы"], [[c["name"], c["points"]] for c in f["criteria"]] +
               [["Итого", sum(c["points"] for c in f["criteria"])]], wide=0)
    if f.get("procedure"):
        _para(doc, "Процедура проведения:", bold=True)
        _para(doc, f["procedure"])


def _book(b: dict) -> str:
    if b.get("ref"):                                   # запись каталога РГБ: описание из каталога, ссылка на запись
        return f"{b['ref']} — URL: {b['url']} [подтверждено: каталог РГБ]"
    s = ", ".join(x for x in (b.get("author"), f"«{b['title']}»", b.get("publisher"), b.get("year")) if x)
    if b.get("status") == "подтверждено":
        return f"{s}. [подтверждено: {b['url']}]"
    return f"{s}. [⚠ не подтверждено — проверьте наличие издания]"


def books_main(doc, ctx: Ctx):
    b = ctx.extras.get("books_main")
    if not b:
        return False
    _list(doc, [_book(x) for x in b])


def books_extra(doc, ctx: Ctx):
    b = ctx.extras.get("books_extra")
    if not b and ctx.extras:
        _para(doc, "Дополнительно — официальная документация и ресурсы из раздела «Интернет-ресурсы».")
        return
    if not b:
        return False
    _list(doc, [_book(x) for x in b])


def internet(doc, ctx: Ctx):
    items = ctx.content.get("internet")
    if not items:
        return False
    _list(doc, [f"{x['title']}. — URL: {x['url']} " + (f"[официальный сайт из справочника источников, адрес проверен {x.get('checked', '')}]"
                if x.get("source") == "справочник" else "[подтверждено поиском по доверенным источникам]") for x in items])


def software(doc, ctx: Ctx):
    soft = ctx.extras.get("software")
    if not soft:
        return False
    _list(doc, soft)


def methodical(doc, ctx: Ctx):
    mods = ctx.content.get("modules")
    if not mods:
        return False
    _para(doc, "Для каждого занятия подготовлены план, практическое задание с критериями и вопросы для проверки "
               "(комплект материалов, kit.docx). Кратко — содержание занятий по модулям:")
    for m in mods:
        for t in m["topics"]:
            if t.get("lecture"):
                _para(doc, f"Тема {t['topic_id']}: " + "; ".join(x.rstrip(" .;") for x in t["lecture"][:4]) + ".")


def satisfaction(doc, ctx: Ctx):
    _para(doc, "По завершении обучения проводится анонимное анкетирование слушателей: оценка актуальности содержания, "
               "качества материалов и организации обучения, применимости результатов в профессиональной деятельности. "
               "Результаты анализирует методист и учитывает при актуализации программы.")


def material(doc, ctx: Ctx):
    form = (ctx.form or "").lower()
    remote = bool(re.search(r"дистанц|онлайн|\bдот\b|электронн", form)) and "очн" not in form   # без очных занятий
    if ctx.internship:
        items = ["рабочее место в организации — базе стажировки, предоставляемое руководителем стажировки"]
    elif remote:
        items = ["электронная информационно-образовательная среда организации (система дистанционного обучения): "
                 "размещение материалов, тестирование, сдача заданий, журнал успеваемости",
                 "сервис видеоконференций для онлайн-лекций, практических занятий и консультаций",
                 "у слушателя — компьютер с доступом в «Интернет», браузер, гарнитура или колонки и микрофон"]
    else:
        items = ["учебная аудитория (компьютерный класс) с персональными компьютерами для каждого обучающегося",
                 "мультимедийный проектор и экран", "доступ в информационно-телекоммуникационную сеть «Интернет»"]
    if (norms.uses_dot(ctx.form) or ctx.internship) and not remote:
        items.append("электронная информационно-образовательная среда (система дистанционного обучения) для размещения "
                     "материалов, сдачи заданий и консультаций")
    _list(doc, items)


def organisation(doc, ctx: Ctx):
    w, d, per = ctx.weeks_days()
    txt = (f"Форма обучения — {ctx.form or 'очная'}. Обучение длится {w} нед., не более {per} ак. ч в день, "
           "по утверждённому календарному учебному графику.")
    if norms.uses_dot(ctx.form):
        txt += (" Часть занятий реализуется с применением электронного обучения и дистанционных образовательных технологий "
                "в соответствии с постановлением Правительства РФ от 11.10.2023 № 1678.")
    if ctx.internship:
        txt += (" Стажировка проходит в организации под руководством наставника; аудиторные занятия не проводятся, "
                "текущий контроль — собеседование с руководителем стажировки.")
    _para(doc, txt + f" Освоение программы завершается итоговой аттестацией: {final_form(ctx)}.")


def staff_text(doc, ctx: Ctx):
    _para(doc, "Реализацию программы обеспечивают педагогические работники и специалисты-практики, имеющие высшее "
               "образование и опыт практической деятельности в области программы. Сведения о преподавателях (ФИО, "
               "должность, учёная степень) заполняет организация.")


# ---------------------------------------------------------------- ОРП

def orp_filler(sid: str):
    return {
        "1": orp_note, "1.1": orp_actual, "1.2": orp_category, "1.3": pk_goal, "1.4": orp_terms, "1.5": orp_results,
        "1.6": lambda d, c: (_para(d, calendar_text(c)), calendar_table(d, c)),
        "2.1": orp_curriculum, "2.2": orp_thematic, "2.3": orp_assessment, "2.3.IA": orp_final,
        "3.1": material, "3.2": orp_methodical_support, "3.4": orp_staff,
        "2.4": methodical, "3.3.1": books_main, "3.3.2": books_extra, "3.3.3": internet,
    }.get(sid)


def orp_note(doc, ctx: Ctx):
    _para(doc, f"Направленность программы — техническая. Уровень освоения — {ctx.level()}. Программа разработана "
               "в соответствии с нормативными документами:")
    _list(doc, [n["citation"] for n in ctx.norms])


def orp_actual(doc, ctx: Ctx):
    _para(doc, f"{_sent(ctx.p.get('goal'))} Программа позволяет обучающимся получить практический опыт в направлении "
               f"«{ctx.p['title']}» и выполнить собственный итоговый проект.")


def orp_category(doc, ctx: Ctx):
    _para(doc, f"{_audience(ctx.req, 'обучающихся')}. Входной уровень: {ctx.req.get('entry_level') or '—'}. "
               "Материал излагается доступным языком, термины поясняются при первом упоминании.")


def orp_terms(doc, ctx: Ctx):
    w, d, per = ctx.weeks_days()
    _para(doc, f"Срок реализации — {w} нед. ({d} занятий). Трудоёмкость — {ctx.total} ак. ч.")


def orp_results(doc, ctx: Ctx):
    for kind, title in (("знание", "Знания:"), ("умение", "Умения:"), ("навык", "Навыки:")):
        _para(doc, title, bold=True)
        _list(doc, [_o_text(o) for o in ctx.outcomes if o["kind"] == kind] or ["—"])


def orp_curriculum(doc, ctx: Ctx):
    rows = []
    for m in ctx.modules:
        h = ctx.h(m["topics"])
        aud = h["lecture"] + h["practice"] + h["lab"]
        rows.append([m["id"], m["title"], h["total"], aud, h["lecture"], h["practice"] + h["lab"], h["srs"], _module_form(m)])
    rows.append(["", "Итоговая аттестация", ctx.final_h, ctx.final_h, "", "", "", final_form(ctx)])
    h = ctx.h(ctx.all_topics())
    rows.append(["", "Итого часов", h["total"] + ctx.final_h, h["lecture"] + h["practice"] + h["lab"] + ctx.final_h,
                 h["lecture"], h["practice"] + h["lab"], h["srs"], ""])
    _table(doc, ["№ п/п", "Наименование разделов/дисциплин/модулей", "Общая трудоемкость", "Всего аудиторных часов",
                 "Лекции/теория", "Практические занятия", "Самостоятельная работа", "Форма промежуточной аттестации/контроля"],
           rows, bold_rows={len(rows) - 1}, wide=1)


def orp_thematic(doc, ctx: Ctx):
    rows, bold = [], set()
    names = {"lecture": "Теоретическое занятие", "practice": "Практическое занятие", "lab": "Практическое занятие",
             "srs": "Самостоятельная работа"}
    for m in ctx.modules:
        bold.add(len(rows))
        rows.append([f"Модуль {m['id']}. {m['title']}", "", ""])
        for t in m["topics"]:
            first = True
            for k, _ in KINDS:
                if t["hours"][k]:
                    rows.append([f"Тема {t['id']}. {t['title']}" if first else "", f"{names[k]} – {t['hours'][k]} ч",
                                 _nodes(ctx, t)])
                    first = False
    rows.append(["Итоговая аттестация", f"{ctx.final_h} ч", final_form(ctx)])
    _table(doc, ["Тема", "Виды учебных занятий", "Содержание"], rows, bold_rows=bold, wide=2)


def orp_assessment(doc, ctx: Ctx):
    rows = [[f"Модуль {m['id']}", "практическое задание по темам модуля", "педагог, по критериям выполнения"] for m in ctx.modules]
    rows.append(["Итоговая аттестация", final_form(ctx), "комиссия / педагог, по критериям «зачтено / не зачтено»"])
    _table(doc, ["Этап", "Артефакт", "Кто и как оценивает"], rows)
    if ctx.p.get("assessments"):
        assessments(doc, ctx)


def orp_final(doc, ctx: Ctx):
    if final_materials(doc, ctx) is not False:
        return
    _para(doc, f"Форма итоговой аттестации: {final_form(ctx)}. К итоговой аттестации допускаются обучающиеся, выполнившие "
               "практические задания модулей. Результат: «зачтено» — работа выполнена и представлена, обучающийся отвечает "
               "на вопросы по её содержанию; «не зачтено» — работа не представлена или не выполнена.")


def orp_methodical_support(doc, ctx: Ctx):
    _para(doc, "Для реализации программы используются презентации к занятиям, раздаточные материалы с практическими "
               "заданиями и примерами, электронные ресурсы (раздел 3.3.3).")


def orp_staff(doc, ctx: Ctx):
    rows = [[i, m["title"], "", "", ""] for i, m in enumerate(ctx.modules, 1)]
    _table(doc, ["№", "Модуль/Дисциплина в соответствии с УП", "ФИО преподавателя", "Уч. степень/Звание", "Должность"], rows)


# ---------------------------------------------------------------- разделы, ждущие следующих шагов

PENDING_STEP = {
    "ПК": {"2.5.2": "content", "3.2.2": "sources", "3.2.3": "sources", "3.2.4": "sources", "3.2.5": "sources",
           "A1": "content", "A2": "content"},
    "ОРП": {"2.4": "content", "3.3.1": "sources", "3.3.2": "sources", "3.3.3": "sources", "A1": "content"},
}


# ---------------------------------------------------------------- сборка

def _walk(doc, ctx: Ctx, sections: list[dict], depth: int, comp: dict):
    filler = pk_filler if ctx.type == "ПК" else orp_filler
    for s in sections:
        doc.add_heading(s["title"], level=min(depth, 3))
        f = filler(s["id"])
        done = f(doc, ctx) if f else None
        if f and done is not False:
            comp["filled"].append(s["id"])
        elif s.get("children") and not f:
            pass                                        # раздел-контейнер
        elif not s.get("required", True):
            _para(doc, "Не предусмотрено.")
            comp["filled"].append(s["id"])
        else:
            step = PENDING_STEP[ctx.type].get(s["id"], "content")
            _pending(doc, step)
            if s.get("required", True):
                comp["pending"].append({"id": s["id"], "title": s["title"], "step": PENDING[step]})
        if s.get("children"):
            _walk(doc, ctx, s["children"], depth + 1, comp)


def check_sheet(doc, ctx: Ctx, comp: dict):
    doc.add_page_break()
    doc.add_heading("Лист проверки агента (для методиста; удалить перед утверждением)", level=1)
    res = ctx.res
    if res.get("assumptions"):
        _para(doc, "Допущения агента — подтвердите или исправьте:", bold=True)
        _list(doc, res["assumptions"])
    if res.get("auto_confirmed"):
        _para(doc, "Подтверждено автоматически:", bold=True)
        _list(doc, res["auto_confirmed"])
    ref = res.get("reference") or {}
    for f in ref.get("files", []):
        _para(doc, f"Приложенный файл «{f['name']}» ({f['kind']}):", bold=True)
        if f.get("issues"):
            _para(doc, "В образце найдены расхождения — в новую программу они НЕ перенесены (часы рассчитаны заново, "
                       "нормативка — только действующая):")
            _list(doc, [i["message"] for i in f["issues"]])
        else:
            _list(doc, ["расхождений не найдено" + (f"; структура использована как образец" if f.get("structure") else "")])
    if res.get("request_issues"):
        _para(doc, "В тексте запроса — устаревшие ссылки (в программе заменены на действующие):", bold=True)
        _list(doc, [i["message"] for i in res["request_issues"]])
    unreal = (res.get("extra") or {}).get("unrealistic_goal")
    if unreal:
        _para(doc, "Ожидания заказчика и реалистичный результат:", bold=True)
        _para(doc, unreal)
    issues = (res.get("graph_issues") or []) + (res.get("issues") or []) + ((res.get("content") or {}).get("issues") or [])
    for n in (res.get("content") or {}).get("search_notes") or []:
        issues.append({"level": "предупреждение", "message": f"поиск источников: {n}"})
    _para(doc, "Замечания самопроверки:", bold=True)
    _list(doc, [f"[{i['level']}] {i['message']}" + (f" ({i['where']})" if i.get("where") else "") for i in issues]
          or ["замечаний нет"])
    _para(doc, "Полнота разделов шаблона:", bold=True)
    _list(doc, [f"заполнено разделов: {len(comp['filled'])}"] +
          [f"ожидает шага «{p['step']}»: {p['title']}" for p in comp["pending"]] +
          ["реквизиты приказа, ФИО преподавателей и подписи оставлены для заполнения человеком"])


def export_program(res: dict, path: Path) -> dict:
    """Записывает .docx и возвращает отчёт полноты: {"template", "filled": [...], "pending": [...], "left_empty": [...]}."""
    ctx = Ctx(res)
    tpl = json.loads(TEMPLATES.read_text(encoding="utf-8"))["templates"]["PK" if ctx.type == "ПК" else "ORP"]
    doc = Document()
    st = doc.styles["Normal"]
    st.font.name, st.font.size = "Times New Roman", Pt(12)
    title_page(doc, ctx)
    comp = {"template": tpl["name"], "filled": [], "pending": [],
            "left_empty": ["реквизиты приказа об утверждении", "ФИО преподавателей", "подписи"]}
    _walk(doc, ctx, tpl["sections"], 1, comp)
    check_sheet(doc, ctx, comp)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return comp


def docx_text(path: Path) -> str:
    """Весь текст документа (абзацы + таблицы) — для проверок."""
    d = Document(str(path))
    parts = [p.text for p in d.paragraphs]
    for t in d.tables:
        for r in t.rows:
            parts.append(" | ".join(c.text for c in r.cells))
    return "\n".join(parts)


__all__ = ["export_program", "docx_text", "re"]
