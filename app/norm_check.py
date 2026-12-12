"""Устаревшие и неточные ссылки на нормативку в тексте (приложенный образец, сгенерированная программа).

Статусы проверены по consultant.ru 17.10.2026 (см. data/curated/manifest_norm.csv); в рабочем режиме
замены берутся из kb.sqlite (таблица norm_doc: статус, «заменён на»).
"""
from __future__ import annotations

import re

from .hours import Issue

RULES = [
    (re.compile(r"(приказ\w*[^;\n]{0,80}?№\s*499\b|№\s*499\b[^;\n]{0,40}?01\.07\.2013)", re.I),
     "norm.repealed",
     "приказ Минобрнауки № 499 от 01.07.2013 утратил силу → приказ Минобрнауки России от 24.03.2025 № 266 "
     "«Об утверждении Порядка организации и осуществления образовательной деятельности по дополнительным профессиональным программам»"),
    (re.compile(r"(приказ\w*[^;\n]{0,80}?№\s*816\b|№\s*816\b[^;\n]{0,40}?23\.08\.2017)", re.I),
     "norm.repealed",
     "приказ Минобрнауки № 816 от 23.08.2017 утратил силу → постановление Правительства РФ от 11.10.2023 № 1678 "
     "(электронное обучение и дистанционные образовательные технологии)"),
    (re.compile(r"ВК-1013/06\s*(от\s*)?01\.04\.2015|01\.04\.2015\s*(г\.?\s*)?№?\s*ВК-1013/06", re.I),
     "norm.wrong_date",
     "письмо Минобрнауки № ВК-1013/06 датировано 21.04.2015, а не 01.04.2015"),
]


def check_text(text: str, where: str = "") -> list[Issue]:
    issues = []
    for rx, code, msg in RULES:
        for m in rx.finditer(text):
            frag = text[max(0, m.start() - 20):m.end() + 20].replace("\n", " ")
            issues.append(Issue("ошибка", code, f"{msg}. Фрагмент: «…{frag}…»", where))
    return issues


def docx_text(path) -> str:
    import docx
    d = docx.Document(str(path))
    parts = [p.text for p in d.paragraphs]
    for t in d.tables:
        for r in t.rows:
            parts.append(" | ".join(c.text for c in r.cells))
    return "\n".join(parts)
