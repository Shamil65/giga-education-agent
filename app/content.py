"""Шаг 8: содержание комплекта по утверждённому каркасу — на найденных первоисточниках, с проверкой кодом.

Для каждого модуля (не больше 2 запросов к шлюзу параллельно — лимит шлюза):
  1. поиск материалов по темам модуля на доверенных сайтах (app/search.py; 1 запрос на модуль, кэш);
  2. GigaChat по выжимкам пишет: план лекции по каждой теме, задание семинара с критериями, тестовые вопросы
     с вариантами и ключом; всё привязано к РО по ID и к найденным источникам по номеру;
  3. код проверяет: ID тем и РО существуют, у вопроса 3–5 вариантов и ключ указывает на один из них,
     номера источников — из найденного списка; неверное отбрасывается и попадает в замечания.
Для программы целиком — один запрос: литература (каждая книга проверяется в каталогах РГБ / у издательств →
«подтверждено» со ссылкой или «не подтверждено»), программное обеспечение (версии — из справочника PyPI/endoflife),
материалы итоговой аттестации (требования, пример задания, критерии с баллами).
Дозаполнение: если РО проверяется меньше чем двумя оценочными средствами — отдельный запрос только по ним.

Нет поиска (нет ключа / лимит / сбой) — содержание пишется без выжимок, источники помечаются «не подтверждено».
"""
from __future__ import annotations

from .llm_control import BudgetStop

import csv
import re
import time
from concurrent.futures import ThreadPoolExecutor
from .requirements_context import prompt as requirements_prompt
from pathlib import Path

from pydantic import Field, field_validator

from .generate import _Lists, canon_outcome
from .hours import Issue
from .skills import skill_prompt

ROOT = Path(__file__).resolve().parent.parent
MAX_TOPICS_PER_CALL = 4            # ответ модели ≤ 4096 токенов: большие модули делятся на части


# ---------------------------------------------------------------- ответы модели

class QuestionOut(_Lists):
    text: str = Field(..., description="вопрос теста")
    options: list[str] = Field(default_factory=list, description="4 варианта ответа")
    answer: str = Field("", description="правильный вариант: буква (А–Г) или его текст")
    outcome_id: str = Field("", description="РО, который проверяет вопрос, например «РО-3»")


class TaskOut(_Lists):
    title: str = Field("", description="название задания семинара")
    text: str = Field("", description="формулировка задания: что сделать, на каких данных/ситуации, что сдать")
    criteria: list[str] = Field(default_factory=list, description="3–5 критериев оценки")
    outcome_ids: list[str] = Field(default_factory=list, description="какие РО проверяет")


class TopicContentOut(_Lists):
    topic_id: str = Field("", description="номер темы, например «2.3»")
    lecture: list[str] = Field(default_factory=list, description="план лекции: 4–7 пунктов по содержанию темы")
    seminar: TaskOut | None = Field(None, description="задание семинара (практического занятия)")
    questions: list[QuestionOut] = Field(default_factory=list, description="2 тестовых вопроса")
    source_ids: list[str] = Field(default_factory=list, description="номера использованных материалов из списка, например [1, 3]")


class ModuleContentOut(_Lists):
    topics: list[TopicContentOut] = Field(default_factory=list, description="содержание по каждой теме модуля")


class BookOut(_Lists):
    title: str = Field(..., description="название книги")
    author: str = Field("", description="автор(ы)")
    publisher: str = Field("", description="издательство")
    year: str = Field("", description="год издания")


class CriterionOut(_Lists):
    name: str = Field(..., description="критерий")
    points: int = Field(0, description="баллы")


class ExtrasOut(_Lists):
    main_ids: list[str] = Field(default_factory=list, description="номера книг основной литературы из списка каталога РГБ")
    extra_ids: list[str] = Field(default_factory=list, description="номера книг дополнительной литературы из списка каталога РГБ")
    books_main: list[BookOut] = Field(default_factory=list, description="книги основной литературы, которых нет в списке каталога (только если подходящих там нет)")
    books_extra: list[BookOut] = Field(default_factory=list, description="книги дополнительной литературы, которых нет в списке каталога")
    software: list[str] = Field(default_factory=list, description="программное обеспечение и сервисы курса (названия)")
    final_requirements: list[str] = Field(default_factory=list, description="требования к итоговой работе")
    final_example: str = Field("", description="пример задания итоговой аттестации")
    final_criteria: list[CriterionOut] = Field(default_factory=list, description="критерии итоговой аттестации с баллами")
    final_procedure: str = Field("", description="процедура проведения итоговой аттестации")


class ExtraQuestionsOut(_Lists):
    questions: list[QuestionOut] = Field(default_factory=list, description="тестовые вопросы по указанным РО")


class TopicQuestionOut(QuestionOut):
    topic_id: str = Field("", description="ID темы из списка, например «1.2»")


class TopicQuestionsOut(_Lists):
    questions: list[TopicQuestionOut] = Field(default_factory=list, description="вопросы для указанных тем")


MIN_Q_PER_TOPIC = 2      # после рецензии в каждой теме должно остаться не меньше стольких вопросов


def topics_short(prog: dict, assessments: list[dict]) -> list[tuple[dict, int]]:
    """Темы, где после рецензии осталось меньше MIN_Q_PER_TOPIC вопросов → (тема, сколько добавить)."""
    have: dict[str, int] = {}
    for a in assessments:
        if a["kind"] == "тест" and a.get("topic"):
            have[a["topic"]] = have.get(a["topic"], 0) + 1
    return [(t, MIN_Q_PER_TOPIC - have.get(t["id"], 0)) for m in prog["modules"] for t in m["topics"]
            if have.get(t["id"], 0) < MIN_Q_PER_TOPIC]


def refill_topics(ctx: dict, short: list[tuple[dict, int]], rejected: list[str]) -> tuple[list[dict], list[Issue]]:
    """Замена вопросов, отклонённых рецензентом: один запрос на все темы с недостатком; причины отказа — в запросе,
    чтобы модель не повторила ошибки. Возвращает проверенные кодом вопросы (без ID) с полем topic."""
    known = {t["id"]: t for t, _ in short}
    lines = [f"{t['id']} «{t['title']}» — {k} {_n(k, 'вопрос', 'вопроса', 'вопросов').split(' ', 1)[1]}; РО темы: "
             + ", ".join(t.get("outcomes") or [o["id"] for o in ctx["outcomes"]]) for t, k in short]
    user = ("Нужны тестовые вопросы для тем (ID темы — в поле topic_id):\n" + "\n".join(lines)
            + "\nРезультаты обучения:\n" + "\n".join(f"{o['id']}: {o['text']}" for o in ctx["outcomes"])
            + f"\nАудитория: {ctx['audience']}."
            + ("\nРецензент отклонил прежние вопросы по причинам ниже — не повторяй этих ошибок:\n- " + "\n- ".join(rejected[:8])
               if rejected else ""))
    try:
        out = ctx["gw"].json_call(TopicQuestionsOut, [{"role": "system", "content": EXTRA_Q_SYSTEM},
                                                     {"role": "user", "content": user + requirements_prompt(ctx)}],
                                  max_tokens=3000, step="content.refill")
    except BudgetStop:
        raise
    except Exception as e:  # noqa: BLE001
        return [], [Issue("предупреждение", "content.refill_failed", f"замена отклонённых вопросов не выполнена: {e}"[:300])]
    added, issues, left = [], [], {t["id"]: k for t, k in short}
    for q in getattr(out, "questions", None) or []:      # ответ другой схемы — ничего не добавляем
        if not isinstance(q, TopicQuestionOut):
            continue
        tid = re.sub(r"[^\d.]", "", q.topic_id or "").strip(".")
        if tid not in known or left.get(tid, 0) <= 0:
            continue
        outs = set(known[tid].get("outcomes") or [o["id"] for o in ctx["outcomes"]])
        item, err = check_question(q, outs, sorted(outs)[0] if outs else None)
        if item:
            item["topic"] = tid
            added.append(item)
            left[tid] -= 1
        elif err:
            issues.append(Issue("предупреждение", "content.question_dropped", err))
    return added, issues


