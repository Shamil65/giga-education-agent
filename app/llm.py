"""Клиент LLM-шлюза (OpenAI-совместимый API).

Ограничения шлюза (памятка): ≤2 одновременных запроса, 100 ₽/сутки на команду, max_tokens ≤ 4096,
таймаут 120 с, без stream; 429 — при третьем одновременном запросе и при исчерпании дневного лимита.
Рассуждающим моделям нужен max_tokens ≥ 1000, иначе content = null.

Здесь: семафор на 2 запроса, повторы при 429/5xx, учёт токенов и рублей (logs/llm_usage.jsonl),
json_call() — ответ строго по pydantic-схеме с одним повтором при ошибке.
Шлюз и ключ задаются переменными окружения OPENAI_BASE_URL и OPENAI_API_KEY.
"""
from __future__ import annotations

import json
import uuid
import datetime as dt
from . import llm_control as control
from .model_policy import check_gateway, check_model, CHAT_MODELS
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

ROOT = Path(__file__).resolve().parent.parent
USAGE_LOG = ROOT / "logs" / "llm_usage.jsonl"
RAW_LOG = ROOT / "logs" / "llm_raw.jsonl"      # сырые ответы моделей — для разбора отказов и сбоев формата

MODEL_CHAT = os.environ.get("MODEL_CHAT", "")      # пусто → выбирается по /models (содержит «pro», не reasoning)
MODEL_REASON = os.environ.get("MODEL_REASON", "")  # пусто → выбирается по /models (содержит «reason»)
MODEL_EMBED = os.environ.get("MODEL_EMBED", "ai-sage/Giga-Embeddings-instruct-3B")

# ₽ за 1 млн токенов (вход, выход) — со страницы «LLM для команды», 18.10.2026.
# Для другой модели можно задать PRICE_<МОДЕЛЬ>="вход,выход" в окружении.
PRICES: dict[str, tuple[float, float]] = {
    "GigaChat/GigaChat-3-Pro": (73.03, 176.39),
    "ai-sage/GigaChat3.5-432B-A28B-Reasoning": (96.22, 288.60),
    "ai-sage/Giga-Embeddings-instruct-3B": (32.22, 0.0),
}

T = TypeVar("T", bound=BaseModel)


def _model_of(ann) -> type[BaseModel] | None:
    """Вложенная модель в аннотации поля (Model, list[Model], Model | None)."""
    import typing
    for a in (ann, *typing.get_args(ann)):
        if isinstance(a, type) and issubclass(a, BaseModel):
            return a
        for b in typing.get_args(a):
            if isinstance(b, type) and issubclass(b, BaseModel):
                return b
    return None


def json_template(schema: type[BaseModel], indent: int = 2) -> str:
    """Шаблон ответа «"поле": <тип> — описание» вместо JSON Schema; вложенные объекты показываются полями."""
    pad = " " * indent
    lines = ["{"]
    for name, f in schema.model_fields.items():
        ann = str(f.annotation).replace("typing.", "")
        sub = _model_of(f.annotation)
        desc = f" — {f.description}" if f.description else ""
        if sub is not None and "list" in ann:
            lines.append(f'{pad}"{name}": [  // список объектов{desc}')
            lines.append(pad + "  " + json_template(sub, indent + 4).replace("\n", "\n" + pad + "  ") + ", ...")
            lines.append(pad + "]")
        elif sub is not None:
            lines.append(f'{pad}"{name}": ' + json_template(sub, indent + 2) + desc)
        else:
            typ = ("список строк" if "list" in ann else "целое число или null" if "int" in ann
                   else "число" if "float" in ann else "строка или null")
            lines.append(f'{pad}"{name}": <{typ}>{desc}')
    lines.append(" " * (indent - 2) + "}")
    return "\n".join(lines)


