"""Оркестровка шагов агента: запрос → вопросы → профстандарты → граф (✋ подтверждение) → каркас (✋ утверждение).

    stage_graph(text, answers)            шаги 2–6 + граф знаний; если не хватает данных — вопросы
    stage_frame(text, answers, graph)     шаг 7: каркас по подтверждённому (возможно, исправленному) графу

Ответы методиста на уточняющие вопросы дописываются к запросу и разбираются тем же кодом (числа и поля проверяются).
"""
from __future__ import annotations

from .llm_control import BudgetStop

import re
import time
from pathlib import Path
from dataclasses import asdict

from . import hours as H
from .generate import build_frame, build_graph, frame_to_modules
from .graph import levels, to_mermaid, topo_order
from pydantic import BaseModel, Field

from .kb import KB
from .models import KnowledgeGraph, Program, ProgramType
from .request_llm import parse_request, search_text
from .skills import skill_prompt

QUESTIONS = {
    "program_type": "Какой это тип программы: повышение квалификации (для специалистов, с профстандартом) "
                    "или общеразвивающая (например, для школьников)?",
    "hours": "Какой общий объём программы в академических часах?",
    "audience": "Кто слушатели: возраст или должность, где работают или учатся?",
    "entry_level": "Какой входной уровень слушателей: с нуля, есть базовые навыки или опыт работы в этой сфере?",
    "form": "Какая форма обучения: очная, очно-заочная, заочная, с дистанционными технологиями?",
    "final_attestation": "Как будет проходить итоговая аттестация: экзамен, зачёт, защита проекта, тест?",
}
MAX_TF = 8
SOFT = ("entry_level",)   # если не хватает только этого — берём предположение модели «на подтверждение», не останавливаемся


def check_missing(p, extra: dict) -> list[str]:
    """Что спросить у методиста. Ключевые поля — всегда; входной уровень — только вместе с ключевыми."""
    missing = p.missing()
    if missing and all(m in SOFT for m in missing):
        for m in missing:
            guess = (extra.get("suggested") or {}).get(m) or "без опыта в этом направлении"
            setattr(p, m, guess)
            label = {"entry_level": "Входной уровень"}.get(m, m)
            extra.setdefault("to_confirm", []).append(f"{label}: в запросе не указан — принято «{guess}», подтвердите")
        return []
    return missing


def full_text(text: str, answers: str | dict | None) -> str:
    if not answers:
        return text
    if isinstance(answers, dict):
        answers = "\n".join(f"{k}: {v}" for k, v in answers.items())
    return f"{text}\n\nОтветы методиста на уточняющие вопросы:\n{answers}"


def _gateway(gateway):
    if gateway is not None:
        return gateway
    from .llm import Gateway
    return Gateway()


TOP_PS = 3


class PsRelevanceOut(BaseModel):
    relevant: list[str] = Field(default_factory=list, description="коды профстандартов, по которым реально работают выпускники")


PS_SYSTEM = skill_prompt("ps-relevance")   # инструкция — skills/ps-relevance/SKILL.md


def relevant_ps(query: str, ps: list[tuple[str, str]], gateway, keep: list[str]) -> set[str] | None:
    """Модель отсекает стандарты чужой профессии среди найденных поиском (прогон 18.10: 06.019 «Технический писатель»
    для курса Docker). Стандарты из приложенных файлов (keep) остаются всегда; ошибка модели — фильтр не применяется."""
    if not gateway or len(ps) <= 1:
        return None
    lst = "\n".join(f"{c} — {n}" for c, n in ps)
    try:
        out = gateway.json_call(PsRelevanceOut, [{"role": "system", "content": PS_SYSTEM},
                                                 {"role": "user", "content": f"Запрос: {query[:1500]}\n\nСтандарты:\n{lst}"}],
                                max_tokens=300, step="ps.relevance")
    except BudgetStop:
        raise
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(out, PsRelevanceOut):      # подставная модель в тестах может вернуть другую схему
        return None
    codes = {c for c, _ in ps}
    ok = {x.strip() for x in out.relevant if x.strip() in codes} | set(keep)
    return ok or None


def role_ps(audience: str | None) -> list[str]:
    """Профстандарт по профессии слушателей (data/curated/role_ps.json): «учителя школ» → 01.001 «Педагог»,
    «преподаватели колледжа» → 01.015 … Прогон 18.10, Q2: без вложенного ПС поиск по теме «ИИ в работе учителя»
    поднял 06.015 «Специалист по информационным системам» — стандарт чужой профессии."""
    import json
    f = Path(__file__).resolve().parent.parent / "data" / "curated" / "role_ps.json"
    if not audience or not f.exists():
        return []
    for r in json.loads(f.read_text(encoding="utf-8"))["rules"]:
        if re.search(r["pattern"], audience, re.I):
            return [r["ps"]]
    return []