# ---------------------------------------------------------------- проверки кодом

LETTERS = "АБВГДABCDE"


def resolve_answer(answer: str, options: list[str]) -> int | None:
    """«Б», «b)», «2», «вариант 2» или текст варианта → индекс варианта; иначе None."""
    a = (answer or "").strip()
    if not a or not options:
        return None
    m = re.match(r"^\s*([А-ДA-Eа-дa-e])\s*[\).:]?\s*$|^\s*([А-ДA-Eа-дa-e])[\).]\s", a)
    if m:
        ch = (m.group(1) or m.group(2)).upper()
        i = LETTERS.index(ch) % 5 if ch in LETTERS else None
        return i if i is not None and i < len(options) else None
    m = re.search(r"\d+", a)
    if m and re.fullmatch(r"\D{0,12}\d+\D{0,3}", a):
        i = int(m.group()) - 1
        return i if 0 <= i < len(options) else None
    norm = lambda s: re.sub(r"^[А-ДA-E]\s*[\).]\s*", "", s.strip(), flags=re.I).lower().rstrip(".")  # noqa: E731
    for i, o in enumerate(options):
        if norm(o) == norm(a) or (len(norm(a)) > 3 and norm(a) in norm(o)):
            return i
    return None


def clean_option(o: str) -> str:
    return re.sub(r"^\s*[А-ДA-Eа-дa-e]\s*[\).]\s*", "", str(o)).strip()


# Варианты-«ловушки» и вопросы, зависящие от контекста, которого в тесте нет (вычитка Q1, 18.10): ключ неоднозначен
BAD_OPTION = re.compile(r"(все|любой)\s+(перечисленн|вышеперечисленн|варианты|ответы)|ни один из|all of the above|"
                        r"none of the above|both|оба варианта", re.I)
BAD_STEM = re.compile(r"пример\w*\s+выше|выше\s+пример|из задания|ваш\w*\s+(бот|программ|игр|код|скрипт|функци|решени)|"
                      r"в программе ученика", re.I)


def check_question(q: QuestionOut, known_outcomes: set[str], default_outcome: str | None) -> tuple[dict | None, str | None]:
    opts = [clean_option(o) for o in q.options if str(o).strip()]
    if not q.text.strip() or not 3 <= len(opts) <= 5:
        return None, f"вопрос «{q.text[:60]}» — нужно 3–5 вариантов, получено {len(opts)}"
    if any(BAD_OPTION.search(o) for o in opts):
        return None, f"вопрос «{q.text[:60]}» — вариант вида «все перечисленные»: ключ неоднозначен"
    if BAD_STEM.search(q.text):
        return None, f"вопрос «{q.text[:60]}» — ссылается на пример/программу, которых нет в тесте"
    if len({o.lower() for o in opts}) < len(opts):
        return None, f"вопрос «{q.text[:60]}» — повторяющиеся варианты"
    i = resolve_answer(q.answer, q.options)
    if i is None:
        return None, f"вопрос «{q.text[:60]}» — ключ «{q.answer}» не совпадает ни с одним вариантом"
    oid = canon_outcome(q.outcome_id)
    if oid not in known_outcomes:
        oid = default_outcome
    if not oid:
        return None, f"вопрос «{q.text[:60]}» — не привязан к результату обучения"
    return {"text": q.text.strip(), "options": opts, "answer_index": i, "answer": f"{LETTERS[i]}) {opts[i]}",
            "outcome": oid}, None


# ---------------------------------------------------------------- материалы

def _gather(module: dict, direction: str, labels: dict, program_text: str = "", gateway=None) -> tuple[list[dict], str | None]:
    """Материалы модуля: 1) каталог официальной документации (бесплатно, app/docs_index.py);
    2) сохранённые страницы и кэш поиска; 3) справочник; 4) Yandex Search — только если ничего не нашлось."""
    from .search import SearchUnavailable, domains_for
    from .source_resolver import resolve
    from . import docs_index
    from .actualize import outdated_url
    nodes = [labels.get(n, n) for t in module["topics"] for n in t.get("graph_nodes", [])][:4]
    text = f"{module['title']}: {', '.join(nodes)}"
    topics = " ".join(t["title"] for t in module["topics"])
    try:
        mats, _ = docs_index.materials(f"{text} {topics}", f"{direction} {program_text} {module['title']} {topics}", gateway=gateway)
        mats = [m for m in mats if not outdated_url(m.get("url", ""))]
        if len(mats) >= 2:
            return mats, None
    except BudgetStop:
        raise
    except Exception:  # noqa: BLE001 — каталог документации не должен ронять генерацию
        mats = []
    try:
        r = resolve(text, domains_for(f"{direction} {text} " + " ".join(t["title"] for t in module["topics"])))
        return (mats + [x for x in r["results"] if x.get("url") not in {m["url"] for m in mats}
                        and not outdated_url(x.get("url", ""))])[:8], None
    except SearchUnavailable as e:
        return (mats, None) if mats else ([], str(e))
    except BudgetStop:
        raise
    except Exception as e:  # noqa: BLE001 — поиск не должен ронять генерацию
        return [], f"поиск не выполнен: {e}"


def _materials_text(mats: list[dict]) -> str:
    if not mats:
        return "(поиск по доверенным источникам недоступен — опирайся на общепризнанные факты, источники не указывай)"
    lines = []
    for i, m in enumerate(mats, 1):
        frag = " ".join(m.get("passages") or [m.get("headline", "")])[:400]
        lines.append(f"[{i}] {m['title']} — {m['url']}\n    {frag}")
    return "\n".join(lines)


MODULE_SYSTEM = skill_prompt("module-content")   # инструкция — skills/module-content/SKILL.md


