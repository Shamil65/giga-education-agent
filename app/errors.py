"""Ошибки API в одном формате: {"error": {"code", "message", "hint"}} + HTTP-статус. Сбой не превращается в «500 без
объяснения»: методист и автоматическая проверка видят, что случилось и что делать.

| Ситуация                                            | Статус | code              |
|-----------------------------------------------------|--------|-------------------|
| пустой или слишком длинный запрос                   | 400    | bad_request       |
| вложение не .docx/.pdf/.txt, битый base64, > 15 МБ  | 400/413| bad_attachment    |
| дневной лимит шлюза 100 ₽ / 3-й параллельный запрос | 429    | llm_limit         |
| шлюз LLM недоступен (нет ключа, сеть, таймаут, 5xx) | 503    | llm_unavailable   |
| непредвиденная ошибка                               | 500    | internal (+ id в logs/errors.log) |

Частичные сбои внутри шагов (поиск недоступен, рецензент не ответил, книга не найдена) запрос не роняют: агент
продолжает в запасном режиме и пишет замечание в issues — это видно в «Листе проверки» и в JSON.
"""
from __future__ import annotations

import json
import time
import traceback
import uuid
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from .model_policy import ModelPolicyError
from fastapi.responses import JSONResponse

from .llm import GatewayError, LimitExceeded

LOG = Path(__file__).resolve().parent.parent / "logs" / "errors.log"
MAX_TEXT = 20000
MAX_FILE = 15 * 1024 * 1024
EXTS = (".docx", ".pdf", ".txt", ".md")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.status, self.code, self.message, self.hint = status, code, message, hint


def body(code: str, message: str, hint: str = "", **extra) -> dict:
    return {"error": {"code": code, "message": message, "hint": hint, **extra}}


def check_text(text: str | None) -> str:
    t = (text or "").strip()
    if not t:
        raise ApiError(400, "bad_request", "пустой запрос", "опишите программу: тип, объём, аудиторию, тему")
    if len(t) > MAX_TEXT:
        raise ApiError(400, "bad_request", f"запрос длиннее {MAX_TEXT} символов",
                       "сократите текст, а прошлую программу или ТЗ приложите файлом")
    return t


def check_file(name: str, data: bytes) -> None:
    if Path(name).suffix.lower() not in EXTS:
        raise ApiError(400, "bad_attachment", f"{name}: формат не поддерживается", "приложите .docx, .pdf или .txt")
    if len(data) > MAX_FILE:
        raise ApiError(413, "bad_attachment", f"{name}: больше 15 МБ", "сократите файл или приложите только нужные разделы")


def _log(rid: str, request: Request, exc: Exception) -> None:
    try:
        LOG.parent.mkdir(exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"id": rid, "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "path": request.url.path,
                                "error": repr(exc)[:500], "trace": traceback.format_exc()[-3000:]}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def describe(exc: Exception) -> tuple[int, dict]:
    if isinstance(exc, ModelPolicyError):
        return 503, body("model_policy", str(exc), "Проверьте HTTPS-адрес шлюза и идентификаторы моделей в настройках.")
    if isinstance(exc, LimitExceeded):
        return 429, body("llm_limit", str(exc), "Шаг сохранён. Проверьте указанное ограничение: квоту шлюза или бюджет отдельного запуска. После увеличения квоты можно повторить шаг.")
    if isinstance(exc, GatewayError):
        return 503, body("llm_unavailable", "Не получен ответ шлюза моделей", "Шаг сохранён. Проверьте доступность шлюза и повторите шаг позже.")
    return 500, body("internal", "Шаг не завершён из-за внутренней ошибки", "Предыдущие результаты сохранены. Сообщите идентификатор ошибки сопровождающему.")


def install(app: FastAPI) -> None:
    @app.exception_handler(HTTPException)
    async def _http(request: Request, exc: HTTPException):
        code = {400: "bad_request", 404: "not_found", 409: "state_conflict", 413: "bad_attachment"}.get(exc.status_code, "http_error")
        return JSONResponse(body(code, str(exc.detail), "Проверьте параметры и текущий шаг сессии"), status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        fields = [".".join(map(str, e["loc"])) for e in exc.errors()]
        return JSONResponse(body("validation_error", "Некорректные поля: " + ", ".join(fields), "Сверьте типы и обязательные поля со схемой /docs"), status_code=422)

    @app.exception_handler(ModelPolicyError)
    async def _policy(request: Request, exc: ModelPolicyError):
        status, data = describe(exc)
        return JSONResponse(data, status_code=status)

    @app.exception_handler(ApiError)
    async def _api(request: Request, exc: ApiError):
        return JSONResponse(body(exc.code, exc.message, exc.hint), status_code=exc.status)

    @app.exception_handler(LimitExceeded)
    async def _limit(request: Request, exc: LimitExceeded):
        status, data = describe(exc)
        return JSONResponse(data, status_code=status)

    @app.exception_handler(GatewayError)
    async def _gw(request: Request, exc: GatewayError):
        return JSONResponse(body("llm_unavailable", f"LLM-шлюз недоступен: {exc}",
                                 "повторите через минуту; проверьте /health (llm_key) и OPENAI_API_KEY / OPENAI_BASE_URL"),
                            status_code=503)

    @app.exception_handler(Exception)
    async def _other(request: Request, exc: Exception):
        rid = uuid.uuid4().hex[:8]
        _log(rid, request, exc)
        return JSONResponse(body("internal", "Внутренняя ошибка; предыдущие результаты сохранены",
                                 f"подробности в logs/errors.log по id {rid}", id=rid), status_code=500)
