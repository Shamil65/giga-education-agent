"""Актуализация старой программы (кейс, «сверх плана»): поиск устаревших версий инструментов в приложенном образце.

Справочник сроков поддержки — data/curated/tech_eol_<дата>.csv (endoflife.date, обновляется scripts/update_tech.py).
В тексте ищутся упоминания «технология + версия» (PostgreSQL 9.6, Python 2.7, Django 2.2, Ubuntu 18.04 …); если ветка
не поддерживается — замечание методисту с датой окончания поддержки и актуальной веткой. Агент не переносит устаревшие
версии в новую программу: версии ПО в комплекте берутся из справочников PyPI/endoflife (content._tech_versions).
"""
from __future__ import annotations

import csv
import re
from functools import lru_cache
from pathlib import Path

from .hours import Issue

CURATED = Path(__file__).resolve().parent.parent / "data" / "curated"
NAMES = {"python": r"python", "postgresql": r"postgre(?:sql|s)", "django": r"django", "angular": r"angular",
         "nodejs": r"node(?:\.js|js)?", "php": r"php", "mysql": r"mysql", "ubuntu": r"ubuntu", "debian": r"debian",
         "kubernetes": r"kubernetes|k8s", "mongodb": r"mongo(?:db)?", "redis": r"redis", "kotlin": r"kotlin",
         "react": r"react", "vue": r"vue(?:\.js)?", "go": r"golang|go", "dotnet": r"\.net|dotnet",
         "spring-boot": r"spring\s?boot", "elasticsearch": r"elasticsearch", "kafka": r"kafka", "nginx": r"nginx",
         "terraform": r"terraform", "ansible": r"ansible", "jenkins": r"jenkins", "gitlab": r"gitlab",
         "grafana": r"grafana", "prometheus": r"prometheus", "clickhouse": r"clickhouse", "numpy": r"numpy",
         "docker-engine": r"docker(?:\s+engine)?"}


@lru_cache(maxsize=1)
def eol_table() -> dict[str, list[dict]]:
    files = sorted(CURATED.glob("tech_eol_*.csv"))
    if not files:
        return {}
    out: dict[str, list[dict]] = {}
    with files[-1].open(encoding="utf-8-sig") as f:
        for r in csv.DictReader(f, delimiter=";"):
            out.setdefault(r["product"], []).append(r)
    return out


def _ver(s: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", s)[:3])


def _cycle(rows: list[dict], version: str) -> dict | None:
    """Ветка для версии: «9.6.24» → цикл «9.6»; «2.7» → «2.7»; «18» → «18». Самое длинное совпадение префикса."""
    v = _ver(version)
    best = None
    for r in rows:
        c = _ver(r["cycle"])
        if c and v[:len(c)] == c and (best is None or len(c) > len(_ver(best["cycle"]))):
            best = r
    return best


# Нет в endoflife.date: старшие ветки, которые больше не поддерживаются (проверено по журналам изменений проектов)
OLD_MAJOR = {"Flask": (r"flask", 2, "Flask 1.x не поддерживается с выхода 2.0 (05.2021); актуальная ветка — 3.x")}

DOC_HOSTS = {"docs.djangoproject.com": "django", "docs.python.org": "python", "www.postgresql.org": "postgresql",
             "postgresql.org": "postgresql", "nodejs.org": "nodejs", "kubernetes.io": "kubernetes"}


def outdated_url(url: str) -> bool:
    """Страница документации старой ветки (docs.djangoproject.com/en/2.2/…) — в материалы не берётся."""
    from urllib.parse import urlsplit
    u = urlsplit(url or "")
    prod = DOC_HOSTS.get(u.netloc.lower())
    rows = eol_table().get(prod) if prod else None
    m = re.search(r"/v?(\d+(?:\.\d+)?)(?:/|$)", u.path)
    if not rows or not m:
        return False
    r = _cycle(rows, m.group(1))
    return bool(r and r["status"] == "не поддерживается")


def outdated_tools(text: str, where: str = "") -> list[Issue]:
    table = eol_table()
    issues, seen = [], set()
    for name, (pat, major, note) in OLD_MAJOR.items():
        for m in re.finditer(rf"(?<![\w.])(?:{pat})\s*(\d+)(?:\.\d+){{0,2}}(?![\d.]*\w)", text, re.I):
            if int(m.group(1)) < major and name not in seen:
                seen.add(name)
                issues.append(Issue("предупреждение", "reference.outdated_tool",
                                    f"«{m.group(0).strip()}»: {note} — в новую программу не переносить", where))
    for prod, pat in NAMES.items():
        rows = table.get(prod)
        if not rows:
            continue
        for m in re.finditer(rf"(?<![\w.])(?:{pat})\s*(?:v(?:ersion)?\.?\s*|версии\s*)?(\d+(?:\.\d+){{0,2}})(?![\d.]*\w)", text, re.I):
            r = _cycle(rows, m.group(1))
            if not r or r["status"] != "не поддерживается" or (prod, r["cycle"]) in seen:
                continue
            seen.add((prod, r["cycle"]))
            live = sorted((x for x in rows if x["status"] == "поддерживается"), key=lambda x: _ver(x["cycle"]))
            fresh = f"; актуальная ветка — {live[-1]['cycle']}" if live else ""
            issues.append(Issue("предупреждение", "reference.outdated_tool",
                                f"«{m.group(0).strip()}»: поддержка ветки {r['cycle']} закончилась {r['eol']}{fresh} — "
                                "в новую программу не переносить", where))
    return issues