def module_content(module: dict, ctx: dict, gw, mats: list[dict]) -> tuple[list[dict], list[Issue], float]:
    """Содержание тем модуля (части по ≤ MAX_TOPICS_PER_CALL тем). Возвращает [{topic_id, lecture, seminar, questions, sources}]."""
    out_topics: list[dict] = []
    issues: list[Issue] = []
    outcomes = {o["id"]: o["text"] for o in ctx["outcomes"]}
    t0 = time.time()
    topics = module["topics"]
    for start in range(0, len(topics), MAX_TOPICS_PER_CALL):
        part = topics[start:start + MAX_TOPICS_PER_CALL]
        lines = []
        for t in part:
            ro = "; ".join(f"{o}: {outcomes.get(o, '')}" for o in t["outcomes"]) or "—"
            nodes = ", ".join(ctx["labels"].get(n, n) for n in t.get("graph_nodes", []))
            h = t["hours"]
            lines.append(f"Тема {t['id']}. {t['title']} (ЛК {h['lecture']} ч, ПР {h['practice'] + h['lab']} ч, СРС {h['srs']} ч)\n"
                         f"   понятия: {nodes}\n   РО темы: {ro}")
        user = (f"Программа: {ctx['title']} ({ctx['type']}), аудитория: {ctx['audience']}, входной уровень: {ctx['entry']}.\n"
                f"Модуль {module['id']}. {module['title']}\n\nТемы:\n" + "\n".join(lines) +
                f"\n\nМатериалы:\n{_materials_text(mats)}" +
                (f"\n\nПожелание методиста (выполни его): {ctx['note']}" if ctx.get("note") else ""))
        try:
            out = ctx["gw"].json_call(ModuleContentOut, [{"role": "system", "content": MODULE_SYSTEM},
                                                         {"role": "user", "content": user + requirements_prompt(ctx)}],
                                      max_tokens=4000, step=f"content.m{module['id']}")
        except BudgetStop:
            raise
        except Exception as e:  # noqa: BLE001
            issues.append(Issue("ошибка", "content.module_failed", f"содержание модуля не получено: {e}"[:300], module["id"]))
            continue
        by_id = {t["id"]: t for t in part}
        for i, tc in enumerate(out.topics):
            tid = tc.topic_id.strip().rstrip(".") if tc.topic_id.strip().rstrip(".") in by_id else (part[i]["id"] if i < len(part) else None)
            if not tid:
                continue
            topic = by_id[tid]
            known = set(topic["outcomes"]) or set(outcomes)
            default = topic["outcomes"][0] if topic["outcomes"] else None
            qs = []
            for q in tc.questions:
                item, err = check_question(q, set(outcomes), default)
                if item:
                    qs.append(item)
                else:
                    issues.append(Issue("предупреждение", "content.question_dropped", err, tid))
            sem = None
            if tc.seminar and tc.seminar.text.strip():
                ids = [c for c in (canon_outcome(x) for x in tc.seminar.outcome_ids) if c in outcomes] or ([default] if default else [])
                sem = {"title": tc.seminar.title.strip() or f"Практическое задание по теме {tid}", "text": tc.seminar.text.strip(),
                       "criteria": [c.strip() for c in tc.seminar.criteria if c.strip()][:6], "outcomes": ids}
                if len(sem["criteria"]) < 2:
                    issues.append(Issue("предупреждение", "content.criteria", "у задания меньше двух критериев оценки", tid))
            src = []
            for s in tc.source_ids:
                m = re.search(r"\d+", str(s))
                if m and 1 <= int(m.group()) <= len(mats):
                    src.append(mats[int(m.group()) - 1]["url"])
            out_topics.append({"topic_id": tid, "lecture": [x.strip() for x in tc.lecture if x.strip()][:8], "seminar": sem,
                               "questions": qs, "sources": list(dict.fromkeys(src)), "known_outcomes": sorted(known)})
        for t in part:
            if not any(x["topic_id"] == t["id"] for x in out_topics):
                issues.append(Issue("предупреждение", "content.topic_missing", "модель не вернула содержание темы", t["id"]))
    return out_topics, issues, time.time() - t0


# ---------------------------------------------------------------- литература, ПО, итоговая аттестация

EXTRAS_SYSTEM = skill_prompt("literature-final")   # инструкция — skills/literature-final/SKILL.md


def _tech_versions() -> dict[str, str]:
    """Справочник версий: PyPI (пакеты) + endoflife (последняя поддерживаемая версия продукта)."""
    out: dict[str, str] = {}
    d = ROOT / "data" / "curated"
    for f in sorted(d.glob("tech_pypi_*.csv"))[-1:]:
        with f.open(encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh, delimiter=";"):
                out[r["package"].lower()] = r["version"]
    for f in sorted(d.glob("tech_eol_*.csv"))[-1:]:
        with f.open(encoding="utf-8-sig") as fh:
            for r in csv.DictReader(fh, delimiter=";"):
                if r["product"].lower() not in out and r["status"].startswith("поддерж"):
                    out[r["product"].lower()] = r["latest"] or r["cycle"]
    return out


def _bw(b: dict) -> set[str]:
    return {w[:6] for w in re.findall(r"[a-zа-яё0-9]+", b["title"].lower()) if len(w) >= 4}


def dedupe_books(books: list[dict], already: list[dict] = ()) -> list[dict]:
    """Одна книга, записанная по-разному («Linux. Командная строка» и «… Лучшие практики»), — один раз (первая запись)."""
    out: list[dict] = []
    for b in books:
        w = _bw(b)
        if any(w and _bw(x) and len(w & _bw(x)) >= 0.6 * min(len(w), len(_bw(x))) for x in [*already, *out]):
            continue
        out.append(b)
    return out


def seed_books(ctx: dict) -> list[dict]:
    """Книги из белого списка (data/curated/sources.csv) по направлению программы — проверяются первыми."""
    f = ROOT / "data" / "curated" / "sources.csv"
    if not f.exists():
        return []
    text = f"{ctx['title']} {ctx.get('direction', '')} " + " ".join(m["title"] for m in ctx["modules"])
    words = {w[:5] for w in re.findall(r"[a-zа-яё]+", text.lower()) if len(w) >= 4}
    school = bool(re.search(r"школ|класс|дет", (ctx.get("audience") or "").lower()))
    out = []
    with f.open(encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh, delimiter=";"):
            if r["тип"] != "книга":
                continue
            d = r["направление"].lower()
            if "школ" in d and not school:
                continue
            if {w[:5] for w in re.findall(r"[a-zа-яё]+", d) if len(w) >= 4} & words:
                out.append({"title": r["название"], "author": r["автор"], "publisher": r["издатель_или_сайт"], "year": r["год"],
                            "_school": "школ" in d})
    if school and any(b.get("_school") for b in out):     # для школьников — только книги для школьников, если есть
        out = [b for b in out if b.get("_school")]
    return [{k: v for k, v in b.items() if not k.startswith("_")} for b in out]


def _plain(b) -> dict:
    b = b if isinstance(b, dict) else b.model_dump()
    return {"title": (b.get("title") or "").strip(), "author": (b.get("author") or "").strip(),
            "publisher": (b.get("publisher") or "").strip(), "year": str(b.get("year") or "").strip()}


