"""Веб-сервис агента (порт 8000).

Запуск:  uvicorn app.main:app --host 0.0.0.0 --port 8000
  /            — интерфейс методиста «Сценарий»: запрос → вопросы → граф ✋ → каркас ✋ → комплект → самопроверка →
                 точечные правки → выгрузка (API /api/s/*, app/session.py)
  /api/run     — единая точка входа для автоматической проверки (app/run.py)
"""
from __future__ import annotations

import tempfile
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field
from typing import Literal

from . import hours as H
from .models import Module, Program, ProgramType, Topic
from .norm_check import check_text, docx_text
from .parse_rules import extract
from .reference_check import check_docx

app = FastAPI(title="Агент образовательных программ", version="1.1.0",
              description="Методист описывает задачу — агент собирает программу ПК/ОРП по шаблону АЦР и комплект материалов. "
                          "Единая точка входа: POST /api/run. Ошибки — {error: {code, message, hint}} (app/errors.py).")
from .errors import ApiError, check_file, check_text as check_request  # noqa: E402
from . import errors as _errors  # noqa: E402
_errors.install(app)
STATIC = Path(__file__).resolve().parent / "static"

QUESTIONS = {
    "program_type": "Какой это тип программы: повышение квалификации (для специалистов, с профстандартом) "
                    "или общеразвивающая (например, для школьников)?",
    "hours": "Какой общий объём программы в академических часах?",
    "audience": "Кто слушатели: возраст или должность, где работают или учатся?",
    "entry_level": "Какой входной уровень слушателей: с нуля, есть базовые навыки или опыт работы в этой сфере?",
    "form": "Какая форма обучения: очная, очно-заочная, заочная, с дистанционными технологиями?",
    "final_attestation": "Как будет проходить итоговая аттестация: экзамен, зачёт, защита проекта, тест?",
}


def _kb():
    try:
        from .kb import KB
        return KB()
    except Exception:
        return None


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8")


@app.get("/review", response_class=HTMLResponse)
def review() -> str:
    """Статический маршрут проверки без вызовов моделей."""
    return (STATIC / "review.html").read_text(encoding="utf-8")


@app.get("/health")
def health() -> dict:
    """Живость сервиса и готовность опор: база знаний, ключ шлюза, ключ поиска (сами ключи не показываются)."""
    kb = _kb()
    try:
        kb_ok = bool(kb and kb.stats())
    except Exception:  # noqa: BLE001
        kb_ok = False
    from .llm import _env as llm_env
    from .search import _env as search_env
    def ok(f) -> bool:
        try:
            f()
            return True
        except Exception:  # noqa: BLE001
            return False
    return {"status": "ok", "kb": kb_ok, "llm_key": ok(llm_env), "search_key": ok(search_env)}


@app.get("/api/status")
def status() -> dict:
    kb = _kb()
    return {"kb": kb.stats() if kb else None, "version": app.version}


class RequestIn(BaseModel):
    text: str


@app.post("/api/request/parse")
def parse_request(body: RequestIn) -> dict:
    """Шаги 2–4 (без LLM): извлечь параметры, выбрать шаблон, сформулировать уточняющие вопросы."""
    p = extract(body.text)
    missing = p.missing()
    note = None   # реалистичность цели оценивает модель (/api/request/analyze → extra.unrealistic_goal), не список фраз
    return {"parsed": p.model_dump(by_alias=True), "template": p.program_type, "missing": missing,
            "questions": [QUESTIONS[m] for m in missing][:5], "note": note,
            "norm_issues": [asdict(i) for i in check_text(body.text)]}


@app.post("/api/request/analyze")
def analyze_request(body: RequestIn) -> dict:
    """Шаги 2–6 с GigaChat: разбор запроса (модель предлагает, код проверяет) → вопросы → поиск профстандартов по выжимке."""
    from .request_llm import parse_request, search_text
    p, extra = parse_request(body.text)
    missing = p.missing()
    res = {"parsed": p.model_dump(by_alias=True), "template": p.program_type, "missing": missing,
           "questions": [QUESTIONS[m] for m in missing][:5], "extra": extra,
           "norm_issues": [asdict(i) for i in check_text(body.text)], "ps": [], "tf": []}
    if p.program_type != ProgramType.ORP:            # ОРП — без профстандартов
        kb = _kb()
        if kb:
            tfs = kb.search(search_text(body.text, extra), k=10)
            res["ps"], res["tf"] = type(kb).ps_ranking(tfs)[:8], tfs[:10]
    return res


