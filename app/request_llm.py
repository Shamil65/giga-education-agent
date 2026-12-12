"""Шаг 2: разбор запроса методиста через GigaChat + проверка кодом.

Модель предлагает:   параметры программы, профессию/направление, ключевые темы и строку для поиска ПС.
Код проверяет:       числа (часы, недели) должны встречаться в тексте запроса — иначе отбрасываются;
                     шаблон выбирается правилами (choose_template), модель лишь подсказывает, если правила молчат;
                     правила часов берутся из детерминированного разбора (parse_rules), модель их не меняет.
Чего нет в запросе — остаётся пустым и уходит в уточняющие вопросы (запрос 4 проверяет именно это).

Результаты кэшируются в data/cache/parse_cache.json (ключ — модель + текст запроса), чтобы повторные прогоны были бесплатны.
"""
from __future__ import annotations

from .llm_control import BudgetStop

import hashlib
import json
import re
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from .models import ParsedRequest, ProgramType
from .parse_rules import choose_template, extract
from .skills import skill_prompt

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "cache" / "parse_cache.json"
PROMPT_VERSION = "3"   # меняется при изменении формата запроса к модели — старый кэш не используется


class LLMParse(BaseModel):
    """То, что возвращает модель. Пустое значение (null) — если в запросе этого нет."""
    program_type: str | None = Field(None, description="«ПК» (повышение квалификации/стажировка, для специалистов) "
                                     "или «ОРП» (общеразвивающая, обычно для детей/школьников); null, если неясно")
    title: str | None = Field(None, description="название программы, если указано в запросе")
    hours: int | None = Field(None, description="общий объём в часах, ТОЛЬКО если число есть в запросе")
    audience: str | None = Field(None, description="кто слушатели")
    entry_level: str | None = Field(None, description="входной уровень слушателей, если из запроса понятен")
    form: str | None = Field(None, description="форма обучения: очная / очно-заочная / заочная / стажировка, с ДОТ или без")
    duration: str | None = Field(None, description="срок обучения, как в запросе")
    final_attestation: str | None = Field(None, description="форма итоговой аттестации, если указана")
    profession: str | None = Field(None, description="профессия или роль, к которой готовит программа")
    direction: str = Field("", description="ИТ-направление программы в 2–6 словах")
    key_topics: list[str] = Field(default_factory=list, description="5–10 ключевых тем/навыков программы")
    search_query: str = Field("", description="одна строка для поиска профстандартов: профессия + основные трудовые "
                              "задачи и навыки, без слов о формате обучения, часах, аудитории")
    unrealistic_goal: str | None = Field(None, description="если цель заказчика нереалистична для такого объёма — "
                                         "кратко почему; иначе null")
    outputs: list[str] = Field(default_factory=list, description="какие материалы явно просят (тест, слайды и т.п.)")

    # модели иногда отвечают null вместо пустого списка/строки — это не ошибка смысла, принимаем
    @field_validator("key_topics", "outputs", mode="before")
    @classmethod
    def _none_list(cls, v):
        if v is None:
            return []
        return [v] if isinstance(v, str) else v

    @field_validator("direction", "search_query", mode="before")
    @classmethod
    def _none_str(cls, v):
        return "" if v is None else v


SYSTEM = skill_prompt("request-parse")   # инструкция — skills/request-parse/SKILL.md


def _cache_load() -> dict:
    return json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}


def _cache_save(c: dict) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(c, ensure_ascii=False, indent=1), encoding="utf-8")


class EmptyAnswer(RuntimeError):
    """Модель ответила по форме, но пусто по существу — обычно отказ (фильтр тем)."""


def is_empty(m: LLMParse) -> bool:
    return not (m.direction or m.search_query or m.profession or m.key_topics or m.audience)


def llm_parse(text: str, gateway=None) -> LLMParse:
    """Основная модель; если ответ пустой (отказ) — повтор рассуждающей моделью. Пустые ответы не кэшируются."""
    from .llm import Gateway
    gw = gateway or Gateway()
    cache = _cache_load()
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": f"Запрос методиста:\n{text}"}]
    tried = []
    for kind in ("chat", "reason"):
        try:
            model = gw.resolve(kind)
        except BudgetStop:
            raise
        except Exception:
            continue
        key = hashlib.sha256((PROMPT_VERSION + "\n" + model + "\n" + SYSTEM + "\n" + text).encode("utf-8")).hexdigest()
        if key in cache:
            return LLMParse.model_validate(cache[key])
        res = gw.json_call(LLMParse, msgs, model=model, max_tokens=1500 if kind == "chat" else 3000,
                           step=f"parse_request.{kind}")
        tried.append(model)
        if not is_empty(res):
            cache[key] = res.model_dump()
            _cache_save(cache)
            return res
    raise EmptyAnswer(f"пустой ответ модели ({', '.join(tried)}) — возможно, сработал фильтр тем")


