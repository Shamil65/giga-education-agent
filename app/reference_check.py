"""Проверка арифметики учебного плана в приложенной программе (шаг 1).

Методист прикладывает прошлую программу — агент разбирает её учебный план и сразу проверяет суммы,
чтобы не перенести чужие ошибки в новую программу. На образце АЦР стажировки находит:
  • итоговая строка ПР 66 / ЛБ 6 / СРС 174 при контактной работе 0 и строке раздела 0/0/0/246;
  • СРС по темам в сумме 168, а не 174 и не 246;
  • строка «Текущий контроль» 6 ч, а по видам работы 0;
  • в содержании «ПР (9 часов)», а в колонке часов 12 (и подобные расхождения текста и чисел).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .hours import Issue

COLS = ("total", "lk", "pr", "lb", "srs")
NAMES = {"total": "всего", "lk": "ЛК", "pr": "ПР", "lb": "ЛБ", "srs": "СРС"}


@dataclass
class PlanRow:
    code: str            # «1», «1.2.», «Итоговая аттестация», «Итого (час.)»
    name: str
    total: float | None
    lk: float | None = None
    pr: float | None = None
    lb: float | None = None
    srs: float | None = None
    control: str = ""
    aud: float | None = None      # «Всего аудиторных часов» (если такая колонка есть)

    @property
    def kind(self) -> str:
        c = (self.code + " " + self.name).lower().strip()
        if "итоговая аттестация" in c:
            return "final"
        if re.match(r"итого\b", c):
            return "total"
        code = self.code.strip().rstrip(".")
        if re.fullmatch(r"\d+", code):
            return "module"
        if re.fullmatch(r"\d+(\.\d+)+", code):
            return "topic"
        return "other" if self.total is None else "row"   # строка без номера («Вводное занятие»)

    @property
    def parts_sum(self) -> float | None:
        vals = [getattr(self, c) for c in ("lk", "pr", "lb", "srs")]
        if all(v is None for v in vals):
            return None
        return sum(v or 0 for v in vals)


def _num(s: str) -> float | None:
    s = s.strip().replace(",", ".")
    if not s or s in ("-", "–", "—"):
        return None
    if not re.fullmatch(r"\d+(?:\.\d+)?", s):
        return None
    v = float(s)
    return int(v) if v.is_integer() else v


def _eq(a: float, b: float) -> bool:
    return abs(a - b) < 1e-6


def _fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else str(v).replace(".", ",")


def check_plan(rows: list[PlanRow], label: str = "учебный план") -> list[Issue]:
    issues: list[Issue] = []
    # 1. строка: всего = ЛК + ПР + ЛБ + СРС
    for r in rows:
        where = f"{label}, строка {r.code or r.name[:30]}"
        if r.kind in ("module", "topic", "row") and r.total is not None and r.parts_sum is not None and not _eq(r.total, r.parts_sum):
            issues.append(Issue("ошибка", "plan.row_sum",
                                f"«{r.name[:60]}»: всего {_fmt(r.total)} ч, а ЛК+ПР+ЛБ+СРС = {_fmt(r.parts_sum)}", where))
        if r.aud is not None and r.kind != "final":
            contact = sum(getattr(r, c) or 0 for c in ("lk", "pr", "lb"))
            if not _eq(r.aud, contact):
                issues.append(Issue("ошибка", "plan.aud_sum",
                                    f"«{r.name[:60]}»: аудиторных {_fmt(r.aud)} ч, а ЛК+ПР+ЛБ = {_fmt(contact)}", where))
    # 2. раздел = сумма тем (по каждой колонке)
    modules = [i for i, r in enumerate(rows) if r.kind == "module"]
    for k, i in enumerate(modules):
        end = modules[k + 1] if k + 1 < len(modules) else len(rows)
        topics = [r for r in rows[i + 1:end] if r.kind == "topic"]
        if not topics:
            continue
        for c in COLS:
            mv = getattr(rows[i], c)
            if mv is None:
                continue
            tv = sum(getattr(t, c) or 0 for t in topics)
            if not _eq(mv, tv):
                issues.append(Issue("ошибка", "plan.module_sum",
                                    f"раздел {rows[i].code}: {NAMES[c]} {_fmt(mv)} ч, а сумма тем {_fmt(tv)} ч", label))
    # 3. итого = разделы (или темы, если разделов нет) + итоговая аттестация
    totals = [r for r in rows if r.kind == "total"]
    base = [rows[i] for i in modules] + [r for r in rows if r.kind == "row"]
    if not modules:
        base += [r for r in rows if r.kind == "topic"]
    final = [r for r in rows if r.kind == "final"]
    for t in totals:
        for c in COLS:
            tv = getattr(t, c)
            if tv is None:
                continue
            calc = sum(getattr(r, c) or 0 for r in base)
            if c == "total":
                calc += sum(r.total or 0 for r in final)
            if not _eq(tv, calc):
                issues.append(Issue("ошибка", "plan.total_row",
                                    f"итоговая строка: {NAMES[c]} {_fmt(tv)} ч, а по разделам{' с аттестацией' if c == 'total' else ''} {_fmt(calc)} ч", label))
        # итоговая строка расходится не только с разделами, но и с темами — покажем, что на самом деле в темах
        topics = [r for r in rows if r.kind == "topic"]
        if modules and topics:
            for c in ("pr", "lb", "srs"):
                tv, calc = getattr(t, c), sum(getattr(r, c) or 0 for r in topics)
                if tv is not None and not _eq(tv, calc):
                    issues.append(Issue("ошибка", "plan.total_vs_topics",
                                        f"итоговая строка: {NAMES[c]} {_fmt(tv)} ч, а сумма по темам {_fmt(calc)} ч", label))
    return issues


# ---------------------------------------------------------------- .docx

def _tables(path: str | Path):
    import docx  # python-docx
    d = docx.Document(str(path))
    for t in d.tables:
        rows = []
        for r in t.rows:
            cells, prev = [], None
            for c in r.cells:            # объединённые ячейки python-docx повторяет — убираем подряд идущие дубли
                if prev is not None and c._tc is prev:
                    continue
                prev = c._tc
                cells.append(c.text.strip())
            rows.append(cells)
        yield rows


def parse_plan_tables(path: str | Path) -> list[tuple[str, list[PlanRow]]]:
    """Найти в .docx таблицы учебного плана (есть «Трудоёмкость»/«Всего» и колонка СРС) и разобрать строки."""
    found = []
    for ti, rows in enumerate(_tables(path)):
        if not rows:
            continue
        first = 1
        head = [h.lower() for h in rows[0]]
        if len(rows) > 1 and any("в т.ч" in h or "в том числе" in h for h in head) and not any(_num(c) is not None for c in rows[1]):
            head, first = [h.lower() for h in rows[1]], 2     # двухстрочная шапка: берём нижнюю строку
        joined = " ".join(head)
        if not (("трудо" in joined or "всего" in joined) and ("срс" in joined or "самост" in joined)):
            continue

        def col(pattern, exclude=None):
            for i, h in enumerate(head):
                if re.search(pattern, h) and not (exclude and re.search(exclude, h)):
                    return i
            return None
        ic = {"total": col(r"трудо") if col(r"трудо") is not None else col(r"^всего|итого", r"аудитор"),
              "aud": col(r"аудитор"), "lk": col(r"\bлк\b|лекци"), "pr": col(r"\bпр\b|практическ"),
              "lb": col(r"\bлб\b|\bлр\b|лаборатор"), "srs": col(r"\bсрс\b|самостоят"), "control": col(r"форма")}
        out = []
        for r in rows[first:]:
            if not any(r):
                continue
            if len(r) < len(head):          # «Итоговая аттестация | 2 | …» — код и название в одной ячейке
                r = [r[0]] + r
            get = lambda k: r[ic[k]] if ic[k] is not None and ic[k] < len(r) else ""  # noqa: E731
            out.append(PlanRow(code=r[0], name=r[1] if len(r) > 1 else "", total=_num(get("total")),
                               lk=_num(get("lk")), pr=_num(get("pr")), lb=_num(get("lb")), srs=_num(get("srs")),
                               control=get("control"), aud=_num(get("aud"))))
        found.append((f"таблица {ti + 1}", out))
    return found


_KIND = re.compile(r"\b(СРС|ПР|ЛР|ЛК|ЛБ)\s*\((\d+)\s*час", re.I)


def check_content_table(path: str | Path) -> list[Issue]:
    """Таблица содержания: «ПР (9 часов): …» в тексте должно совпадать с числом в колонке «Всего»."""
    issues = []
    for ti, rows in enumerate(_tables(path)):
        if not rows or "содержание" not in " ".join(rows[0]).lower():
            continue
        topic = ""
        for r in rows[1:]:
            if r and r[0]:
                topic = r[0]
            if len(r) < 3:
                continue
            m = _KIND.search(r[1])
            n = _num(r[-1])
            if m and n is not None and not _eq(int(m.group(2)), n):
                issues.append(Issue("ошибка", "plan.content_mismatch",
                                    f"в тексте «{m.group(1)} ({m.group(2)} ч)», а в колонке часов {n}",
                                    f"таблица {ti + 1}, {topic[:50]}"))
    return issues


def check_docx(path: str | Path) -> list[Issue]:
    issues: list[Issue] = []
    for label, rows in parse_plan_tables(path):
        issues += check_plan(rows, label)
    issues += check_content_table(path)
    return issues
