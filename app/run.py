"""Единая точка входа агента: запрос методиста → каркас программы + файлы (.docx по шаблону АЦР, JSON).

    run(text, answers=None, auto=True)

Сценарий с человеком (веб-интерфейс) идёт по шагам с подтверждениями: /api/graph → ✋ → /api/frame → ✋.
Здесь — тот же код без остановок, для автоматической проверки на наборе запросов (кейс: «решение вызывается через
единый API-эндпоинт») и для пакетных прогонов:
  • если в запросе не хватает данных и ответов нет — при auto=True агент не выдумывает молча, а принимает
    ДОПУЩЕНИЯ по умолчанию (как методист ответил бы «на ваше усмотрение») и перечисляет их в отчёте;
    при auto=False возвращает уточняющие вопросы (stage="questions");
  • граф и каркас подтверждаются автоматически (в отчёте отмечено «подтверждено автоматически»).
Результат сохраняется в data/out/<id>/: program.json и program.docx.
"""
from __future__ import annotations

from .llm_control import BudgetStop

import hashlib
import json
import time
from pathlib import Path

from .pipeline import stage_frame, stage_graph, with_details

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "out"

FIELD_RU = {"program_type": "Тип программы", "hours": "Объём", "audience": "Слушатели", "entry_level": "Входной уровень",
            "form": "Форма обучения", "final_attestation": "Итоговая аттестация"}


def default_answers(res: dict) -> tuple[dict, list[str]]:
    """Допущения для недостающих полей: подсказка модели, если она была (отброшена из-за отсутствия основания в тексте),
    иначе типовое значение по образцам АЦР. Ответы передаются так же, как ответы методиста («Объём: 72 часа»)."""
    extra, parsed = res.get("extra") or {}, res.get("parsed") or {}
    sug = extra.get("suggested") or {}
    ptype = parsed.get("program_type")
    if not ptype:
        hint = " ".join(extra.get("to_confirm") or [])
        ptype = "ОРП" if "ОРП" in hint else "ПК"
    answers, notes = {}, []
    for f in res.get("missing") or []:
        if f == "program_type":
            v = "дополнительная общеразвивающая программа" if ptype == "ОРП" else "программа повышения квалификации"
        elif f == "hours":
            v = "24 часа" if ptype == "ОРП" else "72 часа"
        elif f == "audience":
            v = sug.get("audience") or ("школьники" if ptype == "ОРП" else "специалисты, работающие в ИТ-сфере")
        elif f == "entry_level":
            v = sug.get("entry_level") or "базовый уровень, без опыта в этом направлении"
        elif f == "form":
            v = sug.get("form") or "очная"
        elif f == "final_attestation":
            v = sug.get("final_attestation") or ("защита проекта" if ptype == "ОРП" else "зачёт по итоговому практическому заданию")
        else:
            continue
        answers[FIELD_RU[f]] = v
        notes.append(f"{FIELD_RU[f]}: в запросе не указано — принято «{v}» (допущение агента, подтвердите)")
    return answers, notes