# Поле от модели принимается, только если в запросе есть хоть какое-то основание для него
EVIDENCE = {
    "form": r"очн|заочн|дистанц|онлайн|стажир|аудиторн|ДОТ|удалённ|удаленн",
    # итог курса описывают по-разному: «защита», «экзамен», но и «в конце показывает свою страничку», «по итогам — презентация»
    "final_attestation": r"аттестац|экзамен|зач[её]т|защит|итогов|тест|в конце|по итогам|в завершени|по окончани|"
                         r"презентац|показыва|представля|выставк|демонстр",
    "entry_level": r"опыт|уровн|начинающ|с нуля|знаком|умеют|знают|работают в|владеют|базов|продвинут",
    "duration": r"недел|месяц|дн[ея]|срок|семестр",
}


def _numbers_in(text: str) -> set[int]:
    return {int(x) for x in re.findall(r"\d+", text)}


_LEVEL = re.compile(r"(?:без|с|имеющ\w*|обладающ\w*)\s+(?:[а-яё]+\s+){0,2}?опыт\w*(?:\s+[^,.;:\n]{0,60})?|с нуля|"
                    r"начинающ\w*(?:\s+[^,.;:\n]{0,40})?", re.I)


def level_from_text(text: str) -> str | None:
    """Входной уровень прямо из запроса: «для специалистов с опытом программирования» → «с опытом программирования».
    Модель иногда кладёт это только в аудиторию, и тогда агент принимал «без опыта» (тест 19.10, актуализация Python)."""
    m = _LEVEL.search(text or "")
    return m.group(0).strip() if m else None


def parse_request(text: str, gateway=None, use_llm: bool = True) -> tuple[ParsedRequest, dict]:
    """Итог шага 2. Возвращает (ParsedRequest, extra), где extra — профессия, темы, строка поиска, замечания проверки."""
    rules = extract(text)
    if not rules.entry_level and level_from_text(text):
        rules.entry_level = level_from_text(text)
        rules.source = {**dict(rules.source), "entry_level": "из запроса"}
    extra: dict = {"llm": False, "checks": [], "search_query": None, "profession": None, "direction": None,
                   "key_topics": [], "unrealistic_goal": None, "to_confirm": []}
    if not use_llm:
        return rules, extra
    try:
        m = llm_parse(text, gateway)
    except EmptyAnswer as e:                    # отказ модели — честно говорим методисту
        extra["checks"].append(f"GigaChat не ответил по существу, разбор по правилам: {e}")
        extra["refused"] = True
        return rules, extra
    except BudgetStop:
        raise
    except Exception as e:                      # шлюз недоступен — работаем по правилам
        extra["checks"].append(f"GigaChat недоступен, разбор по правилам: {e}")
        return rules, extra

    extra.update(llm=True, search_query=m.search_query, profession=m.profession, direction=m.direction,
                 key_topics=m.key_topics, unrealistic_goal=m.unrealistic_goal, outputs=m.outputs)
    p = rules.model_copy(deep=True)
    src = dict(p.source)

    # числа: модель не может их придумать
    nums = _numbers_in(text)
    if p.hours is None and m.hours is not None:
        if m.hours in nums:
            p.hours = m.hours
            p.hour_rules.total = m.hours
            src["hours"] = "модель, число есть в запросе"
        else:
            extra["checks"].append(f"модель назвала объём {m.hours} ч, но такого числа в запросе нет — отброшено")
    elif p.hours is not None and m.hours not in (None, p.hours):
        extra["checks"].append(f"объём: правила {p.hours} ч, модель {m.hours} ч — оставлено значение из правил")

    # шаблон: решают правила; модель — только подсказка, требующая подтверждения
    if p.program_type is None and m.program_type in ("ПК", "ОРП"):
        extra["to_confirm"].append(f"тип программы: модель предлагает {m.program_type}")

    # текстовые поля: из правил, если они нашли; иначе от модели
    for f in ("title", "audience", "entry_level", "form", "duration", "final_attestation"):
        if getattr(p, f) in (None, "") and getattr(m, f):
            ev = EVIDENCE.get(f)
            if ev and not re.search(ev, text, re.I):
                extra["checks"].append(f"{f}: модель предложила «{getattr(m, f)}», но в запросе об этом ничего нет — отброшено")
                extra.setdefault("suggested", {})[f] = getattr(m, f)
                continue
            setattr(p, f, getattr(m, f))
            src[f] = "модель"
    p.source = src
    return p, extra


def search_text(text: str, extra: dict) -> str:
    """Что подавать в поиск профстандартов: выжимку модели; если строки поиска нет — собрать её из
    профессии, направления и тем; исходный текст — только если модель не дала ничего."""
    topics = ", ".join(extra.get("key_topics") or [])
    if extra.get("search_query"):
        return extra["search_query"] + (f". Темы: {topics}" if topics else "")
    parts = [x for x in (extra.get("profession"), extra.get("direction")) if x]
    if parts or topics:
        return ": ".join(parts) + (f". Темы: {topics}" if topics else "")
    return text


__all__ = ["LLMParse", "parse_request", "llm_parse", "search_text", "ProgramType", "choose_template"]
