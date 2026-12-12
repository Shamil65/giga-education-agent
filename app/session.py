"""Сессия методиста для веб-интерфейса — целевой сценарий кейса по шагам с подтверждениями:

  запрос + образцы → уточняющие вопросы → граф знаний ✋ → каркас ✋ → комплект → самопроверка → точечные правки → выгрузка

Каждый шаг с моделью идёт в фоне (страница опрашивает GET /api/s/{id}); ход работы пишется в журнал «кто — что»:
код, модель, база, поиск. Состояние хранится в data/out/<id>/state.json — переживает перезапуск сервиса.
Тот же код, что у единой точки входа /api/run (app/run.py): stage_graph → stage_frame → build_content → export.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
import traceback
from pathlib import Path

from .run import FIELD_RU, OUT, assemble, export

GW = None                      # фабрика шлюза (в тестах — подставная модель)
_lock = threading.Lock()       # одна тяжёлая задача за раз: у шлюза ≤ 2 одновременных запроса
_mem: dict[str, dict] = {}
_mem_lock = threading.Lock()

STEPS = ["req", "ask", "graph", "frame", "kit", "check", "edit", "out"]


def _gw(sid=None):
    if GW:
        return GW()
    from .llm import Gateway
    return Gateway(run_id=sid)


def _dir(sid: str) -> Path:
    return OUT / sid


_save_lock = threading.RLock()     # журнал пишут параллельные потоки содержания


def _save(st: dict) -> None:
    with _save_lock:
        d = _dir(st["id"])
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "state.json.tmp"
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        tmp.replace(d / "state.json")


def get(sid: str) -> dict | None:
    if not sid.isalnum():
        return None
    with _mem_lock:
        st = _mem.get(sid)
    if st:
        return st
    f = _dir(sid) / "state.json"
    if not f.exists():
        return None
    st = json.loads(f.read_text(encoding="utf-8"))
    if st.get("busy"):                                   # задача оборвалась перезапуском сервиса
        step = st["busy"] if st["busy"] in ("graph", "frame", "kit") else None
        st.update(busy=None, error="задача прервана перезапуском сервиса — повторите шаг",
                  error_info={"code": "interrupted", "message": "задача прервана перезапуском сервиса",
                              "hint": "нажмите «Повторить» — шаг выполнится заново, остальное сохранено",
                              "retry_step": step} if step else st.get("error_info"))
    with _mem_lock:
        _mem[sid] = st
    return st


def public(st: dict) -> dict:
    """Состояние для страницы: без служебных полей и больших сырых данных образцов."""
    out = {k: v for k, v in st.items() if k not in ("hints", "g", "trace", "job_t0")}
    # Render obsolete daily-cap failures as a resumable notice; retain stored audit.
    info = st.get("error_info") or {}
    message = info.get("message") or st.get("error") or ""
    if (not st.get("busy") and (message.startswith("Бюджет запуска:") or
            (message.startswith("Бюджет моделей:") and "доступный дневной предел" in message))):
        from .llm_control import config
        cfg = config()
        key = "run_limit_rub" if message.startswith("Бюджет запуска:") else "daily_limit_rub"
        if cfg[key] is None:
            out["error"] = "Внутренний денежный предел снят. Сохранённый шаг можно повторить; доступность моделей проверит шлюз"
            out["error_info"] = {**info, "code": "budget_unblocked", "message": out["error"], "hint": ""}
    g = st.get("g") or {}
    if g:
        out["graph_stage"] = {k: g.get(k) for k in ("graph", "order", "levels", "graph_issues", "tfs", "parsed", "extra", "timings")}
    return out


def _log(st: dict, who: str, what: str) -> None:
    with _save_lock:
        st.setdefault("logs", {}).setdefault(st.get("busy") or "другое", []).append(
            {"t": round(time.time() - st["job_t0"], 1), "who": who, "what": what})
        _save(st)


def _job(st: dict, what: str, fn) -> None:
    """Фоновая задача шага: busy → fn(st, gw) → сохранение; ошибка — в st["error"], шаг можно повторить."""
    with _save_lock:
        if st.get("busy"):
            raise RuntimeError(f"агент ещё работает: {st['busy']}")
        st.update(busy=what, error=None, error_info=None, job_t0=time.time(), queued=_lock.locked())
        st.setdefault("logs", {})[what] = []
        _save(st)

    def work():
        with _lock:
            st["queued"] = False
            gw = None
            try:
                gw = _gw(st["id"])
                fn(st, gw)
            except Exception as e:  # noqa: BLE001 — показать методисту, а не уронить сервис
                from .errors import describe
                _, payload = describe(e)
                info = payload["error"]
                info["id"] = secrets.token_hex(4)
                info["retry_step"] = what
                st["error_info"] = info
                st["error"] = info["message"] + ". " + info["hint"] + " (" + info["id"] + ")"
                st.setdefault("trace", []).append(traceback.format_exc()[-2000:])
            finally:
                spent = round(getattr(gw, "spent_rub", 0.0) or 0.0, 2)
                st["cost"] = round(st.get("cost", 0) + spent, 2)
                st.setdefault("timings", {})[what] = round(time.time() - st["job_t0"], 1)
                st["busy"] = None
                _save(st)

    threading.Thread(target=work, daemon=True).start()


# ---------------------------------------------------------------- шаги

def start(text: str, files: list[tuple[bytes, str]] | None = None) -> dict:
    text = (text or "").strip()
    if len(text) < 15:
        raise ValueError("опишите задачу подробнее: направление, для кого, объём")
    if len(text) > 6000:
        raise ValueError("запрос длиннее 6000 символов — сократите, образцы приложите файлами")
    sid = secrets.token_hex(6)
    st = {"id": sid, "created": time.strftime("%Y-%m-%d %H:%M:%S"), "text": text, "answers": {}, "step": "req",
          "attachments": [], "logs": {}, "edits": [], "cost": 0.0, "busy": None, "error": None}
    d = _dir(sid) / "ref"
    for i, (data, name) in enumerate(files or []):
        name = Path(name or f"file{i}").name
        if Path(name).suffix.lower() not in (".docx", ".pdf", ".txt", ".md"):
            raise ValueError(f"{name}: нужен .docx, .pdf или .txt")
        if len(data) > 15 * 1024 * 1024:
            raise ValueError(f"{name}: файл больше 15 МБ")
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{i}_{name}").write_bytes(data)
        st["attachments"].append({"name": name, "path": str(d / f"{i}_{name}")})
    with _mem_lock:
        _mem[sid] = st
    _job(st, "graph", _do_graph)
    return st


def _do_graph(st: dict, gw) -> None:
    from dataclasses import asdict
    from .norm_check import check_text
    from .pipeline import stage_graph
    if st["attachments"] and "reference" not in st:
        from .attachments import analyze_all
        from .requirements_context import hints_from
        _log(st, "код", f"Образцы: {', '.join(a['name'] for a in st['attachments'])} — текст, структура, арифметика плана, приказы")
        ref = analyze_all([(Path(a["path"]), a["name"]) for a in st["attachments"]])
        st["reference"] = ref
        st["hints"] = hints_from(ref)
        kinds = "; ".join(f"{f['name']} — {f['kind']}" for f in ref["files"])
        _log(st, "код", f"Образцы: {kinds}; замечаний — {sum(len(f['issues']) for f in ref['files'])}"
                        + (f", коды ПС: {', '.join(ref['ps_codes'])}" if ref.get("ps_codes") else ""))
    if st.get("reference"):
        from .requirements_context import hints_from
        st["hints"] = hints_from(st["reference"])
    st["request_issues"] = [asdict(i) for i in check_text(st["text"], "запрос")]
    _log(st, "модель", "Разбор запроса: тип, объём, аудитория, уровень, форма, аттестация (код отбрасывает то, чего нет в тексте)")
    answers = st["answers"] or None
    g = stage_graph(st["text"], answers=answers, gateway=gw, hints=st.get("hints"))
    st["parsed"], st["extra"] = g.get("parsed"), g.get("extra")
    if g["stage"] == "questions":
        st.update(step="ask", questions=[{"field": m, "label": FIELD_RU.get(m, m), "text": q}
                                         for m, q in zip(g["missing"], g["questions"])],
                  unrealistic_goal=(g.get("extra") or {}).get("unrealistic_goal"))
        _log(st, "код", f"Не хватает сведений: {', '.join(FIELD_RU.get(m, m) for m in g['missing'])} — вопросы методисту")
        return
    if g.get("tfs"):
        ps = sorted({t["ps_code"] for t in g["tfs"]})
        _log(st, "база", f"Профстандарты {', '.join(ps)}: трудовых функций — {len(g['tfs'])}")
    _log(st, "модель", f"Граф знаний: понятий — {len(g['graph']['nodes'])}, связей «требует» — {len(g['graph']['edges'])}")
    _log(st, "код", "Граф проверен: циклы и ссылки в никуда убраны, порядок изучения построен")
    st.update(step="graph", g=g)


def answer(sid: str, answers: dict) -> dict:
    st = _need(sid)
    clean = {str(k)[:60]: str(v).strip()[:500] for k, v in (answers or {}).items() if str(v).strip()}
    if st.get("step") not in ("ask", "req"):
        raise ValueError("Ответы принимаются только на шаге уточнений")
    if not clean:
        raise ValueError("ответьте хотя бы на один вопрос")
    st["answers"].update(clean)
    _job(st, "graph", _do_graph)
    return st


def confirm_graph(sid: str, graph: dict | None = None) -> dict:
    """✋ методист подтвердил граф (можно с правками: убрать/добавить понятия и связи)."""
    from .models import KnowledgeGraph
    st = _need(sid)
    if st.get("step") != "graph":
        raise ValueError("Подтвердить граф можно только на шаге графа")
    if not st.get("g"):
        raise ValueError("граф ещё не построен")
    if graph:
        g = KnowledgeGraph.model_validate(graph)
        ids = {n.id for n in g.nodes}
        if len(g.nodes) < 2:
            raise ValueError("в графе должно остаться хотя бы два понятия")
        g.edges = [e for e in g.edges if e.src in ids and e.dst in ids and e.src != e.dst]
        st["g"]["graph"] = g.model_dump()
        st["graph_edited"] = True
    _job(st, "frame", _do_frame)
    return st


def _do_frame(st: dict, gw) -> None:
    from .pipeline import stage_frame
    g = st["g"]
    _log(st, "модель", "Каркас: цель, задачи, результаты обучения (знать/уметь/владеть), модули и темы")
    f = stage_frame(st["text"], answers=st["answers"] or None, graph=g["graph"], tfs=g["tfs"], gateway=gw, hints=st.get("hints"))
    if f.get("stage") != "frame":
        raise RuntimeError("каркас не собран: " + "; ".join(i.get("message", "") for i in f.get("issues") or [])[:300])
    res = {"request": st["text"], "answers": st["answers"], "assumptions": list((g.get("extra") or {}).get("to_confirm") or []),
           "auto_confirmed": [], "approval_status": "graph_approved", "reference": st.get("reference"), "request_issues": st.get("request_issues") or [],
           "confirmed": ["граф знаний подтверждён методистом" + (" (с правками)" if st.get("graph_edited") else "")]}
    assemble(res, g, f, st.get("hints"))
    _log(st, "код", f"Часы разложены до часа: {res['hours_total']} ч, занятий в календаре — {len(res['calendar'])}; "
                    f"порядок тем по графу; ТФ — только из базы")
    export(res, st["id"], OUT, gw, slides=False)
    st.update(step="frame", res=res)
    _write_json(st)
    _log(st, "код", "program.docx по шаблону АЦР — черновик каркаса для просмотра")


def save_frame(sid: str, edits: dict) -> dict:
    from .frame_edit import revise
    st = _need(sid)
    if st.get("step") != "frame" or not st.get("res") or st["res"].get("content"):
        raise ValueError("Редактировать каркас можно до сборки комплекта")
    candidate = revise(st["res"], edits)
    export(candidate, sid, OUT, slides=False)
    st["res"] = candidate
    _write_json(st)
    _save(st)
    return st


def approve_frame(sid: str, renames: dict | None = None) -> dict:
    """✋ методист утвердил каркас (можно переименовать темы и модули). Только после этого — содержание."""
    st = _need(sid)
    res = st.get("res")
    if not res or st.get("step") not in ("frame", "kit"):
        raise ValueError("Утвердить каркас можно только до завершения сборки комплекта")
    from .frame_edit import revise
    res = revise(res, {"renames": renames or {}})
    st["res"] = res
    res["approval_status"] = "frame_approved"
    res.setdefault("confirmed", []).append("каркас утверждён методистом" + (" (с правками названий)" if renames else ""))
    _job(st, "kit", _do_kit)
    return st


def _do_kit(st: dict, gw) -> None:
    from .content import build_content
    from copy import deepcopy
    res = deepcopy(st["res"])
    st["step"] = "kit"
    res["content"] = build_content(res, gateway=gw, on_event=lambda who, what: _log(st, who, what))
    export(res, st["id"], OUT, gw, slides=True, on_event=lambda who, what: _log(st, who, what))
    st["res"] = res
    sl = res.get("slides") or {}
    if sl.get("slides_total"):
        _log(st, "модель", f"Слайды: {sl['slides_total']} шт. — " + ", ".join(d["title"] for d in sl.get("decks", [])))
    _write_json(st)
    _log(st, "код", "Сборка: program.docx, kit.docx, slides.pptx, tests.gift, program.json")
    st["step"] = "check"


def edit(sid: str, topic_id: str, title: str = "", note: str = "") -> dict:
    """Точечная правка: тема получает новую формулировку и/или пожелание — пересобирается только её содержание."""
    st = _need(sid)
    res = st.get("res") or {}
    if not res.get("content"):
        raise ValueError("правки — после сборки комплекта")
    if not any(t["id"] == topic_id for m in res["program"]["modules"] for t in m["topics"]):
        raise ValueError(f"нет темы {topic_id}")
    if not (title or "").strip() and not (note or "").strip():
        raise ValueError("укажите новое название темы или что изменить")

    def do(st, gw):
        from .content import edit_topic
        on = lambda who, what: _log(st, who, what)  # noqa: E731
        r = edit_topic(st["res"], topic_id, title=title, note=note, gateway=gw, on_event=on)
        decks = (st["res"].get("slides") or {}).get("decks") or []
        redo = any(topic_id in d.get("topics", []) for d in decks)
        export(st["res"], st["id"], OUT, gw, slides=redo, on_event=on)
        if not redo:
            _log(st, "код", "Слайды не затронуты — оставлены как были")
        _write_json(st)
        st["edits"].append({"topic_id": topic_id, "title": title, "note": note, **r["changed"]})
        _log(st, "код", f"Перевыгружено: program.docx, kit.docx, tests.gift{', slides.pptx' if redo else ''}")
        st["step"] = "edit"

    _job(st, "edit", do)
    return st


def _write_json(st: dict) -> None:
    (_dir(st["id"]) / "program.json").write_text(json.dumps(st["res"], ensure_ascii=False, indent=1, default=str),
                                                 encoding="utf-8")


def _need(sid: str) -> dict:
    st = get(sid)
    if not st:
        raise KeyError("сессия не найдена")
    if st.get("busy"):
        raise RuntimeError(f"агент ещё работает: {st['busy']}")
    return st


def retry(sid: str) -> dict:
    """Repeat only a failed approved step; never advance an approval gate."""
    st = _need(sid)
    step = (st.get("error_info") or {}).get("retry_step")
    if not st.get("error") or step not in ("graph", "frame", "kit"):
        raise ValueError("Нет прерванного шага для повтора; правку темы отправьте заново")
    if step == "frame" and not st.get("g"):
        raise ValueError("Сначала подтвердите построенный граф")
    if step == "kit" and (st.get("res") or {}).get("approval_status") != "frame_approved":
        raise ValueError("Сначала утвердите каркас")
    _job(st, step, {"graph": _do_graph, "frame": _do_frame, "kit": _do_kit}[step])
    return st