def catalog_books(ctx: dict, out, cands: list[dict], lib: dict) -> tuple[list[dict], list[dict], list[Issue]]:
    """Литература из каталога РГБ: книги, выбранные моделью по номеру, + названные моделью и найденные в каталоге,
    + (если не хватает до минимума) следующие по совпадению с темами. Не найденное в каталоге в программу не попадает.
    LibraryUnavailable пробрасывается — тогда работает прежняя схема с пометкой «не подтверждено»."""
    from . import library
    issues: list[Issue] = []
    main: list[dict] = []
    extra: list[dict] = []

    def dup(b: dict) -> bool:          # та же запись или то же издание другим годом/тиражом
        w = library._words(b["title"])
        return any(x["url"] == b["url"] or (w and len(w & library._words(x["title"])) >= 0.8 * max(len(w), len(library._words(x["title"]))))
                   for x in main + extra)

    def take(ids, dest, cap):
        for i in ids or []:
            k = re.sub(r"\D", "", str(i))
            if k and 1 <= int(k) <= len(cands) and not dup(cands[int(k) - 1]) and len(dest) < cap:
                dest.append(library.as_item(cands[int(k) - 1], "выбрана моделью из каталога"))

    cap_main, cap_extra = lib["min_main"] + 1, lib["min_extra"] + 2
    take(out.main_ids, main, cap_main)
    take(out.extra_ids, extra, cap_extra)
    named = dedupe_books([_plain(b) for b in out.books_main] + seed_books(ctx), main + extra)
    named_extra = dedupe_books([_plain(b) for b in out.books_extra], main + extra + named)
    for group, dest, cap in ((named, main, cap_main), (named_extra, extra, cap_extra)):
        for b in group[:5]:
            if not b["title"] or (len(main) >= cap_main and len(extra) >= cap_extra):
                continue
            rec = library.verify(b["title"], b["author"].split(",")[0], lib)
            if rec and str(rec.get("year") or "").isdigit() and int(rec["year"]) < time.localtime().tm_year - lib["years_back"]:
                issues.append(Issue("предупреждение", "sources.dropped",
                                    f"«{rec['title']}» ({rec['year']}) старше {lib['years_back']} лет — в программу не включена"))
            elif rec and not dup(rec):
                (dest if len(dest) < cap else extra if dest is main else main).append(
                    library.as_item(rec, "названа моделью, найдена в каталоге"))
            elif not rec:
                issues.append(Issue("предупреждение", "sources.dropped",
                                    f"книга «{b['title']}» ({b['author'] or 'автор не указан'}) не найдена в каталоге РГБ — "
                                    f"в программу не включена; если издание существует, добавьте его вручную"))
    core = library._words(f"{ctx.get('title') or ''} {ctx.get('direction') or ''}")
    for dest, need in ((main, lib["min_main"]), (extra, lib["min_extra"])):
        for b in cands:
            if len(dest) >= need:
                break
            # добор кодом — только книги, в названии которых есть слова темы программы (не «рядом по каталогу»)
            if not dup(b) and core & library._words(b["title"] + " " + b.get("subtitle", "")):
                dest.append(library.as_item(b, "подобрана кодом по темам программы"))
    if len(main) < lib["min_main"] or len(extra) < lib["min_extra"]:
        issues.append(Issue("предупреждение", "sources.books_short",
                            f"в каталоге РГБ найдено мало подходящих изданий: основная литература — {len(main)} "
                            f"(нужно ≥ {lib['min_main']}), дополнительная — {len(extra)} (нужно ≥ {lib['min_extra']}); дополните список"))
    return main, extra, issues


def program_extras(ctx: dict) -> tuple[dict, list[Issue]]:
    from .search import SearchUnavailable, verify_book
    from . import library
    issues: list[Issue] = []
    lib = library.config()
    try:
        cands, lib_err = library.candidates(ctx, lib), None
    except library.LibraryUnavailable as e:
        cands, lib_err = [], str(e)
    mods = "; ".join(f"{m['id']}. {m['title']}" for m in ctx["modules"])
    user = (f"Программа: {ctx['title']} ({ctx['type']}), {ctx['hours']} ч. Аудитория: {ctx['audience']}, уровень: {ctx['entry']}.\n"
            f"Модули: {mods}\nИтоговая аттестация: {ctx['final_form']}\nРезультаты обучения: "
            + "; ".join(f"{o['id']} {o['text']}" for o in ctx["outcomes"][:12]))
    if cands:
        user += (f"\n\nКниги из каталога Российской государственной библиотеки. Литературу выбирай из этого списка номерами: "
                 f"main_ids — {lib['min_main']}–{lib['min_main'] + 1} книги основной литературы, extra_ids — {lib['min_extra']} "
                 f"книги дополнительной. Бери только подходящие теме и уровню слушателей. books_main и books_extra заполняй, "
                 f"только если подходящих книг в списке нет.\n" + "\n".join(f"[{i}] {b['ref']}" for i, b in enumerate(cands, 1)))
    try:
        out = ctx["gw"].json_call(ExtrasOut, [{"role": "system", "content": EXTRAS_SYSTEM}, {"role": "user", "content": user + requirements_prompt(ctx)}],
                                  max_tokens=2500, step="content.extras")
    except BudgetStop:
        raise
    except Exception as e:  # noqa: BLE001
        return {}, [Issue("ошибка", "content.extras_failed", f"литература и итоговая аттестация не получены: {e}"[:300])]

    def check_books(books: list, limit: int) -> list[dict]:
        res = []
        for b in books[:limit]:
            b = b if isinstance(b, dict) else b.model_dump()
            item = {"title": b["title"].strip(), "author": b.get("author", "").strip(),
                    "publisher": b.get("publisher", "").strip(), "year": str(b.get("year") or "").strip()}
            try:
                v = verify_book(item["title"], item["author"].split(",")[0])
                item.update(status=v["status"], url=v["url"])
            except SearchUnavailable as e:
                item.update(status="не подтверждено", url=None, note=f"проверка не выполнена: {e}")
            except BudgetStop:
                raise
            except Exception as e:  # noqa: BLE001 — сбой проверки книги не должен останавливать курс
                item.update(status="не подтверждено", url=None, note=f"проверка не выполнена: {type(e).__name__}")
            if item["status"] != "подтверждено":
                issues.append(Issue("предупреждение", "sources.unconfirmed",
                                    f"книга «{item['title']}» не найдена в каталогах — помечена «не подтверждено»"))
            res.append(item)
        return res

    if lib_err is None:
        try:
            main, extra, lib_issues = catalog_books(ctx, out, cands, lib)
            issues += lib_issues
        except library.LibraryUnavailable as e:
            lib_err = str(e)
    if lib_err is not None:
        main, extra = _legacy_books(ctx, out, check_books, issues)
        issues.append(Issue("предупреждение", "sources.catalog_unavailable", f"{lib_err}: книги проверены по прежней схеме"))
    return _finish_extras(out, main, extra, issues)


def _legacy_books(ctx: dict, out, check_books, issues: list[Issue]) -> tuple[list[dict], list[dict]]:
    """Каталог РГБ недоступен: прежняя схема — до 3 книг проверяются поиском, остальное помечается «не подтверждено»."""
    seeds = seed_books(ctx)
    # Deduplicate before checking; do not verify extra generated books when the base suffices.
    candidates = dedupe_books(seeds + [b.model_dump() if hasattr(b, "model_dump") else b for b in out.books_main])
    main = check_books(candidates, 2)
    extra_candidates = dedupe_books([b.model_dump() if hasattr(b, "model_dump") else b for b in out.books_extra], main)
    extra = check_books(extra_candidates, 1)
    ok_main = [b for b in main if b["status"] == "подтверждено"]
    if len(ok_main) >= 2:                      # подтверждённых хватает — неподтверждённые не включаем, а сообщаем
        dropped = [b for b in main + extra if b["status"] != "подтверждено"]
        main, extra = ok_main[:3], dedupe_books(ok_main[3:] + [b for b in extra if b["status"] == "подтверждено"], ok_main[:3])
        issues[:] = [i for i in issues if i.code != "sources.unconfirmed"] + [
            Issue("предупреждение", "sources.dropped", f"книга «{b['title']}» не найдена в каталогах — не включена в программу")
            for b in dropped]
    return main, extra


def _finish_extras(out, main: list[dict], extra: list[dict], issues: list[Issue]) -> tuple[dict, list[Issue]]:
    versions = _tech_versions()
    soft = []
    for s in out.software[:10]:
        name = s.strip()
        v = versions.get(name.lower().split()[0]) if name else None
        soft.append(f"{name} {v}".strip() if v and v not in name else name)
    total = sum(c.points for c in out.final_criteria)
    if out.final_criteria and total != 100:
        issues.append(Issue("предупреждение", "content.final_points", f"сумма баллов критериев итоговой аттестации {total}, а не 100"))
    return {"books_main": main, "books_extra": extra, "software": soft,
            "final": {"requirements": out.final_requirements, "example": out.final_example,
                      "criteria": [{"name": c.name, "points": c.points} for c in out.final_criteria],
                      "procedure": out.final_procedure}}, issues


