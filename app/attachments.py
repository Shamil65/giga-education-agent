"""Шаг 1: приём референсов к запросу — .docx, .pdf, .txt/.md (кейс: «Приём запроса и референсов в .docx, .pdf и тексте»).

Для каждого файла код (без модели):
  • извлекает текст (python-docx — абзацы и таблицы; pdfplumber или pypdf — PDF);
  • определяет, что это: программа АЦР (ПК / ОРП), профессиональный стандарт или прочее;
  • для программы — проверяет арифметику учебного плана (app/reference_check.py: на образце стажировки находит
    итоговую строку ПР 66 / ЛБ 6 / СРС 174 при контактной работе 0 и 246 СРС) и вынимает структуру — разделы
    и модули, чтобы новая программа повторила структуру образца, а не его текст;
  • ищет устаревшие нормативные ссылки (№ 499, № 816, неверная дата ВК-1013/06) — в новой программе только действующие;
  • находит коды профстандартов (01.001, 06.015 …) — подсказка для подбора ТФ.
Ошибки образца не переносятся: часы новой программы всегда считает код с нуля; о найденном методист узнаёт из отчёта.
"""
from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path

from .norm_check import check_text

TEXT_LIMIT = 200_000


def extract_text(path: Path) -> str:
    suf = path.suffix.lower()
    if suf == ".docx":
        import docx
        d = docx.Document(str(path))
        parts = [p.text for p in d.paragraphs]
        for t in d.tables:
            for r in t.rows:
                parts.append(" | ".join(c.text.strip() for c in r.cells))
        return "\n".join(parts)[:TEXT_LIMIT]
    if suf == ".pdf":
        try:
            import pdfplumber
            with pdfplumber.open(str(path)) as pdf:
                return "\n".join((pg.extract_text() or "") for pg in pdf.pages)[:TEXT_LIMIT]
        except ImportError:
            from pypdf import PdfReader
            return "\n".join((pg.extract_text() or "") for pg in PdfReader(str(path)).pages)[:TEXT_LIMIT]
    if suf in (".txt", ".md", ".csv", ".json"):
        return path.read_text(encoding="utf-8", errors="replace")[:TEXT_LIMIT]
    raise ValueError(f"формат {suf} не поддерживается: нужен .docx, .pdf или .txt")


def classify(text: str) -> str:
    t = text.lower()
    if "профессиональный стандарт" in t and ("трудовая функция" in t or "обобщенн" in t or "обобщённ" in t):
        return "профстандарт"
    if "общеразвивающ" in t and "программ" in t:
        return "программа ОРП"
    if "повышени" in t and "квалификац" in t and "программ" in t:
        return "программа ПК"
    if "учебный план" in t:
        return "программа"
    return "прочее"


_HEAD = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+([А-ЯA-ZЁ][^\n]{2,150})$")


def structure(path: Path, text: str) -> dict:
    """Разделы (нумерованные заголовки) и модули учебного плана образца."""
    heads: list[str] = []
    if path.suffix.lower() == ".docx":
        import docx
        for p in docx.Document(str(path)).paragraphs:
            s = p.text.strip()
            if s and (p.style.name.lower().startswith(("heading", "заголов")) or _HEAD.match(s)) and len(s) < 160:
                heads.append(s)
    else:
        heads = [ln.strip() for ln in text.splitlines() if _HEAD.match(ln.strip())]
    modules: list[str] = []
    topics: list[str] = []
    if path.suffix.lower() == ".docx":
        from .reference_check import parse_plan_tables
        for _, rows in parse_plan_tables(path)[:1]:
            modules = [f"{r.code} {r.name}".strip() for r in rows if r.kind == "module"]
            topics = [f"{r.code} {r.name}".strip() for r in rows if r.kind == "topic"]
    return {"headings": list(dict.fromkeys(heads))[:60], "modules": modules[:30], "topics": topics[:40]}


def analyze(path: Path, name: str | None = None) -> dict:
    name = name or path.name
    try:
        text = extract_text(path)
    except Exception as e:  # noqa: BLE001
        return {"name": name, "kind": "ошибка", "error": str(e)[:300], "issues": [], "structure": {}, "ps_codes": []}
    kind = classify(text)
    if re.search(r"техзад|техническ.{0,3} задан|требовани.{0,3} заказчик|бриф", name + " " + text[:200], re.I):
        kind = "требования"
    if not text.strip():
        return {"name": name, "kind": "ошибка", "error": "В файле нет извлекаемого текста", "issues": [], "structure": {}, "ps_codes": []}
    issues = []
    if path.suffix.lower() == ".docx" and kind.startswith("программа"):
        from .reference_check import check_docx
        issues += [asdict(i) for i in check_docx(path)]
    issues += [asdict(i) for i in check_text(text, name)]
    from .actualize import outdated_tools          # актуализация: устаревшие версии инструментов в образце
    issues += [asdict(i) for i in outdated_tools(text, name)]
    from .services_check import check_reference      # ChatGPT, Copilot, Heroku … — в России недоступны
    issues += [asdict(i) for i in check_reference(text, name)]
    seen, uniq = set(), []
    for i in issues:                          # в образце две таблицы плана — одинаковые замечания показываем один раз
        if i["message"] not in seen:
            seen.add(i["message"])
            uniq.append(i)
    issues = uniq
    ps_codes = sorted(set(re.findall(r"\b(0[16]\.\d{3})\b", text))) if kind in ("профстандарт",) or "стандарт" in text.lower() else []
    requirement = text if kind in ("требования", "прочее") else ""
    if len(requirement) > 12000:
        return {"name": name, "kind": "ошибка", "error": "Требования длиннее 12000 символов: выделите условия курса в отдельный файл", "issues": [], "structure": {}, "ps_codes": []}
    return {"name": name, "kind": kind, "chars": len(text), "issues": issues, "requirement_text": requirement,
            "structure": structure(path, text) if kind.startswith("программа") else {}, "ps_codes": ps_codes}


def analyze_all(paths: list[tuple[Path, str]]) -> dict:
    """[(путь, исходное имя)] → {"files": [...], "structure": {...} (первой программы-образца), "ps_codes": [...]}."""
    files = [analyze(p, n) for p, n in paths]
    sample = next((f for f in files if f["kind"].startswith("программа") and f["structure"]), None)
    codes = sorted({c for f in files for c in f["ps_codes"]})
    return {"files": files, "structure": sample["structure"] if sample else {}, "sample_name": sample["name"] if sample else None,
            "ps_codes": codes, "requirements": [{"file": f["name"], "text": f["requirement_text"]}
                for f in files if f.get("requirement_text")]}


def copied_titles(new_titles: list[str], sample: dict) -> list[str]:
    """Названия тем/модулей, совпадающие с образцом дословно (кейс: «нельзя дословно копировать референсы»)."""
    norm = lambda s: re.sub(r"^[\d.\s]+|[^\w\s]", "", s.lower()).strip()  # noqa: E731
    old = {norm(x) for x in (sample.get("modules") or []) + (sample.get("headings") or []) if len(norm(x)) > 12}
    return [t for t in new_titles if norm(t) in old]
