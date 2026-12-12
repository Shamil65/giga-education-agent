"""Проверка кодом: в комплекте только ИИ-сервисы и ПО, доступные в России; для школьников — возрастные ограничения.

Справочник — data/curated/ai_services_ru.csv (проверен вручную 18.10.2026: доступность без VPN, регистрация,
бесплатный режим, возраст). Модель может упомянуть ChatGPT или Midjourney в лекции или задании — код это находит:
  • сервис со статусом «не рекомендовать» убирается из списка ПО, а упоминание в тексте — замечание методисту
    (content.service_unavailable) с отечественной заменой из справочника;
  • для школьной аудитории сервис 18+ — замечание (content.service_age): работа только под руководством педагога.
"""
from __future__ import annotations

import csv
import re
from functools import lru_cache
from pathlib import Path

from .hours import Issue

CSV = Path(__file__).resolve().parent.parent / "data" / "curated" / "ai_services_ru.csv"
ALIASES = {"ChatGPT": r"chat\s?gpt|openai", "Claude": r"\bclaude\b|anthropic", "Gemini": r"\bgemini\b|google bard",
           "Midjourney": r"midjourney", "Microsoft Copilot": r"\bcopilot\b", "GigaChat": r"giga\s?chat|гигачат",
           "Алиса AI (YandexGPT)": r"yandex\s?gpt|алис[аы] ai", "Шедеврум": r"шедеврум|shedevrum",
           "Kandinsky (Fusion Brain)": r"kandinsky|кандинск|fusion\s?brain"}
_SCHOOL = re.compile(r"школ|учени|\d+\s*[–-]?\s*\d*\s*класс|дет|подрост", re.I)


@lru_cache(maxsize=1)
def services() -> list[dict]:
    if not CSV.exists():
        return []
    with CSV.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    for r in rows:
        r["re"] = re.compile(ALIASES.get(r["сервис"], re.escape(r["сервис"].lower())), re.I)
        r["blocked"] = r["статус"].strip().startswith("не ")
        r["adult"] = "18+" in (r.get("возраст") or "")
    return rows


def _texts(content: dict) -> list[tuple[str, str]]:
    """(где, текст) — лекции, задания, вопросы, ПО, итоговая аттестация."""
    out = []
    for m in content.get("modules", []):
        for t in m.get("topics", []):
            out.append((f"тема {t.get('id')}", " ".join(str(t.get(k) or "") for k in ("lecture", "seminar", "questions"))))
    for a in content.get("assessments", []):
        out.append((a.get("id", ""), a.get("text", "") + " " + " ".join(a.get("criteria") or [])))
    ex = content.get("extras") or {}
    out.append(("итоговая аттестация", str(ex.get("final") or "")))
    return out


def check_services(content: dict, audience: str, program_type: str) -> list[Issue]:
    """Дописывает замечания и чистит список ПО на месте. Возвращает замечания."""
    rows = services()
    if not rows:
        return []
    ok_names = [r["сервис"] for r in rows if not r["blocked"]][:3]
    issues: list[Issue] = []
    ex = content.get("extras") or {}
    soft = ex.get("software") or []
    for r in rows:
        if r["blocked"] and any(r["re"].search(s) for s in soft):
            ex["software"] = soft = [s for s in soft if not r["re"].search(s)]
            issues.append(Issue("предупреждение", "content.service_unavailable",
                                f"{r['сервис']} убран из списка ПО: в России напрямую недоступен ({r['доступен_в_РФ_без_VPN']}); "
                                f"замена: {', '.join(ok_names)}"))
    seen: set[str] = set()
    school = program_type == "ОРП" or bool(_SCHOOL.search(audience or ""))
    for where, text in _texts(content):
        for r in rows:
            if not r["re"].search(text):
                continue
            if r["blocked"] and (r["сервис"], where) not in seen:
                seen.add((r["сервис"], where))
                issues.append(Issue("предупреждение", "content.service_unavailable",
                                    f"упомянут {r['сервис']} — в России напрямую недоступен; замените на {', '.join(ok_names)}", where))
            elif school and r["adult"] and r["сервис"] not in seen:
                seen.add(r["сервис"])
                issues.append(Issue("предупреждение", "content.service_age",
                                    f"{r['сервис']}: {r['возраст']} — для школьников только демонстрация или работа под руководством педагога", where))
    return issues


# Не ИИ-сервисы, но тоже недоступны или закрыты (для актуализации старых программ)
OTHER_BLOCKED = {
    "Heroku": (r"\bheroku\b", "бесплатный тариф закрыт 28.11.2022, Salesforce в 2022 г. прекратил работу с клиентами из России; "
               "замените на Docker на сервере учебной организации или российское облако"),
}


def check_reference(text: str, where: str = "") -> list[Issue]:
    """Образец программы: упомянутые сервисы, недоступные в России, — замечание «в новую программу не переносить»."""
    issues, seen = [], set()
    ok = [r["сервис"] for r in services() if not r["blocked"]][:3]
    for r in services():
        m = r["re"].search(text or "")
        if r["blocked"] and m and r["сервис"] not in seen:
            seen.add(r["сервис"])
            issues.append(Issue("предупреждение", "reference.service_unavailable",
                                f"«{m.group(0)}» — в России напрямую недоступен; в новую программу не переносить, "
                                f"замена: {', '.join(ok)}", where))
    for name, (pat, note) in OTHER_BLOCKED.items():
        if re.search(pat, text or "", re.I):
            issues.append(Issue("предупреждение", "reference.service_unavailable", f"«{name}»: {note}", where))
    return issues