class GraphIn(BaseModel):
    text: str
    answers: str | None = None


@app.post("/api/graph")
def api_graph(body: GraphIn) -> dict:
    """Шаги 2–6 + граф знаний. Если данных не хватает — вопросы методисту."""
    from .pipeline import stage_graph
    return stage_graph(body.text, answers=body.answers)


class FrameIn(BaseModel):
    text: str
    answers: str | None = None
    graph: dict
    tfs: list[dict] = []


@app.post("/api/frame")
def api_frame(body: FrameIn) -> dict:
    """Шаг 7: каркас по подтверждённому методистом графу."""
    from .pipeline import stage_frame
    return stage_frame(body.text, answers=body.answers, graph=body.graph, tfs=body.tfs)


class HoursIn(BaseModel):
    text: str
    topics: list[str] = []   # названия тем по порядку; веса пока равные (их даст модель)


@app.post("/api/hours/plan")
def hours_plan(body: HoursIn) -> dict:
    """Шаг 7 (часть, которую делает код): разложить часы по темам и видам работы, построить график, проверить."""
    p = extract(body.text)
    if not p.hours:
        raise HTTPException(400, "в запросе не найден объём в часах")
    ptype = p.program_type or ProgramType.PK
    titles = body.topics or [f"Тема {i}" for i in range(1, 7)]
    mod = Module(id="1", title=p.title or "Модуль 1",
                 topics=[Topic(id=f"1.{i}", title=t) for i, t in enumerate(titles, 1)])
    modules, final, prof = H.allocate([mod], p.hours, ptype, p.form, p.hour_rules)
    prog = Program(request=p, program_type=ptype, title=p.title or "", modules=modules, final_attestation=final)
    cap = p.hour_rules.lesson_hours or p.hour_rules.max_hours_per_day or prof["max_per_day"]
    per_week = p.hour_rules.lessons_per_week or (7 if p.hour_rules.internship else 5)
    cal = H.build_calendar(prog, cap, p.hour_rules.lesson_hours, days_per_week=per_week)
    issues = H.validate(prog, sessions=cal, max_per_day=cap, days_per_week=per_week)
    return {"profile": prof, "plan": [{"id": t.id, "title": t.title, **t.hours.model_dump(), "total": t.hours.total,
                                       "online": t.online_hours} for t in modules[0].topics],
            "final_attestation": final.total, "total": prog.hours.total,
            "calendar": [asdict(s) for s in cal], "issues": [asdict(i) for i in issues]}


@app.post("/api/reference/check")
async def reference_check(file: UploadFile = File(...)) -> dict:
    """Шаг 1: проверить арифметику учебного плана и ссылки на нормативку в приложенной программе (.docx)."""
    if not file.filename.lower().endswith(".docx"):
        raise HTTPException(400, "нужен файл .docx")
    with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tmp:
        tmp.write(await file.read())
    try:
        issues = check_docx(tmp.name) + check_text(docx_text(tmp.name), file.filename)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return {"file": file.filename, "issues": [asdict(i) for i in issues]}


@app.get("/api/ps/search")
def ps_search(q: str, k: int = 10) -> dict:
    """Шаг 6: гибридный поиск трудовых функций (по словам + по смыслу), только действующие стандарты."""
    kb = _kb()
    if not kb:
        raise HTTPException(503, "база знаний не загружена (data/kb.sqlite)")
    res = kb.search(q, k=k)
    return {"query": q, "ps": type(kb).ps_ranking(res)[:8], "tf": res[:k]}


class RunIn(BaseModel):
    text: str = ""
    mode: Literal["methodist", "batch_draft"] = "batch_draft"   # кейс: единый эндпоинт для проверки на наборе запросов
    action: Literal["start", "status", "answers", "confirm_graph", "approve_frame", "retry"] = "start"
    session_id: str | None = None
    graph: dict | None = None
    renames: dict[str, str] = Field(default_factory=dict)
    answers: str | dict | None = None   # ответы методиста на уточняющие вопросы, если есть
    auto: bool = False                   # False — при нехватке данных вернуть уточняющие вопросы; True — допущения в отчёте
    attachments: list[dict] = []         # референсы: [{"name": "образец.docx", "content_base64": "..."}] (.docx, .pdf, .txt)
    content: bool = True                 # True — сразу и содержание комплекта (лекции, задания, тесты, литература, GIFT)