EXTRA_Q_SYSTEM = skill_prompt("extra-questions")   # инструкция — skills/extra-questions/SKILL.md


def fill_coverage(ctx: dict, assessments: list[dict], extra_total: int = 0) -> tuple[list[dict], list[Issue]]:
    """РО, проверяемые меньше чем двумя оценочными средствами → один запрос с вопросами только по ним.
    extra_total > 0 — дополнительно нужно столько вопросов по всем РО (например, для итогового теста заданного размера)."""
    count = {o["id"]: 0 for o in ctx["outcomes"]}
    for a in assessments:
        for o in a["outcomes"]:
            if o in count:
                count[o] += 1
    need = [o for o in ctx["outcomes"] if count[o["id"]] < 2] or (ctx["outcomes"] if extra_total > 0 else [])
    if not need:
        return [], []
    user = ("Результаты обучения:\n" + "\n".join(f"{o['id']}: {o['text']}" for o in need) + f"\nАудитория: {ctx['audience']}."
            + (f"\nВсего нужно не меньше {extra_total} вопросов, равномерно по РО." if extra_total > 0 else ""))
    try:
        out = ctx["gw"].json_call(ExtraQuestionsOut, [{"role": "system", "content": EXTRA_Q_SYSTEM},
                                                      {"role": "user", "content": user + requirements_prompt(ctx)}], max_tokens=3000, step="content.coverage")
    except BudgetStop:
        raise
    except Exception as e:  # noqa: BLE001
        return [], [Issue("предупреждение", "content.coverage_failed", f"дозаполнение вопросов не выполнено: {e}"[:300])]
    added, issues = [], []
    ids = {o["id"] for o in need}
    for q in out.questions:
        item, err = check_question(q, ids, None)
        if item:
            added.append(item)
        elif err:
            issues.append(Issue("предупреждение", "content.question_dropped", err))
    return added, issues


# ---------------------------------------------------------------- проверка рассуждающей моделью

class ProblemOut(_Lists):
    id: str = Field(..., description="ID вопроса или задания, например «В-8» или «З-7»")
    problem: str = Field("", description="в чём ошибка, кратко")
    severity: str = Field("критично", description="«критично» — неверный ключ, верных вариантов больше одного или ни одного, "
                                                  "фактическая ошибка, вопрос нельзя решить; «замечание» — неточный термин или "
                                                  "формулировка, а правильный ответ остаётся однозначным")


    @field_validator("severity", "problem", "id", mode="before")
    @classmethod
    def _as_str(cls, v):
        return v if isinstance(v, str) else ("" if v is None else str(v))


class VerifyOut(_Lists):
    problems: list[ProblemOut] = Field(default_factory=list, description="только элементы с ошибками; пустой список, если ошибок нет")


VERIFY_SYSTEM = skill_prompt("review")   # инструкция — skills/review/SKILL.md


VERIFY_CHUNK = 6      # вопросов на запрос: при 8 рассуждение упиралось в лимит 4000 токенов (19.10: 4 из 16 запросов)
TASK_CHUNK = 8        # заданий на запрос основной модели
_UNUSED_CHUNK = 8      # рассуждающая модель тратит токены на рассуждение: на 30+ пунктов за раз ответ обрывался (лимит 4096)


def verify_items(ctx: dict, items: list[dict]) -> tuple[set[str], list[Issue]]:
    """Возвращает (ID с ошибками, замечания). Рассуждающая модель (GigaChat3.5-Reasoning) частями по VERIFY_CHUNK;
    если часть не проверена (пустой ответ, ошибка) — повтор основной моделью; не проверено и ею — замечание."""
    if not items:
        return set(), []
    gw = ctx["gw"]
    try:
        reason = gw.resolve("reason")
    except BudgetStop:
        raise
    except Exception:  # noqa: BLE001
        reason = None
    known = {a["id"]: a for a in items}
    bad, issues, failed = set(), [], []
    tests = [a for a in items if a["kind"] == "тест"]
    tasks = [a for a in items if a["kind"] != "тест"]
    parts = ([tests[i:i + VERIFY_CHUNK] for i in range(0, len(tests), VERIFY_CHUNK)]
             + [tasks[i:i + TASK_CHUNK] for i in range(0, len(tasks), TASK_CHUNK)])
    for part in parts:
        lines = []
        for a in part:
            if a["kind"] == "тест":
                lines.append(f"{a['id']} [вопрос] {a['text']}\n   ключ: {a['answer']}")
            else:
                lines.append(f"{a['id']} [задание] {a['text']}")
        user = f"Аудитория: {ctx['audience']}. Тема программы: {ctx['title']}.\n\n" + "\n".join(lines)
        msgs = [{"role": "system", "content": VERIFY_SYSTEM}, {"role": "user", "content": user + requirements_prompt(ctx)}]
        out, err = None, None
        for model in ([reason, None] if reason and part[0]["kind"] == "тест" else [None]):
            try:
                out = gw.json_call(VerifyOut, msgs, model=model, max_tokens=4000, step="content.verify")
                break
            except BudgetStop:
                raise
            except Exception as e:  # noqa: BLE001
                err = e
        if out is None:
            failed += [a["id"] for a in part]
            issues.append(Issue("предупреждение", "content.verify_failed",
                                f"рецензия не выполнена для {', '.join(a['id'] for a in part)}: {err}"[:300]))
            continue
        for pr in out.problems:
            pid = re.sub(r"\s+", "", pr.id).replace("B", "В")
            if pid not in known or pid not in {a["id"] for a in part}:
                continue
            text = (pr.problem or "").lower()
            minor = (pr.severity or "").lower().startswith("замеч") or (
                "ключ верный" in text and not re.search(r"не единствен|тоже верн|также верн|также может|несколько верн|ни одного", text))
            if minor and known[pid]["kind"] == "тест" and re.search(
                    r"неоднозначн|не единствен|два (?:правильн|верн)|несколько (?:правильн|верн)|ключ неверн|неверный ключ", text):
                minor = False            # 19.10: «ключ „от 0 до 8“ неоднозначен» шло замечанием, а вопрос оставался в тесте
            if minor:                    # однозначный вопрос с неточным словом — оставляем, методисту — замечание
                issues.append(Issue("предупреждение", "content.question_note" if known[pid]["kind"] == "тест" else "content.task_review",
                                    f"уточните формулировку: {pr.problem}"[:300], pid))
                continue
            bad.add(pid)
            if known[pid]["kind"] == "тест":
                issues.append(Issue("предупреждение", "content.question_rejected", f"вопрос отклонён рецензентом: {pr.problem}"[:300], pid))
            else:
                issues.append(Issue("предупреждение", "content.task_review", f"проверьте задание: {pr.problem}"[:300], pid))
    return bad, issues


class LecturesOut(_Lists):
    topics: list[TopicContentOut] = Field(default_factory=list, description="план лекции по каждой указанной теме")