def unwrap_json(text: str, schema: type[BaseModel]) -> dict:
    """Достать JSON-объект из ответа модели: убрать ```, текст вокруг, обёртку {"description", "properties": {...}}."""
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    if "{" not in raw:
        raise ValueError("в ответе нет JSON-объекта")
    raw = raw[raw.index("{"):raw.rindex("}") + 1]
    obj = json.loads(raw)
    fields = set(schema.model_fields)
    for _ in range(2):   # обёртка может быть вложенной
        if isinstance(obj, dict) and not (fields & set(obj)) and isinstance(obj.get("properties"), dict):
            obj = obj["properties"]
    if isinstance(obj, dict):   # значения вида {"type": ..., "value": X} → X
        obj = {k: (v["value"] if isinstance(v, dict) and "value" in v and k in fields else v) for k, v in obj.items()}
    if not isinstance(obj, dict) or not (fields & set(obj)):
        raise ValueError("в JSON нет ни одного ожидаемого поля")
    return obj


class GatewayError(RuntimeError):
    """Шлюз LLM недоступен или отклонил запрос (сеть, таймаут, HTTP-ошибка). API отвечает 503 с подсказкой (app/errors.py)."""


LimitExceeded = control.BudgetStop


def _env() -> tuple[str, str]:
    key, base = os.environ.get("OPENAI_API_KEY"), os.environ.get("OPENAI_BASE_URL")
    if not (key and base):
        raise GatewayError("Задайте OPENAI_API_KEY и OPENAI_BASE_URL")
    return key, check_gateway(base)


def price(model: str) -> tuple[float, float] | None:
    env = os.environ.get("PRICE_" + re.sub(r"\W+", "_", model.split("/")[-1]).upper())
    if env:
        a, _, b = env.partition(",")
        return float(a), float(b or a)
    return PRICES.get(model)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise GatewayError("Шлюз вернул перенаправление; запрос остановлен")


_OPENER = urllib.request.build_opener(_NoRedirect())


