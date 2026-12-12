"""Нормативная база программы — только действующие документы из data/curated/manifest_norm.csv (статусы проверены
по consultant.ru). Какие документы нужны, решает шаблон (templates_acr.json: legal_basis_required/optional):
ПК — 273-ФЗ + приказ № 266 (+ постановление № 1678 при ЭО/ДОТ, письма ВК-1032/06, ВК-1013/06 при ДОТ);
ОРП — 273-ФЗ + приказ № 629 (+ письмо 09-3242, № 1678 при ДОТ). Утратившие силу (№ 499, № 816) не попадают никогда.
"""
from __future__ import annotations

import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "data" / "curated" / "manifest_norm.csv"


def _citation(d: dict) -> str:
    """Та же строка цитирования, что в scripts/build_kb.py (таблица norm_doc.citation)."""
    t, org, num, date, title = d["тип"], d["орган"], d["номер"], d["дата"], d["название"].split(" (вместе с")[0]
    if t == "федеральный закон":
        s = f"Федеральный закон от {date} № {num} «{title}»"
    elif t == "письмо":
        s = f"Письмо {org} от {date} № {num} «{title}»"
    elif t == "постановление":
        s = f"Постановление {org.replace('Правительство РФ', 'Правительства Российской Федерации')} от {date} № {num} «{title}»"
    else:
        org_g = {"Минтруд России": "Минтруда России"}.get(org, org)
        s = f"Приказ {org_g} от {date} № {num} «{title}»"
        if d.get("рег_Минюст"):
            s += f" (зарегистрирован в Минюсте России {d['рег_Минюст'].replace(' N ', ' № ')})"
    if (d.get("редакция") or "").startswith("ред."):
        s += f" ({d['редакция'].split(';')[0].split(' (')[0]})"
    return s + "."


def load() -> dict[str, dict]:
    with MANIFEST.open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    return {r["id"]: {**r, "active": "утратил" not in (r["статус"] or "") and bool((r["статус"] or "").strip()),
                      "citation": _citation(r)} for r in rows}


def uses_dot(form: str | None) -> bool:
    f = (form or "").lower()
    return any(k in f for k in ("дистанц", "дот", "электрон", "онлайн", "заочн"))


def program_norms(program_type: str, form: str | None) -> list[dict]:
    """Документы для раздела «Программа разработана на основе» / «Нормативно-правовые документы», по порядку."""
    docs = load()
    if program_type == "ПК":
        ids = ["273-FZ", "pr-266"] + (["pp-1678"] if uses_dot(form) else []) + ["vk-1032"] \
              + (["vk-1013"] if uses_dot(form) else []) + ["pr-148n"]
    else:
        ids = ["273-FZ", "pr-629", "ps-09-3242"] + (["pp-1678"] if uses_dot(form) else [])
    return [docs[i] for i in ids if i in docs and docs[i]["active"]]