def fill_lectures(ctx: dict, modules_out: list[dict]) -> list[Issue]:
    """Темы с лекционными часами без плана лекции → один дозапрос по всем таким темам."""
    hours = {t["id"]: t for m in ctx["modules"] for t in m["topics"]}
    missing = [t for m in modules_out for t in m["topics"] if not t["lecture"] and hours.get(t["topic_id"], {}).get("hours", {}).get("lecture")]
    if not missing:
        return []
    user = (f"Программа: {ctx['title']}, аудитория: {ctx['audience']}. Нужен план лекции (4–6 пунктов) для тем:\n" +
            "\n".join(f"Тема {t['topic_id']}. {hours[t['topic_id']]['title']}" for t in missing))
    try:
        out = ctx["gw"].json_call(LecturesOut, [{"role": "system", "content": MODULE_SYSTEM}, {"role": "user", "content": user + requirements_prompt(ctx)}],
                                  max_tokens=2500, step="content.lectures")
    except BudgetStop:
        raise
    except Exception as e:  # noqa: BLE001
        return [Issue("предупреждение", "content.no_lecture", f"план лекции не получен: {e}"[:200])]
    got = {tc.topic_id.strip().rstrip("."): tc.lecture for tc in out.topics}
    issues = []
    for i, t in enumerate(missing):
        lec = got.get(t["topic_id"]) or (out.topics[i].lecture if i < len(out.topics) else [])
        t["lecture"] = [x.strip() for x in lec if x.strip()][:8]
        if not t["lecture"]:
            issues.append(Issue("предупреждение", "content.no_lecture", "нет плана лекции", t["topic_id"]))
    return issues


def requested_test_size(text: str) -> int | None:
    """«итоговый тест на 10 вопросов», «тест из 20 вопросов» → число; иначе None."""
    m = re.search(r"тест\w*\s+(?:на|из)\s+(\d{1,3})\s+вопрос", text or "", re.I)
    return int(m.group(1)) if m else None


def select_final_test(tests: list[dict], outcomes: list[str], n: int) -> list[dict]:
    """Ровно n вопросов, по кругу по РО — чтобы каждый РО был представлен (если вопросов хватает)."""
    by_o: dict[str, list[dict]] = {o: [] for o in outcomes}
    for q in tests:
        by_o.setdefault(q["outcomes"][0], []).append(q)
    chosen: list[dict] = []
    while len(chosen) < n and any(by_o.values()):
        for o in list(by_o):
            if by_o[o] and len(chosen) < n:
                chosen.append(by_o[o].pop(0))
    return chosen


# ---------------------------------------------------------------- сборка

def _n(k: int, one: str, few: str, many: str) -> str:
    """«1 материал», «3 материала», «5 материалов» — для журнала в интерфейсе."""
    f = one if k % 10 == 1 and k % 100 != 11 else few if 2 <= k % 10 <= 4 and not 12 <= k % 100 <= 14 else many
    return f"{k} {f}"


def _ctx(res: dict, gw) -> dict:
    prog = res["program"]
    req = prog.get("request") or {}
    return {"gw": gw, "title": prog["title"], "type": prog["program_type"], "hours": res.get("hours_total"),
            "audience": req.get("audience") or "—", "entry": req.get("entry_level") or "—",
            "final_form": prog.get("final_attestation_form") or req.get("final_attestation") or "",
            "outcomes": prog["outcomes"], "modules": prog["modules"],
            "labels": {n["id"]: n["label"] for n in (prog.get("graph") or {}).get("nodes", [])},
            "direction": (res.get("extra") or {}).get("direction") or "",
            "requirements": (res.get("extra") or {}).get("requirements_text") or res.get("request", "")}


def _items(topic: dict, start: int) -> list[dict]:
    """Задание и вопросы темы → оценочные средства с номерами от start+1."""
    out, n = [], start
    if topic["seminar"]:
        n += 1
        out.append({"id": f"З-{n}", "kind": "задание", "text": f"{topic['seminar']['title']}. {topic['seminar']['text']}",
                    "outcomes": topic["seminar"]["outcomes"], "answer": None, "criteria": topic["seminar"]["criteria"],
                    "topic": topic["topic_id"]})
    for q in topic["questions"]:
        n += 1
        out.append({"id": f"В-{n}", "kind": "тест", "text": q["text"] + "\n" + "\n".join(
            f"{LETTERS[i]}) {o}" for i, o in enumerate(q["options"])), "outcomes": [q["outcome"]],
            "answer": q["answer"], "criteria": [], "topic": topic["topic_id"], "options": q["options"],
            "answer_index": q["answer_index"]})
    return out


def _qkey(a: dict) -> tuple[set, str]:
    stem = (a.get("text") or "").split("\n")[0].lower()
    words = {w[:6] for w in re.findall(r"[a-zа-яё0-9_@.]+", stem) if len(w) >= 3}
    ans = re.sub(r"^[а-яa-z]\)\s*", "", (a.get("answer") or "").lower()).strip()
    return words, ans


def _dup_q(a: dict, pool: list[dict]) -> dict | None:
    """Тот же вопрос в другой теме: тот же ответ и ≥ 70 % общих слов формулировки."""
    if a["kind"] != "тест":
        return None
    w, ans = _qkey(a)
    for b in pool:
        if b is a or b["kind"] != "тест":
            continue
        w2, ans2 = _qkey(b)
        if ans and ans == ans2 and w and w2 and len(w & w2) >= 0.7 * min(len(w), len(w2)):
            return b
    return None


def dedupe_questions(assessments: list[dict]) -> tuple[list[dict], list[Issue]]:
    """19.10: «Какой HTTP-метод … получения списка ресурсов» в темах 2.4 и 3.7, @login_required — в 2.3 и 2.5.
    Повтор убирается до рецензии (не платим за проверку), нехватку вопросов в теме закрывает дозаказ."""
    kept, issues = [], []
    for a in assessments:
        b = _dup_q(a, kept)
        if b:
            issues.append(Issue("предупреждение", "content.question_duplicate",
                                f"повтор вопроса {b['id']} (тема {b.get('topic')}) — убран", a["id"]))
            continue
        kept.append(a)
    return kept, issues


def _coverage_issues(prog: dict, assessments: list[dict]) -> list[Issue]:
    out = []
    for o in prog["outcomes"]:
        k = sum(1 for a in assessments if o["id"] in a["outcomes"])
        if k < 2:
            out.append(Issue("ошибка" if k == 0 else "предупреждение", "coverage.assessment",
                             f"результат обучения проверяется {k} оценочным(и) средством(ами), нужно ≥ 2", o["id"]))
    return out


def _public(assessments: list[dict]) -> list[dict]:
    return [{k: v for k, v in a.items() if k in ("id", "kind", "text", "outcomes", "answer", "criteria")} for a in assessments]