class Gateway:
    _sem = threading.BoundedSemaphore(2)   # общий на процесс: шлюз даёт 2 одновременных запроса

    def __init__(self, budget_rub: float | None = None, *, purpose: str = "production", run_id: str | None = None):
        self.key, self.base = _env()
        cfg = control.config()
        self.purpose = purpose
        self.run_id = run_id or uuid.uuid4().hex
        self.budget_rub = budget_rub if budget_rub is not None else cfg["test_run_limit_rub" if purpose == "test" else "run_limit_rub"]
        self.spent_rub = 0.0
        self.tokens = 0
        self._lock = threading.Lock()

    _models_cache: list[str] | None = None

    def models(self) -> list[str]:
        if Gateway._models_cache is None:
            req = urllib.request.Request(self.base + "/models", headers={"Authorization": f"Bearer {self.key}"})
            with _OPENER.open(req, timeout=30) as r:
                Gateway._models_cache = [m["id"] for m in json.loads(r.read().decode("utf-8")).get("data", [])]
        return Gateway._models_cache

    def resolve(self, kind: str = "chat") -> str:
        """Имя модели в шлюзе: из переменной окружения или по списку /models."""
        env = MODEL_CHAT if kind == "chat" else MODEL_REASON
        if env:
            return check_model(env)
        ids = [m for m in self.models() if m in CHAT_MODELS]
        if kind == "chat":
            cands = [m for m in ids if "giga" in m.lower() and "pro" in m.lower() and "reason" not in m.lower()
                     and "embed" not in m.lower()]
            cands = cands or [m for m in ids if "giga" in m.lower() and "embed" not in m.lower() and "reason" not in m.lower()]
        else:
            cands = [m for m in ids if "reason" in m.lower()]
        if not cands:
            raise RuntimeError(f"в /models нет подходящей модели ({kind}): {ids}")
        return cands[0]

    # -- низкий уровень
    def _post(self, path: str, body: dict, timeout: int = 125) -> dict:
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
        with self._sem, _OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def _call(self, path: str, body: dict, step: str) -> dict:
        check_model(body.get("model", ""), "embed" if path == "/embeddings" else "chat")
        # Один повтор после таймаута, 502–504 и неясного 429; суточный лимит (429 с признаками) — без повтора.
        for attempt in (1, 2):
            ticket = control.reserve(body, self.run_id, self.purpose, self.budget_rub,
                                     USAGE_LOG, price, step, attempt)
            t0 = time.time()
            control.event(kind="request", run_id=self.run_id, request_id=ticket[1],
                          step=step, attempt=attempt, model=body.get("model"), reserved=ticket[2])
            try:
                r = self._post(path, body)
            except urllib.error.HTTPError as e:
                message = e.read().decode("utf-8", "replace").replace(self.key, "[REDACTED]")[:600]
                rejected = e.code in (400, 401, 403, 404, 429)
                control.settle(ticket, 0 if rejected else None, "http_error")
                control.event(kind="http_error", run_id=self.run_id, request_id=ticket[1],
                              step=step, attempt=attempt, code=e.code, detail=message)
                if e.code == 429:
                    # Retry only an explicitly identified concurrency/rate limit, not daily exhaustion.
                    daily = any(x in message.lower() for x in ("daily", "budget", "quota", "суточ", "дневн", "баланс"))
                    transient = any(x in message.lower() for x in ("concurrent", "parallel", "rate limit", "одновремен"))
                    # 429 без признаков суточного лимита (в т.ч. без текста) — один повтор: чаще всего это третий
                    # одновременный запрос (сайт и проверка работают параллельно), а не исчерпанный бюджет
                    if attempt == 1 and not daily:
                        time.sleep(4 if transient else 6)
                        continue
                    raise LimitExceeded("Шлюз моделей отклонил запрос (429): " + message) from None
                if attempt == 1 and e.code in (502, 503, 504):   # кратковременный сбой шлюза — один повтор
                    time.sleep(5)
                    continue
                raise GatewayError(f"HTTP {e.code}: {message}") from None
            except (urllib.error.URLError, TimeoutError) as e:
                control.settle(ticket, None, "delivery_unknown")
                control.event(kind="delivery_unknown", run_id=self.run_id, request_id=ticket[1],step=step)
                if attempt == 1:     # обрыв или таймаут: один повтор (риск — повторное списание копеек, а не потеря курса)
                    time.sleep(5)
                    continue
                raise GatewayError("Ответ шлюза не получен; автоматическая повторная отправка отключена: " + str(e)) from None
            usage = r.get("usage") or {}
            p = price(body.get("model", ""))
            rub = ((usage.get("prompt_tokens") or 0)*p[0] + (usage.get("completion_tokens") or 0)*p[1])/1e6 if usage.get("prompt_tokens") is not None or usage.get("completion_tokens") is not None else None
            control.settle(ticket, rub, "completed" if rub is not None else "usage_missing")
            self._account(body.get("model", ""), usage, step, time.time()-t0, ticket[1], attempt)
            return r
        raise GatewayError("Запрос не выполнен")

    def _account(self, model: str, usage: dict, step: str, sec: float, request_id: str = "", attempt: int = 1) -> None:
        tok = int(usage.get("total_tokens") or 0)
        p_in, p_out = usage.get("prompt_tokens"), usage.get("completion_tokens")
        p = price(model)
        if p is None:
            rub = None
        elif p_in is not None or p_out is not None:
            rub = ((p_in or 0) * p[0] + (p_out or 0) * p[1]) / 1e6
        else:
            rub = tok * p[0] / 1e6
        with self._lock:
            self.tokens += tok
            self.spent_rub += rub or 0.0
        USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with USAGE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": dt.datetime.now(control.MSK).isoformat(), "step": step, "model": model,
                                "request_id": request_id, "run_id": self.run_id, "attempt": attempt, "purpose": self.purpose,
                                "prompt": usage.get("prompt_tokens"), "completion": usage.get("completion_tokens"),
                                "total": tok, "rub": rub, "sec": round(sec, 1)}, ensure_ascii=False) + "\n")

    # -- API
    def chat(self, messages: list[dict], model: str | None = None, max_tokens: int = 2000,
             temperature: float = 0.2, step: str = "chat") -> str:
        model = check_model(model or self.resolve("chat"))
        if "reason" in model.lower():
            max_tokens = max(max_tokens, 1000)
        r = self._call("/chat/completions", {"model": model, "messages": messages,
                                             "max_tokens": min(max_tokens, 4096), "temperature": temperature}, step)
        if r["choices"][0].get("finish_reason") == "length":
            raise RuntimeError("Ответ модели оборван по лимиту токенов; результат не кэшируется")
        content = r["choices"][0]["message"].get("content")
        if os.environ.get("LLM_LOG_CONTENT") == "1":
            try:
                RAW_LOG.parent.mkdir(parents=True, exist_ok=True)
                with RAW_LOG.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "step": step, "model": model,
                                        "finish": r["choices"][0].get("finish_reason"), "content": content,
                                        "last_user": ((messages[-1].get("content") or "") if messages else "")[:300]}, ensure_ascii=False) + "\n")
            except OSError:
                pass
        if content is None:
            raise RuntimeError("пустой ответ модели (для Reasoning увеличьте max_tokens)")
        return content

    def json_call(self, schema: type[T], messages: list[dict], model: str | None = None,
                  max_tokens: int = 3000, step: str = "json") -> T:
        model = check_model(model or self.resolve("chat"))
        key = control.cache_key({"model":model,"base":self.base,"messages":messages,
                                 "schema":schema.model_json_schema(),"max_tokens":max_tokens,"temperature":0.1})
        path = control.CACHE / (key + ".json")
        with control.file_lock(path.with_suffix(".lock")):
            value = control.cached(path)
            if value is not None:
                try:
                    result = schema.model_validate(value)
                except (ValidationError, ValueError):
                    pass
                else:
                    control.event(kind="cache_hit",run_id=self.run_id,step=step,model=model,key=key)
                    return result
            result = self._json_uncached(schema,messages,model,max_tokens,step)
            control.put_cache(path,result.model_dump(mode="json"))
            return result

    def _json_uncached(self, schema: type[T], messages: list[dict], model: str | None = None,
                  max_tokens: int = 3000, step: str = "json") -> T:
        """Ответ строго JSON по схеме. При битом JSON или ошибке схемы — один повтор с текстом ошибки.

        Модели передаётся не JSON Schema (GigaChat тогда копирует её структуру: {"description", "properties": {...}}),
        а простой шаблон «поле: что писать». Если модель всё же обернула ответ в properties — разворачиваем.
        """
        sys_msg = {"role": "system", "content": "Ответь одним JSON-объектом без пояснений и без ```. "
                   "Верни именно значения полей, а не описание схемы. Формат ответа:\n" + json_template(schema)}
        msgs = [sys_msg] + messages
        err = None
        for _ in range(2):
            text = self.chat(msgs, model=model, max_tokens=max_tokens, temperature=0.1, step=step)
            try:
                return schema.model_validate(unwrap_json(text, schema))
            except (ValidationError, ValueError) as e:
                err = str(e)[:1500]
                control.event(kind="validation_retry",run_id=self.run_id,step=step,model=model)
                msgs = msgs + [{"role": "assistant", "content": text},
                               {"role": "user", "content": f"Ответ не прошёл проверку: {err}. Верни только JSON-объект "
                                                           f"со значениями полей по формату."}]
        raise RuntimeError(f"модель не выдала корректный JSON: {err}")

    def embed(self, texts: list[str], model: str = MODEL_EMBED, step: str = "embed") -> list[list[float]]:
        r = self._call("/embeddings", {"model": model, "input": texts}, step)
        return [d["embedding"] for d in sorted(r["data"], key=lambda d: d.get("index", 0))]