@app.post("/api/run")
def api_run(body: RunIn) -> dict:
    """ЕДИНАЯ ТОЧКА ВХОДА: запрос методиста → каркас программы + файлы (.docx по шаблону АЦР, JSON).

    По умолчанию (mode=batch_draft) — один запрос → полный результат для проверки на наборе запросов (кейс: «решение
    вызывается через единый API-эндпоинт, чтобы его можно было проверить на наборе тестовых запросов»). Результат —
    неутверждённый черновик (approval_status=draft_unapproved, auto_confirmed и «Лист проверки»); при нехватке данных
    (auto=false) — уточняющие вопросы. mode=methodist — сессия с подтверждениями графа и каркаса методистом
    (action=start/status/answers/confirm_graph/approve_frame/retry), как в интерфейсе.
    Схема входных данных доступна в /docs."""
    from .run import run
    import base64
    import binascii
    if body.action != "start":                 # действия сессии методиста — по session_id
        from . import session as S
        if not body.session_id:
            raise ApiError(400, "bad_request", "Нужен session_id", "используйте id из ответа start")
        if body.action == "status":
            return s_get(body.session_id)
        if body.action == "retry":
            return _sess_call(S.retry, body.session_id)
        if body.action == "answers":
            if not isinstance(body.answers, dict):
                raise ApiError(400, "bad_request", "answers должен быть объектом")
            return _sess_call(S.answer, body.session_id, body.answers)
        if body.action == "confirm_graph":
            return _sess_call(S.confirm_graph, body.session_id, body.graph)
        return _sess_call(S.approve_frame, body.session_id, body.renames)
    text = check_request(body.text)
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for i, a in enumerate(body.attachments):
            name = Path(a.get("name") or f"file{i}.txt").name
            encoded = a.get("content_base64") or ""
            if not isinstance(encoded, str) or len(encoded) > ((_errors.MAX_FILE + 2) // 3) * 4:
                raise ApiError(413, "bad_attachment", "Вложение превышает допустимый размер")
            try:
                data = base64.b64decode(a.get("content_base64") or "", validate=True)
            except (binascii.Error, ValueError):
                raise ApiError(400, "bad_attachment", f"{name}: content_base64 — не base64", "закодируйте файл в base64 целиком")
            check_file(name, data)
            path = Path(tmp) / f"{i}_{name}"
            path.write_bytes(data)
            files.append((path, name))
        if body.mode == "methodist":
            from . import session as S
            return _sess_call(S.start, text, [(path.read_bytes(), name) for path, name in files])
        return run(text, answers=body.answers, auto=body.auto, content=body.content, attachments=files)


@app.post("/api/run/upload")
async def api_run_upload(text: str = Form(...), answers: str | None = Form(None), auto: bool = Form(False),
                         content: bool = Form(True), mode: Literal["methodist", "batch_draft"] = Form("batch_draft"), files: list[UploadFile] = File(default=[])) -> dict:
    """То же, что /api/run, но multipart/form-data: text, answers (строка или JSON), auto, content, files (.docx/.pdf/.txt)."""
    import json as _json
    from .run import run
    try:
        ans = _json.loads(answers) if answers and answers.strip().startswith("{") else answers
    except ValueError:
        ans = answers
    text = check_request(text)
    with tempfile.TemporaryDirectory() as tmp:
        saved = []
        for i, f in enumerate(files):
            name = Path(f.filename or f"file{i}").name
            data = await f.read(_errors.MAX_FILE + 1)
            check_file(name, data)
            path = Path(tmp) / f"{i}_{name}"
            path.write_bytes(data)
            saved.append((path, name))
        if mode == "methodist":
            from . import session as S
            return _sess_call(S.start, text, [(path.read_bytes(), name) for path, name in saved])
        return run(text, answers=ans, auto=auto, content=content, attachments=saved)


@app.get("/api/files/{rid}/{name}")
def api_files(rid: str, name: str):
    """Файлы прогона: program.docx, program.json."""
    from .run import OUT
    if not rid.isalnum() or name not in ("program.docx", "program.json", "kit.docx", "tests.gift", "slides.pptx"):
        raise HTTPException(404)
    path = OUT / rid / name
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, filename=f"{rid}_{name}")