def build_content(res: dict, gateway=None, on_event=None) -> dict:
    """res — результат app.run.run (stage=frame). Возвращает {"modules", "extras", "assessments", "issues", "timings",
    "search"} и дописывает program["assessments"] (для .docx, JSON и выгрузки тестов).
    on_event(кто, что) — ход работы для веб-интерфейса методиста («поиск», «модель», «код»)."""
    from .llm import Gateway
    t0 = time.time()
    gw = gateway or Gateway()
    ev = on_event or (lambda who, what: None)
    prog = res["program"]
    ctx = _ctx(res, gw)
    direction = (res.get("extra") or {}).get("direction") or prog["title"]
    issues: list[Issue] = []
    search_notes: list[str] = []

    def one(m: dict):
        ev("поиск", f"Модуль {m['id']}: база и кэш, поиск только недостающего")
        mats, err = _gather(m, direction, ctx["labels"], f"{ctx['title']} {ctx.get('requirements') or ''}", gateway=ctx["gw"])
        ev("поиск", f"Модуль {m['id']}: " + (_n(len(mats), "материал", "материала", "материалов") + " — " + ", ".join(sorted({x.get('domain') or '' for x in mats})[:3])
                                             if mats else f"материалов нет ({err or 'пусто'})"))
        topics, iss, sec = module_content(m, ctx, gw, mats)
        nq = sum(len(t["questions"]) for t in topics)
        ev("модель", f"Модуль {m['id']}: планы лекций, {_n(sum(1 for t in topics if t['seminar']), 'задание', 'задания', 'заданий')}, "
                      f"{_n(nq, 'вопрос', 'вопроса', 'вопросов')} ({sec:.0f} с)")
        return m["id"], mats, err, topics, iss, sec

    ev("модель", "Литература, ПО и итоговая аттестация → проверка книг в каталоге РГБ")

    with ThreadPoolExecutor(max_workers=2) as ex:          # шлюз: не больше 2 одновременных запросов
        fut_extras = ex.submit(program_extras, ctx)
        results = list(ex.map(one, prog["modules"]))
        extras, ex_issues = fut_extras.result()
    issues += ex_issues
    modules_out = []
    for mid, mats, err, topics, iss, sec in results:
        issues += iss
        if err:
            search_notes.append(f"модуль {mid}: {err}")
        modules_out.append({"module_id": mid, "materials": mats, "topics": topics, "sec": round(sec, 1)})

    nb = sum(1 for b in (extras.get("books_main") or []) + (extras.get("books_extra") or []) if b.get("status") == "подтверждено")
    ev("поиск", f"Литература: в каталоге РГБ подтверждено — {_n(nb, 'книга', 'книги', 'книг')}")
    assessments: list[dict] = []
    n = 0
    for m in modules_out:
        for t in m["topics"]:
            new = _items(t, n)
            n += len(new)
            assessments += new
    assessments, d_issues = dedupe_questions(assessments)
    issues += d_issues
    # рецензия рассуждающей моделью: ошибочные вопросы убираются, по заданиям — замечания методисту
    ev("модель", f"Рецензент (GigaChat3.5-Reasoning): проверяю вопросы и задания — {len(assessments)} шт.")
    bad, v_issues = verify_items(ctx, assessments)
    issues += v_issues
    assessments = [a for a in assessments if not (a["kind"] == "тест" and a["id"] in bad)]
    ev("модель", f"Рецензент: отклонено вопросов — {sum(1 for b in bad if b.startswith('В'))}, замечаний к заданиям — "
                 f"{sum(1 for i in v_issues if i.code == 'content.task_review')}")
    short = topics_short(prog, assessments)
    if short:                    # отклонённые вопросы заменяются: в каждой теме — не меньше MIN_Q_PER_TOPIC
        ev("модель", f"Замена вопросов: в {_n(len(short), 'теме', 'темах', 'темах')} меньше {MIN_Q_PER_TOPIC} вопросов — "
                     "дозаказ с учётом причин отказа")
        reasons = [i.message.split(": ", 1)[-1] for i in v_issues if i.code == "content.question_rejected"]
        new_q, r_issues = refill_topics(ctx, short, reasons)
        issues += r_issues
        fresh = []
        for q in new_q:
            n += 1
            fresh.append({"id": f"В-{n}", "kind": "тест", "text": q["text"] + "\n" + "\n".join(
                f"{LETTERS[i]}) {o}" for i, o in enumerate(q["options"])), "outcomes": [q["outcome"]], "answer": q["answer"],
                "criteria": [], "topic": q["topic"], "options": q["options"], "answer_index": q["answer_index"]})
        fresh = [a for a in fresh if not _dup_q(a, assessments)]
        if fresh:
            bad3, v3 = verify_items(ctx, fresh)
            issues += v3
            kept = [a for a in fresh if a["id"] not in bad3]
            assessments += kept
            ev("модель", f"Замена вопросов: добавлено {len(kept)} из {len(fresh)} после повторной рецензии")
    issues += fill_lectures(ctx, modules_out)
    ev("код", "Покрытие: каждый РО — не меньше двух оценочных средств; дозаполнение при нехватке")

    want = requested_test_size((res.get("extra") or {}).get("requirements_text") or res.get("request") or "")
    def add_questions(extra_total: int = 0):
        nonlocal n
        extra_q, cov_issues = fill_coverage(ctx, assessments, extra_total)
        issues.extend(cov_issues)
        new = []
        for q in extra_q:
            n += 1
            new.append({"id": f"В-{n}", "kind": "тест", "text": q["text"] + "\n" + "\n".join(
                f"{LETTERS[i]}) {o}" for i, o in enumerate(q["options"])), "outcomes": [q["outcome"]], "answer": q["answer"],
                "criteria": [], "topic": None, "options": q["options"], "answer_index": q["answer_index"]})
        bad2, v2 = verify_items(ctx, new)
        issues.extend(v2)
        assessments.extend(a for a in new if a["id"] not in bad2)

    def short() -> bool:
        return any(sum(1 for x in assessments if o["id"] in x["outcomes"]) < 2 for o in prog["outcomes"])

    for _ in range(2):                         # отклонённые рецензентом вопросы могут снова оставить РО без проверки
        if not short():
            break
        add_questions()
    if want:
        tests = [a for a in assessments if a["kind"] == "тест"]
        if len(tests) < want:
            add_questions(want - len(tests) + 2)
        final = select_final_test([a for a in assessments if a["kind"] == "тест"], [o["id"] for o in prog["outcomes"]], want)
        for a in final:
            a["final_test"] = True
        if len(final) < want:
            issues.append(Issue("предупреждение", "content.final_test_size", f"в итоговом тесте {len(final)} вопросов из {want}"))
    # итоговая проверка покрытия: каждый РО — ≥ 2 оценочных средства
    issues += _coverage_issues(prog, assessments)
    prog["assessments"] = _public(assessments)
    internet = curated_internet(internet_list(modules_out), ctx)   # + официальные сайты из справочника до минимума
    ev("код", f"Содержание готово: {_n(sum(1 for a in assessments if a['kind'] == 'тест'), 'вопрос', 'вопроса', 'вопросов')}, "
              f"{_n(sum(1 for a in assessments if a['kind'] == 'задание'), 'задание', 'задания', 'заданий')}, "
              f"интернет-источников — {len(internet)}")
    from .services_check import check_services     # только сервисы, доступные в РФ; 18+ — не для самостоятельной работы детей
    issues += check_services({"modules": modules_out, "assessments": assessments, "extras": extras}, ctx["audience"], ctx["type"])
    from dataclasses import asdict
    return {"modules": modules_out, "extras": extras, "assessments": assessments, "internet": internet,
            "final_test": [a["id"] for a in assessments if a.get("final_test")], "final_test_requested": want,
            "search_notes": search_notes, "issues": [asdict(i) for i in issues],
            "timings": {"total": round(time.time() - t0, 1)}}