def select_tfs(kb: KB, query: str, gateway, prefer: list[str] | None = None) -> list[dict]:
    """Кандидаты ТФ для привязки: только из TOP_PS лучших стандартов, не больше 3 ТФ от одного ПС, всего ≤ MAX_TF.
    (Слабые стандарты в списке заставляли модель добавлять в граф посторонние темы.)
    prefer — коды ПС из приложенных к запросу файлов (например, ПС «Педагог» 01.001): они идут первыми,
    ТФ берутся в порядке поиска, а если поиск их не нашёл — из базы целиком."""
    found = kb.search(query, gateway=gateway, k=40)
    prefer = [c for c in (prefer or []) if hasattr(kb, "tfs_of") and kb.tfs_of(c)]
    for c in prefer:
        if not any(t["ps_code"] == c for t in found):
            found = kb.tfs_of(c)[:3] + found
    # ПС назван в приложенном файле → он основной, из поиска добавляется только один лучший (прогон 18.10: к 06.001
    # из техзадания поиск добавил 06.019 «Технический писатель», и модель привязала к нему Docker Compose и CI)
    limit = len(prefer) + 1 if prefer else TOP_PS
    ranked = prefer + [c for c in KB.ps_ranking(found) if c not in prefer]
    names = {t["ps_code"]: t.get("ps_name", "") for t in found}
    ok = relevant_ps(query, [(c, names.get(c, "")) for c in ranked[:limit + 2]], gateway, prefer)
    if ok:
        ranked = [c for c in ranked if c in ok]
    top_ps = ranked[:limit]
    out, per_ps = [], {}
    for t in found:
        if t["ps_code"] not in top_ps or per_ps.get(t["ps_code"], 0) >= 3:
            continue
        per_ps[t["ps_code"]] = per_ps.get(t["ps_code"], 0) + 1
        out.append(t)
        if len(out) >= MAX_TF:
            break
    return out


def with_details(tfs: list[dict]) -> list[dict]:
    """ТФ + ОТФ, приказ ПС, действия/умения/знания из базы: по ним код подбирает ТФ для РО (если модель не указала),
    и из них же строятся карта компетенций и раздел «Программа разработана на основе» в .docx."""
    if not tfs:
        return tfs
    try:
        kb = KB()
    except BudgetStop:
        raise
    except Exception:
        return tfs
    out = []
    for t in tfs:
        d = kb.tf_details(t["chunk_id"]) if t.get("chunk_id") else None
        out.append({**t, **d} if d else t)     # + ОТФ, уровень, приказ ПС, действия/умения/знания
    return out


def stage_graph(text: str, answers=None, gateway=None, kb: KB | None = None, hints: dict | None = None) -> dict:
    """hints — из приложенных файлов (app/attachments.py): {"ps_codes": [...], "structure": {...}}."""
    t0 = time.time()
    gw = _gateway(gateway)
    from .requirements_context import context_text
    txt = full_text(context_text(text, hints), answers)
    p, extra = parse_request(txt, gateway=gw)
    extra["requirements_text"] = txt

    missing = check_missing(p, extra)
    res = {"stage": "questions", "parsed": p.model_dump(by_alias=True), "extra": extra, "missing": missing,
           "questions": [QUESTIONS[m] for m in missing][:5], "timings": {"parse": round(time.time() - t0, 1)}}
    if missing:
        return res
    tfs: list[dict] = []
    if p.program_type == ProgramType.PK:
        kb = kb or KB()
        t1 = time.time()
        prefer = list(dict.fromkeys(((hints or {}).get("ps_codes") or []) + role_ps(p.audience)))
        tfs = select_tfs(kb, search_text(txt, extra), gw, prefer=prefer)
        res["timings"]["search"] = round(time.time() - t1, 1)
    topic = p.title or extra.get("direction") or "программа"
    brief = {"audience": p.audience, "entry_level": p.entry_level, "key_topics": extra.get("key_topics"),
             "profession": extra.get("profession"), "direction": extra.get("direction"),
             "form": p.form, "final_attestation": p.final_attestation, "requirements": txt,
             **structure_brief(txt, hints)}
    g, issues, sec = build_graph(topic, brief, tfs, gw, p.hours)
    res["timings"]["graph"] = round(sec, 1)
    res.update(stage="graph", tfs=tfs, graph=g.model_dump(), mermaid=to_mermaid(g),
               order=topo_order(g) if g.nodes else [], levels=levels(g) if g.nodes else {},
               graph_issues=[asdict(i) for i in issues])
    res["timings"]["total"] = round(time.time() - t0, 1)
    return res


