"""Комплект материалов (kit.docx) и тесты для LMS (tests.gift, формат GIFT — импорт в Moodle).

kit.docx — по модулям и темам: план лекции, задание семинара с критериями оценки, тестовые вопросы с ключами,
источники (ссылки на найденные первоисточники). В начале — матрица «РО → оценочные средства».
tests.gift — все тестовые вопросы: категория = модуль, в названии вопроса — ID и проверяемый РО.
"""
from __future__ import annotations

import re
from pathlib import Path

from docx import Document
from docx.shared import Pt

from .content import LETTERS
from .export_docx import _list, _para, _table


def export_kit(res: dict, path: Path) -> None:
    prog, c = res["program"], res["content"]
    titles = {t["id"]: t["title"] for m in prog["modules"] for t in m["topics"]}
    mtitles = {m["id"]: m["title"] for m in prog["modules"]}
    outcomes = {o["id"]: o["text"] for o in prog["outcomes"]}
    doc = Document()
    st = doc.styles["Normal"]
    st.font.name, st.font.size = "Times New Roman", Pt(12)
    doc.add_heading(f"Комплект материалов: «{prog['title']}»", level=0)
    _para(doc, f"{prog['program_type']}, {res.get('hours_total')} ак. ч. Черновик для эксперта-преподавателя: материалы "
               "написаны по официальной документации и другим доверенным источникам (ссылки — у каждой темы), "
               "требуют вычитки. Ключи тестов — после каждого вопроса.", italic=True)
    doc.add_heading("Результаты обучения и оценочные средства", level=1)
    _table(doc, ["РО", "Формулировка", "Оценочные средства"],
           [[o["id"], o["text"], ", ".join(a["id"] for a in c["assessments"] if o["id"] in a["outcomes"]) or "—"]
            for o in prog["outcomes"]], wide=1)
    by_topic: dict[str, list[dict]] = {}
    for a in c["assessments"]:
        by_topic.setdefault(a.get("topic") or "", []).append(a)
    for m in c["modules"]:
        doc.add_heading(f"Модуль {m['module_id']}. {mtitles.get(m['module_id'], '')}", level=1)
        for t in m["topics"]:
            doc.add_heading(f"Тема {t['topic_id']}. {titles.get(t['topic_id'], '')}", level=2)
            if t["lecture"]:
                _para(doc, "План лекции", bold=True)
                _list(doc, t["lecture"])
            if t.get("seminar"):
                s = t["seminar"]
                a_id = next((a["id"] for a in by_topic.get(t["topic_id"], []) if a["kind"] == "задание"), "")
                _para(doc, f"Задание семинара {a_id}: {s['title']}", bold=True)
                _para(doc, s["text"])
                _para(doc, "Проверяет: " + "; ".join(f"{o} {outcomes.get(o, '')}" for o in s["outcomes"]), italic=True)
                _para(doc, "Критерии оценки:")
                _list(doc, s["criteria"])
            qs = [a for a in by_topic.get(t["topic_id"], []) if a["kind"] == "тест"]
            if qs:
                _para(doc, "Тестовые вопросы", bold=True)
                for a in qs:
                    _para(doc, f"{a['id']} ({', '.join(a['outcomes'])}). {a['text']}")
                    _para(doc, f"Ключ: {a['answer']}", italic=True)
            if t["sources"]:
                _para(doc, "Источники:", bold=True)
                _list(doc, t["sources"])
    final = [a for a in c["assessments"] if a.get("final_test")]
    if final:
        doc.add_heading(f"Итоговый тест ({len(final)} вопросов)", level=1)
        _para(doc, "Вопросы отобраны из банка равномерно по результатам обучения; в tests.gift — категория «Итоговый тест».",
              italic=True)
        for i, a in enumerate(final, 1):
            _para(doc, f"{i}. ({a['id']}, {', '.join(a['outcomes'])}) {a['text']}")
            _para(doc, f"Ключ: {a['answer']}", italic=True)
    rest = by_topic.get("", [])
    if rest:
        doc.add_heading("Дополнительные вопросы (для покрытия всех результатов обучения)", level=1)
        for a in rest:
            _para(doc, f"{a['id']} ({', '.join(a['outcomes'])}). {a['text']}")
            _para(doc, f"Ключ: {a['answer']}", italic=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))


def _g(s: str) -> str:
    """Экранирование спецсимволов GIFT."""
    return re.sub(r"([~=#{}:\\])", r"\\\1", str(s)).replace("\n", " ")


def question_stem(a: dict) -> str:
    """Текст вопроса без строк вариантов «А) …» — вместе с фрагментом кода, если он есть
    (19.10: в GIFT уходила только первая строка — «Что выведет следующий код?» без самого кода)."""
    opts = {str(o).strip() for o in a.get("options") or []}
    lines = (a.get("text") or "").split("\n")
    while lines and (not lines[-1].strip() or (re.match(r"^[А-ЯA-Z]\)\s", lines[-1].strip())
                                               and lines[-1].strip()[3:].strip() in opts)):
        lines.pop()
    return "\n".join(lines).strip()


def _gift_text(stem: str) -> str:
    """Одна строка — обычный текст; есть код — формат [html] с <pre>, чтобы Moodle сохранил переносы и отступы."""
    head, _, code = stem.partition("\n")
    if not code.strip():
        return _g(head)
    import html
    return "[html]" + _g(html.escape(head)) + _g("<pre>" + html.escape(code.strip("\n")).replace("\n", "<br>") + "</pre>")


def export_gift(res: dict, path: Path) -> int:
    """Возвращает число вопросов. Категория — модуль программы."""
    prog, c = res["program"], res["content"]
    topic_module = {t["id"]: m for m in prog["modules"] for t in m["topics"]}
    lines, n, cur = [], 0, None
    for a in sorted((x for x in c["assessments"] if x["kind"] == "тест"),
                    key=lambda x: (1000 if x.get("final_test") else int(topic_module.get(x.get("topic") or "", {}).get("id", "999")),
                                   int(re.sub(r"\D", "", x["id"]) or 0))):
        m = None if a.get("final_test") else topic_module.get(a.get("topic") or "")
        esc = lambda x: x.replace("/", "//")       # в Moodle «/» в $CATEGORY — разделитель уровней, «//» — сам символ  # noqa: E731
        cat = (f"{esc(prog['title'])}/Модуль {m['id']}. {esc(m['title'])}" if m else
               f"{esc(prog['title'])}/Итоговый тест" if a.get("final_test") else f"{esc(prog['title'])}/Дополнительные вопросы")
        if cat != cur:
            lines.append(f"$CATEGORY: {cat.replace(chr(10), ' ')}\n")
            cur = cat
        lines.append(f"::{a['id']} {', '.join(a['outcomes'])}::{_gift_text(question_stem(a))} {{")
        for i, o in enumerate(a["options"]):
            lines.append(f"\t{'=' if i == a['answer_index'] else '~'}{_g(o)}")
        lines.append("}\n")
        n += 1
    path.write_text("\n".join(lines), encoding="utf-8")
    return n


__all__ = ["export_kit", "export_gift", "LETTERS"]