def run(text: str, answers: str | dict | None = None, auto: bool = False, gateway=None, save: bool = True,
        out_dir: Path | None = None, content: bool = False, attachments: list[tuple[Path, str]] | None = None) -> dict:
    """content=True — после каркаса сразу содержание комплекта (шаг 8: поиск материалов, лекции, задания, тесты,
    литература), иначе только каркас (быстро, ≤ 3 мин). В веб-сценарии содержание запускается после утверждения.
    auto=False (по умолчанию) — если в запросе не хватает данных, агент НЕ собирает программу, а возвращает
    уточняющие вопросы (stage="questions"); повторный вызов с answers продолжает. auto=True — допущения в отчёте.
    attachments — [(путь, имя)] референсов .docx/.pdf/.txt: проверка образца, его структура, коды ПС."""
    from .pipeline import _gateway
    gateway = _gateway(gateway)
    t0 = time.time()
    res: dict = {"request": text, "answers": answers, "assumptions": [], "auto_confirmed": [], "timings": {}, "approval_status": "draft_unapproved", "mode": "batch_draft"}
    hints = None
    if attachments:
        from .attachments import analyze_all
        from .requirements_context import hints_from
        ref = analyze_all(attachments)
        res["reference"] = ref
        hints = hints_from(ref)
    from dataclasses import asdict
    from .norm_check import check_text
    res["request_issues"] = [asdict(i) for i in check_text(text, "запрос")]      # «приказ № 499» в самом запросе
    g = stage_graph(text, answers=answers, gateway=gateway, hints=hints)
    if g["stage"] == "questions":
        res["questions"] = g["questions"]
        if not auto:
            res.update(stage="questions", missing=g["missing"], parsed=g["parsed"],
                       answer_template={FIELD_RU[m]: "" for m in g["missing"] if m in FIELD_RU},
                       how_to_continue="повторите запрос с теми же text и attachments и полем answers "
                                       "(ответы на вопросы, например по answer_template)",
                       unrealistic_goal=(g.get("extra") or {}).get("unrealistic_goal"))
            return res
        add, notes = default_answers(g)
        merged = dict(answers) if isinstance(answers, dict) else ({"Ответы": answers} if answers else {})
        merged.update(add)
        res["assumptions"] += notes
        answers = merged
        g = stage_graph(text, answers=answers, gateway=gateway, hints=hints)
        if g["stage"] != "graph":
            res.update(stage="questions", missing=g.get("missing"), parsed=g.get("parsed"),
                       error="не удалось принять допущения по недостающим полям")
            return res
    res["assumptions"] += (g.get("extra") or {}).get("to_confirm") or []
    res["auto_confirmed"].append("граф знаний НЕ утверждён методистом: пакетный черновик")
    f = stage_frame(text, answers=answers, graph=g["graph"], tfs=g["tfs"], gateway=gateway, hints=hints)
    if f.get("stage") != "frame":
        res.update(stage="error", graph=g, frame=f)
        return res
    res["auto_confirmed"].append("каркас НЕ утверждён методистом: пакетный черновик, требуется проверка")
    assemble(res, g, f, hints)
    res["timings"] = {"graph": g.get("timings"), "frame": f.get("timings")}
    if content:
        from .content import build_content
        res["content"] = build_content(res, gateway=gateway)
        res["timings"]["content"] = res["content"]["timings"]["total"]
    res["timings"]["total"] = round(time.time() - t0, 1)
    if save:
        att = "|".join(n + ":" + hashlib.sha256(Path(p).read_bytes()).hexdigest() for p, n in attachments or [])
        rid = hashlib.sha1((text + json.dumps(answers, ensure_ascii=False, sort_keys=True) + att).encode()).hexdigest()[:10]
        export(res, rid, out_dir or OUT, gateway, slides=True)
        res["timings"]["total"] = round(time.time() - t0, 1)
        (Path(out_dir or OUT) / rid / "program.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def assemble(res: dict, g: dict, f: dict, hints: dict | None) -> dict:
    """Результат шагов «граф» + «каркас» → поля res (общие для /api/run и веб-сессии методиста)."""
    used = {c for o in f["program"]["outcomes"] for c in o["tf_codes"]}
    res.update(stage="frame", parsed=g["parsed"], extra=g.get("extra"), graph=g["graph"], mermaid=g.get("mermaid"),
               graph_issues=g.get("graph_issues"), tfs=g["tfs"],
               tf_info=[t for t in with_details(g["tfs"]) if f"{t['ps_code']} {t['tf_code']}" in used],
               program=f["program"], calendar=f["calendar"], profile=f["profile"], issues=f["issues"],
               hours_total=f["hours_total"])
    res["ps_info"] = _ps_info(sorted({c.split()[0] for c in used}))
    from .pipeline import structure_brief
    if hints and hints.get("structure") and not structure_brief((g.get("extra") or {}).get("requirements_text") or "", hints)["keep_structure"]:
        from .attachments import copied_titles
        titles = [m["title"] for m in f["program"]["modules"]] + [t["title"] for m in f["program"]["modules"] for t in m["topics"]]
        same = copied_titles(titles, hints["structure"])
        if same:
            res["issues"].append({"level": "предупреждение", "code": "reference.copied", "where": "",
                                  "message": "дословно как в образце: " + "; ".join(same[:5]) + " — переформулируйте"})
    return res


def export(res: dict, rid: str, base: Path, gateway=None, slides: bool = True, on_event=None) -> dict:
    """Файлы: program.docx всегда; при содержании — kit.docx, tests.gift и (slides=True) slides.pptx."""
    d = Path(base) / rid
    d.mkdir(parents=True, exist_ok=True)
    from .export_docx import export_program
    res["completeness"] = export_program(res, d / "program.docx")
    res["id"] = rid
    res["files"] = {"docx": f"/api/files/{rid}/program.docx", "json": f"/api/files/{rid}/program.json"}
    if not slides and (d / "slides.pptx").exists():
        res["files"]["slides"] = f"/api/files/{rid}/slides.pptx"
    if res.get("content"):
        from .export_kit import export_gift, export_kit
        export_kit(res, d / "kit.docx")
        export_gift(res, d / "tests.gift")
        res["files"].update(kit=f"/api/files/{rid}/kit.docx", gift=f"/api/files/{rid}/tests.gift")
        if slides:
            from .slides import build_slides
            t1 = time.time()
            if on_event:
                on_event("модель", "Слайды: текст по планам лекций и найденным материалам")
            try:
                res["slides"] = build_slides(res, d / "slides.pptx", gateway=gateway)
                res["files"]["slides"] = f"/api/files/{rid}/slides.pptx"
            except BudgetStop:
                raise
            except Exception as e:  # noqa: BLE001 — слайды не должны ронять выдачу программы
                res["slides"] = {"error": str(e)[:300]}
            res.setdefault("timings", {})["slides"] = round(time.time() - t1, 1)
    return res


def _ps_info(codes: list[str]) -> list[dict]:
    if not codes:
        return []
    try:
        from .kb import KB
        kb = KB()
        return [i for c in codes if (i := kb.ps_info(c))]
    except BudgetStop:
        raise
    except Exception:
        return [{"code": c} for c in codes]


if __name__ == "__main__":
    import sys
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    files = [(Path(a.split("=", 1)[1]), Path(a.split("=", 1)[1]).name) for a in sys.argv[1:] if a.startswith("--file=")]
    r = run(" ".join(args) or sys.stdin.read(), content="--content" in sys.argv, auto="--auto" in sys.argv, attachments=files)
    if r.get("stage") == "questions":
        print(json.dumps({k: r.get(k) for k in ("stage", "questions", "answer_template", "unrealistic_goal")},
                         ensure_ascii=False, indent=1))
        sys.exit(0)
    print(json.dumps({k: r.get(k) for k in ("stage", "id", "files", "hours_total", "assumptions", "completeness", "timings")},
                     ensure_ascii=False, indent=1))
    if r.get("content"):
        c = r["content"]
        sl = r.get("slides") or {}
        print(f"слайды: {sl.get('slides_total')} шт. — {sl.get('why') or sl.get('error')}; "
              + "; ".join(f"{d['title']}: темы {', '.join(d['topics'])}" for d in sl.get("decks", [])))
        print(f"содержание: модулей {len(c['modules'])}, оценочных средств {len(c['assessments'])}, "
              f"интернет-ресурсов {len(c['internet'])}, замечаний {len(c['issues'])}")
        for i in c["issues"][:15]:
            print(f"  [{i['level']}] {i['code']}: {i['message']}")