# ---------------------------------------------------------------- сессия методиста (интерфейс «Сценарий»)

@app.get("/api/skills")
def skills() -> list[dict]:
    """Навыки агента (skills/*/SKILL.md): инструкции шагов, которые выполняет модель; проверки — кодом."""
    from .skills import list_skills
    return list_skills()


@app.get("/api/examples")
def examples() -> list[dict]:
    """Демонстрационный запрос для знакомства с интерфейсом."""
    return [{
        "id": "Основы Python",
        "request": "Составь очную общеразвивающую программу «Основы Python» на 16 часов для подростков с нуля. "
                   "Практики не меньше половины, по 2 часа 2 раза в неделю. Итог — защита проекта.",
        "answers": None,
    }]


def _sess_call(fn, *a, **k) -> dict:
    from . import session as S
    try:
        return S.public(fn(*a, **k))
    except (_errors.LimitExceeded, _errors.GatewayError):
        raise
    except KeyError as e:
        raise HTTPException(404, str(e).strip("'"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@app.post("/api/s/start")
async def s_start(text: str = Form(...), files: list[UploadFile] = File(default=[])) -> dict:
    """Шаг 1: запрос и образцы (.docx/.pdf/.txt). Дальше агент работает в фоне — опрашивайте GET /api/s/{id}."""
    from . import session as S
    text = check_request(text)
    data = [(await f.read(_errors.MAX_FILE + 1), f.filename or "file") for f in files if f.filename]
    for d, n in data:
        check_file(n, d)
    return _sess_call(S.start, text, data)


@app.get("/api/s/{sid}")
def s_get(sid: str, lite: bool = False) -> dict:
    """Состояние сессии; lite=1 — только статус и журнал (для опроса, пока агент работает)."""
    from . import session as S
    st = S.get(sid)
    if not st:
        raise HTTPException(404, "сессия не найдена")
    if lite:
        return {k: st.get(k) for k in ("id", "step", "busy", "queued", "error", "error_info", "logs", "cost", "timings")}
    return S.public(st)


class AnswersIn(BaseModel):
    answers: dict[str, str]


@app.post("/api/s/{sid}/answers")
def s_answers(sid: str, body: AnswersIn) -> dict:
    """Шаг 2: ответы на уточняющие вопросы {«Объём»: «72 часа», …}."""
    from . import session as S
    return _sess_call(S.answer, sid, body.answers)


class GraphConfirmIn(BaseModel):
    graph: dict | None = None     # граф с правками методиста; None — как предложил агент


@app.post("/api/s/{sid}/graph")
def s_graph(sid: str, body: GraphConfirmIn) -> dict:
    """Шаг 3 ✋: методист подтверждает граф знаний → каркас."""
    from . import session as S
    return _sess_call(S.confirm_graph, sid, body.graph)


class FrameEditIn(BaseModel):
    edits: dict


@app.post("/api/s/{sid}/frame/save")
def s_frame_save(sid: str, body: FrameEditIn) -> dict:
    from . import session as S
    return _sess_call(S.save_frame, sid, body.edits)


class FrameApproveIn(BaseModel):
    renames: dict[str, str] = {}  # {«2.3»: «новое название темы», «2»: «новое название модуля»}


@app.post("/api/s/{sid}/frame")
def s_frame(sid: str, body: FrameApproveIn) -> dict:
    """Шаг 4 ✋: методист утверждает каркас → содержание комплекта (только после утверждения)."""
    from . import session as S
    return _sess_call(S.approve_frame, sid, body.renames)


class EditIn(BaseModel):
    topic_id: str
    title: str = ""
    note: str = ""


@app.post("/api/s/{sid}/edit")
def s_edit(sid: str, body: EditIn) -> dict:
    """Шаг 7: точечная правка темы — пересобирается только её содержание, затем повторные проверки и выгрузка."""
    from . import session as S
    return _sess_call(S.edit, sid, body.topic_id, body.title, body.note)


@app.post("/api/s/{sid}/retry")
def s_retry(sid: str) -> dict:
    """Повторить прерванный шаг, сохраняя подтверждения и результаты сессии."""
    from . import session as S
    return _sess_call(S.retry, sid)