def curated_internet(internet: list[dict], ctx: dict) -> list[dict]:
    """Интернет-ресурсов меньше минимума (поиск исчерпан или не нужен) — добавить официальную документацию по
    направлению из справочника data/curated/sources.csv. Адрес проверяется запросом (страница открывается);
    не открылся — не добавляется. В офлайн-режиме (тесты) справочник не добавляется."""
    import os
    import urllib.request
    from . import library
    need = library.config()["min_internet"]
    if len(internet) >= need or os.environ.get("LIBRARY_OFFLINE") == "1":
        return internet
    f = ROOT / "data" / "curated" / "sources.csv"
    if not f.exists():
        return internet
    text = " ".join([ctx.get("title") or "", ctx.get("direction") or "", ctx.get("requirements") or ""]
                    + [m.get("title", "") for m in ctx.get("modules", [])]).lower()
    have = {re.sub(r"(index\.html?|/)$", "", x["url"].split("#")[0]) for x in internet}
    out = list(internet)
    with f.open(encoding="utf-8-sig") as fh:
        rows = [r for r in csv.DictReader(fh, delimiter=";") if r["тип"] in ("документация", "стандарт") and r["url"].startswith("https://")]
    def hits(r):
        toks = [t for t in re.findall(r"[a-zа-яё0-9+#]+", r["направление"].lower()) if len(t) >= 2 and t not in ("и", "для")]
        return sum(1 for t in toks if re.search(r"(?<![a-zа-яё])" + re.escape(t[:6]), text))
    for r in sorted((r for r in rows if hits(r)), key=lambda r: -hits(r)):
        if len(out) >= need:
            break
        u = r["url"]
        if re.sub(r"(index\.html?|/)$", "", u) in have:
            continue
        try:
            req = urllib.request.Request(u, method="GET", headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                ok = resp.status < 400
        except Exception:  # noqa: BLE001 — не открылся: не добавляем
            ok = False
        if ok:
            out.append({"title": r["название"], "url": u, "status": "подтверждено", "source": "справочник",
                        "checked": time.strftime("%d.%m.%Y")})
            have.add(re.sub(r"(index\.html?|/)$", "", u))
    return out


def internet_list(modules_out: list[dict]) -> list[dict]:
    """Интернет-ресурсы: страницы, на которые сослались темы; одна страница на разных языках (/en/) — один раз."""
    internet = []
    lang = lambda u: re.sub(r"/(en|eng|en-us)/", "/", u)  # noqa: E731
    norm = lambda u: re.sub(r"(index\.html?|/)$", "", u.split("#")[0])  # noqa: E731
    for m in modules_out:
        for mat in m["materials"]:
            if lang(mat["url"]) != mat["url"] and any(lang(norm(mat2["url"])) == lang(norm(mat["url"])) and mat2["url"] != mat["url"]
                                                       for mm in modules_out for mat2 in mm["materials"]):
                continue                     # есть та же страница без /en/ — берём русскую
            if norm(mat["url"]) not in [norm(x["url"]) for x in internet] and any(mat["url"] in t["sources"] for t in m["topics"]):
                internet.append({"title": mat["title"], "url": mat["url"], "status": "подтверждено"})
    return internet


def _edit_topic_inplace(res: dict, topic_id: str, title: str | None = None, note: str = "", gateway=None, on_event=None) -> dict:
    """Точечная правка (шаг «правки» кейса): новая формулировка темы и/или пожелание («усложни вопросы»).
    Пересобирается ТОЛЬКО содержание этой темы: поиск материалов, план лекции, задание, вопросы → рецензия →
    покрытие РО. Часы, РО, порядок тем и остальные темы не меняются. Возвращает {"topic_id", "changed", "issues"}."""
    from dataclasses import asdict
    from .llm import Gateway
    gw = gateway or Gateway()
    ev = on_event or (lambda who, what: None)
    prog, c = res["program"], res["content"]
    mod = next((m for m in prog["modules"] if any(t["id"] == topic_id for t in m["topics"])), None)
    if not mod:
        raise KeyError(f"нет темы {topic_id}")
    topic = next(t for t in mod["topics"] if t["id"] == topic_id)
    old_title = topic["title"]
    if title and title.strip():
        topic["title"] = title.strip()
    ctx = _ctx(res, gw)
    if note.strip():
        ctx["note"] = note.strip()[:500]
    one = {**mod, "topics": [topic]}
    ev("поиск", f"Тема {topic_id}: база и кэш, поиск только недостающего")
    mats, err = _gather(one, (res.get("extra") or {}).get("direction") or prog["title"], ctx["labels"], f"{prog['title']} {ctx.get('requirements') or ''}", gateway=ctx["gw"])
    ev("модель", f"Тема {topic_id}: план лекции, задание и вопросы заново")
    topics, iss, _ = module_content(one, ctx, gw, mats)
    issues = list(iss)
    if not topics:
        topic["title"] = old_title
        raise RuntimeError("модель не вернула содержание темы — тема оставлена как была")
    new_t = topics[0]
    issues += fill_lectures(ctx, [{"module_id": mod["id"], "materials": mats, "topics": [new_t]}])
    for m in c["modules"]:
        if m["module_id"] == mod["id"]:
            m["topics"] = [new_t if t["topic_id"] == topic_id else t for t in m["topics"]]
            if not any(t["topic_id"] == topic_id for t in m["topics"]):
                m["topics"].append(new_t)
            m["materials"] = list({x["url"]: x for x in m["materials"] + mats}.values())
    old = [a for a in c["assessments"] if a.get("topic") == topic_id]
    was_final = sum(1 for a in old if a.get("final_test"))
    keep = [a for a in c["assessments"] if a.get("topic") != topic_id]
    start = max([int(re.sub(r"\D", "", a["id"]) or 0) for a in c["assessments"]] + [0])
    new = _items(new_t, start)
    ev("модель", f"Рецензент: проверяю новые вопросы и задания — {len(new)} шт.")
    bad, v = verify_items(ctx, new)
    issues += v
    new = [a for a in new if not (a["kind"] == "тест" and a["id"] in bad)]
    for a in [a for a in new if a["kind"] == "тест"][:was_final]:      # итоговый тест сохраняет размер
        a["final_test"] = True
    c["assessments"] = keep + new
    c["final_test"] = [a["id"] for a in c["assessments"] if a.get("final_test")]
    prog["assessments"] = _public(c["assessments"])
    c["internet"] = curated_internet(internet_list(c["modules"]), _ctx(res, None))
    ev("код", "Покрытие РО и полнота пересчитаны")
    cov = _coverage_issues(prog, c["assessments"])
    keep_issues = [i for i in c["issues"] if i["code"] != "coverage.assessment" and i.get("where") != topic_id]
    from .services_check import check_services
    keep_issues = [i for i in keep_issues if not i.get("code", "").startswith("content.service_")]
    service_issues = check_services(c, ctx["audience"], ctx["type"])
    c["issues"] = keep_issues + [asdict(i) for i in issues + cov + service_issues]
    if err:
        c["search_notes"].append(f"тема {topic_id}: {err}")
    changed = {"topic_title": [old_title, topic["title"]] if old_title != topic["title"] else None,
               "removed": [a["id"] for a in old], "added": [a["id"] for a in new],
               "rejected": sorted(b for b in bad), "materials": len(mats)}
    return {"topic_id": topic_id, "changed": changed, "issues": [asdict(i) for i in issues + cov]}


def edit_topic(res: dict, topic_id: str, title: str | None = None, note: str = "", gateway=None, on_event=None) -> dict:
    """Commit an edit only after generation and consistency checks succeed."""
    from copy import deepcopy
    candidate = deepcopy(res)
    result = _edit_topic_inplace(candidate, topic_id, title, note, gateway, on_event)
    before = {i.get("where") for i in res["content"].get("issues", []) if i.get("code") == "coverage.assessment"}
    regressions = [i for i in result["issues"] if i.get("code") == "coverage.assessment" and i.get("where") not in before]
    wanted = res["content"].get("final_test_requested") or len(res["content"].get("final_test", []))
    if regressions or len(candidate["content"].get("final_test", [])) < wanted:
        raise RuntimeError("Правка нарушает покрытие результатов обучения или размер итогового теста. Предыдущий комплект сохранён; повторите правку.")
    res.clear()
    res.update(candidate)
    return result