def structure_brief(text: str, hints: dict | None) -> dict:
    """Модули и темы приложенной программы-образца; keep_structure — запрос на актуализацию («структуру сохраните»)."""
    st = (hints or {}).get("structure") or {}
    keep = bool(st.get("modules")) and bool(re.search(
        r"актуализ|обнови\w*\s+(?:\w+\s+){0,2}программ|структур\w*\s+сохран|сохран\w*\s+(?:\w+\s+)?структур", text or "", re.I))
    return {"sample_modules": st.get("modules") or [], "sample_topics": st.get("topics") or [], "keep_structure": keep}


def tf_level_issues(outcomes, entry_level: str | None, audience: str | None) -> list:
    """Слушатели без опыта, а ТФ — уровня квалификации 6+ (специалист с высшим образованием и опытом): предупреждение
    методисту — результаты курса должны быть начального уровня, без обещания квалификации из профстандарта."""
    import re as _re
    text = f"{entry_level or ''} {audience or ''}".lower()
    if not _re.search(r"без опыт|с нуля|нулев|начина|не знаком|не работал|школьн|студент", text):
        return []
    high = sorted({c for o in outcomes for c in (o.tf_codes or []) if _re.search(r"\.(\d)$", c) and int(c[-1]) >= 6})
    if not high:
        return []
    return [H.Issue("предупреждение", "frame.tf_level",
                    f"трудовые функции {', '.join(high)} — уровень квалификации {max(int(c[-1]) for c in high)}, а слушатели — "
                    f"«{(entry_level or audience or '').strip()}»: курс даёт начальный уровень этих функций; "
                    f"проверьте формулировки РО (без обещания полной квалификации)")]


def stage_frame(text: str, answers=None, graph: dict | None = None, tfs: list[dict] | None = None,
                gateway=None, hints: dict | None = None) -> dict:
    """graph — подтверждённый методистом граф (как вернул stage_graph, можно с правками)."""
    t0 = time.time()
    gw = _gateway(gateway)
    from .requirements_context import context_text
    txt = full_text(context_text(text, hints), answers)
    p, extra = parse_request(txt, gateway=gw)
    extra["requirements_text"] = txt
                      # из кэша — бесплатно
    missing = check_missing(p, extra)
    if missing:
        return {"stage": "questions", "missing": missing}
    g = KnowledgeGraph.model_validate(graph)
    g.confirmed = True
    tfs = tfs or []
    allowed = {f"{t['ps_code']} {t['tf_code']}" for t in tfs}
    topic = p.title or extra.get("direction") or "программа"
    brief = {"audience": p.audience, "entry_level": p.entry_level, "form": p.form, "final_attestation": p.final_attestation, "requirements": txt,
             **structure_brief(txt, hints)}
    tfs = with_details(tfs)          # умения/знания ТФ из базы — в промпт каркаса и для подбора ТФ кодом
    out, sec = build_frame(topic, brief, g, tfs, gw, p.program_type, p.hours, sample=(hints or {}).get("structure"))
    modules, outcomes, issues = frame_to_modules(out, g, allowed, p.program_type, tfs=tfs)
    timings = {"frame_llm": round(sec, 1)}
    if not modules:
        return {"stage": "error", "issues": [asdict(i) for i in issues], "timings": timings}

    modules, final, prof = H.allocate(modules, p.hours, p.program_type, p.form, p.hour_rules)
    used_tf = sorted({c for o in outcomes for c in o.tf_codes})
    prog = Program(request=p, program_type=p.program_type, title=topic, goal=out.goal, graph=g, outcomes=outcomes,
                   modules=modules, final_attestation=final, final_attestation_form=out.final_attestation_form or
                   (p.final_attestation or ""), ps_refs=used_tf,
                   tasks=[t.strip() for t in out.tasks if t and t.strip()][:8])
    cap = p.hour_rules.lesson_hours or p.hour_rules.max_hours_per_day or prof["max_per_day"]
    per_week = p.hour_rules.lessons_per_week or (7 if p.hour_rules.internship else 5)
    cap = H.spread_cap(p.hours, cap, p.hour_rules, per_week)
    cal = H.build_calendar(prog, cap, p.hour_rules.lesson_hours, days_per_week=per_week)
    issues += H.validate(prog, sessions=cal, max_per_day=cap, days_per_week=per_week)
    issues += tf_level_issues(outcomes, p.entry_level, p.audience)
    timings["total"] = round(time.time() - t0, 1)
    return {"stage": "frame", "program": prog.model_dump(mode="json", by_alias=True), "profile": prof,
            "calendar": [asdict(s) for s in cal], "issues": [asdict(i) for i in issues], "timings": timings,
            "hours_total": prog.hours.total}
