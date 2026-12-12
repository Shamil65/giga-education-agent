"""Слайды лекций (.pptx) — шаг 8, обязательный пункт кейса («планы лекций и слайды в .pptx хотя бы для одного модуля»).

Для чего делать слайды, определяет код по запросу:
  «слайды для первых двух занятий» → темы занятий 1–2 по календарному графику;
  «слайды для занятий 3 и 4» → занятия 3 и 4;
  «слайды для модуля про pandas» → модуль, в названии/темах которого есть слово из запроса;
  ничего не сказано → первый модуль.
Текст слайдов пишет GigaChat по плану лекции и найденным материалам темы (шаг «Содержание»); вёрстку делает код
(python-pptx): титул, план, слайды по темам (заголовок раздела = тема учебного плана), вопросы для самопроверки
из проверенного банка (без ключей), источники со ссылками. Код ограничивает объём текста на слайде.
"""
from __future__ import annotations

from .llm_control import BudgetStop

import re
from pathlib import Path

from pydantic import Field

from .generate import _Lists
from .skills import skill_prompt

MAX_BULLETS, MAX_CHARS = 5, 140


class SlideOut(_Lists):
    title: str = Field(..., description="заголовок слайда")
    bullets: list[str] = Field(default_factory=list, description="3–5 коротких тезисов")
    code: str = Field("", description="короткий пример кода (до 8 строк) или пустая строка")
    notes: str = Field("", description="заметки для преподавателя: что сказать, какой пример показать")


class DeckOut(_Lists):
    slides: list[SlideOut] = Field(default_factory=list, description="4–7 слайдов по теме")


# ---------------------------------------------------------------- для каких тем

_NUM = {"перв": 1, "одн": 1, "дв": 2, "тр": 3, "четыр": 4, "пят": 5, "шест": 6}


def _n(word: str) -> int | None:
    if word.isdigit():
        return int(word)
    for k, v in _NUM.items():
        if word.lower().startswith(k):
            return v
    return None


def slide_targets(request: str, program: dict, calendar: list[dict]) -> tuple[list[dict], str]:
    """→ ([{"title": заголовок колоды, "topics": [id тем]}], пояснение). Колода = занятие или модуль."""
    t = (request or "").lower()
    seg = t[t.find("слайд"):] if "слайд" in t else ""
    sessions_topics = [sorted({it.split()[0] for it in s["items"] if re.match(r"\d+\.\d+", it)}, key=lambda x: [int(p) for p in x.split(".")])
                       for s in calendar]
    hours_in = [{} for _ in calendar]                       # занятие → {тема: часы в этом занятии}
    for i, s in enumerate(calendar):
        for it in s["items"]:
            m0 = re.match(r"(\d+\.\d+)\s+\S+\s+(\d+)", it)
            if m0:
                hours_in[i][m0.group(1)] = hours_in[i].get(m0.group(1), 0) + int(m0.group(2))
    titles = {tp["id"]: tp["title"] for m in program["modules"] for tp in m["topics"]}

    m = re.search(r"(?:для|к)\s+(?:перв\w+\s+)?(\w+)\s+(?:перв\w+\s+)?заняти", seg)
    m2 = re.search(r"заняти\w*\s+(\d+)\s*(?:и|,|-|–)\s*(\d+)", seg)
    if m2:
        nums = list(range(int(m2.group(1)), int(m2.group(2)) + 1))
    elif m and _n(m.group(1)):
        nums = list(range(1, _n(m.group(1)) + 1))
    else:
        nums = []
    if nums and calendar:
        decks = []
        for k in nums:
            if k > len(sessions_topics):
                continue
            share = {}
            for tid in sessions_topics[k - 1]:              # доля темы в этом занятии: (с какой части, по какую)
                tot = sum(h.get(tid, 0) for h in hours_in) or 1
                before = sum(h.get(tid, 0) for h in hours_in[:k - 1])
                share[tid] = (before / tot, (before + hours_in[k - 1].get(tid, 0)) / tot)
            decks.append({"title": f"Занятие {k}", "topics": sessions_topics[k - 1], "share": share})
        return [d for d in decks if d["topics"]], f"по запросу — занятия {', '.join(map(str, nums))} календарного графика"

    mm = re.search(r"модул\w*\s+(?:про|по|о|об)\s+([^.,;\n]+)", seg)
    if mm:
        words = {w[:5] for w in re.findall(r"[a-zа-яё0-9]+", mm.group(1)) if len(w) >= 3}
        best, score = None, 0
        for mod in program["modules"]:
            text = (mod["title"] + " " + " ".join(tp["title"] for tp in mod["topics"])).lower()
            sc = sum(1 for w in words if w in text)
            if sc > score:
                best, score = mod, sc
        if best:
            return ([{"title": f"Модуль {best['id']}. {best['title']}", "topics": [tp["id"] for tp in best["topics"]]}],
                    f"по запросу — модуль «{best['title']}»")
    first = program["modules"][0]
    return ([{"title": f"Модуль {first['id']}. {first['title']}", "topics": [tp["id"] for tp in first["topics"]]}],
            "в запросе не указано — первый модуль (кейс: слайды хотя бы для одного модуля)")


# ---------------------------------------------------------------- текст слайдов

SLIDES_SYSTEM = skill_prompt("slides")   # инструкция — skills/slides/SKILL.md


def _clean_bullets(items: list[str]) -> list[str]:
    out = []
    for b in items:
        b = re.sub(r"\s+", " ", str(b)).strip(" -•")
        if b:
            out.append(b if len(b) <= MAX_CHARS else b[:MAX_CHARS - 1].rsplit(" ", 1)[0] + "…")
    return out[:MAX_BULLETS]


def topic_slides(ctx: dict, topic: dict, tc: dict, mats: list[dict], gw) -> list[dict]:
    mat_txt = "\n".join(f"- {m['title']}: {' '.join(m.get('passages') or [])[:300]}" for m in mats if m["url"] in tc.get("sources", [])) \
        or "(материалы не найдены — опирайся на план)"
    from .requirements_context import prompt as requirements_prompt
    user = (f"Программа: {ctx['title']}, аудитория: {ctx['audience']}.\nТема {topic['id']}. {topic['title']}\n"
            f"План лекции:\n" + "\n".join(f"- {x}" for x in tc.get("lecture") or []) + f"\n\nМатериалы:\n{mat_txt}")
    try:
        out = gw.json_call(DeckOut, [{"role": "system", "content": SLIDES_SYSTEM}, {"role": "user", "content": user + requirements_prompt(ctx)}],
                           max_tokens=3000, step=f"slides.{topic['id']}")
        slides = [{"title": s.title.strip()[:90], "bullets": _clean_bullets(s.bullets),
                   "code": "\n".join(s.code.strip().splitlines()[:10]), "notes": s.notes.strip()}
                  for s in out.slides if s.title.strip()][:8]
    except BudgetStop:
        raise
    except Exception:  # noqa: BLE001 — нет ответа модели: слайд по плану лекции, чтобы колода не пропала
        slides = []
    if not slides and tc.get("lecture"):
        slides = [{"title": topic["title"], "bullets": _clean_bullets(tc["lecture"]), "code": "", "notes": ""}]
    return slides


# ---------------------------------------------------------------- вёрстка

def render(decks: list[dict], program: dict, path: Path) -> int:
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.util import Emu, Pt

    prs = Presentation()
    prs.slide_width, prs.slide_height = Emu(12192000), Emu(6858000)      # 16:9
    W, H = prs.slide_width, prs.slide_height
    blue, grey = RGBColor(0x1F, 0x4E, 0x8C), RGBColor(0x55, 0x5B, 0x66)
    n = 0

    def box(slide, x, y, w, h, text, size=20, bold=False, color=None, font=None):
        tb = slide.shapes.add_textbox(x, y, w, h)
        tf = tb.text_frame
        tf.word_wrap = True
        for i, line in enumerate(text.split("\n") if isinstance(text, str) else text):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.text = line
            for r in p.runs:
                r.font.size, r.font.bold = Pt(size), bold
                if color is not None:
                    r.font.color.rgb = color
                if font:
                    r.font.name = font
        return tb

    def bar(slide):
        from pptx.enum.shapes import MSO_SHAPE
        r = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, 0, 0, W, Emu(180000))
        r.fill.solid()
        r.fill.fore_color.rgb = blue
        r.line.fill.background()

    def footer(slide):
        nonlocal n
        n += 1
        bar(slide)
        box(slide, Emu(457200), H - Emu(457200), W - Emu(1828800), Emu(320000), program["title"], 11, color=grey)
        box(slide, W - Emu(1143000), H - Emu(457200), Emu(700000), Emu(320000), str(n), 11, color=grey)

    blank = prs.slide_layouts[6]
    for d in decks:
        s = prs.slides.add_slide(blank)
        box(s, Emu(685800), Emu(1800000), W - Emu(1371600), Emu(1200000), d["title"], 40, True, blue)
        box(s, Emu(685800), Emu(3100000), W - Emu(1371600), Emu(1500000),
            "\n".join(f"Тема {tid}. {d['titles'][tid]}" for tid in d["topics"]), 22, color=grey)
        footer(s)
        for tid in d["topics"]:
            for sl in d["slides"].get(tid, []):
                s = prs.slides.add_slide(blank)
                box(s, Emu(685800), Emu(360000), W - Emu(1371600), Emu(400000), f"Тема {tid}. {d['titles'][tid]}", 14, color=grey)
                box(s, Emu(685800), Emu(760000), W - Emu(1371600), Emu(900000), sl["title"], 30, True, blue)
                has_code = bool(sl.get("code"))
                bw = (W - Emu(1371600)) // 2 if has_code else W - Emu(1371600)
                box(s, Emu(685800), Emu(1750000), bw, H - Emu(2700000), "\n".join(f"• {b}" for b in sl["bullets"]), 20)
                if has_code:
                    box(s, Emu(685800) + bw + Emu(200000), Emu(1750000), bw - Emu(200000), H - Emu(2700000), sl["code"], 15,
                        font="Consolas")
                if sl.get("notes"):
                    s.notes_slide.notes_text_frame.text = sl["notes"]
                footer(s)
        if d.get("questions"):
            s = prs.slides.add_slide(blank)
            box(s, Emu(685800), Emu(500000), W - Emu(1371600), Emu(800000), "Проверь себя", 30, True, blue)
            box(s, Emu(685800), Emu(1500000), W - Emu(1371600), H - Emu(2400000),
                "\n".join(f"{i}. {q}" for i, q in enumerate(d["questions"][:5], 1)), 18)
            footer(s)
        if d.get("sources"):
            s = prs.slides.add_slide(blank)
            box(s, Emu(685800), Emu(500000), W - Emu(1371600), Emu(800000), "Источники", 30, True, blue)
            box(s, Emu(685800), Emu(1500000), W - Emu(1371600), H - Emu(2400000), "\n".join(d["sources"][:8]), 14)
            footer(s)
    path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(path))
    return n


def build_slides(res: dict, path: Path, gateway=None) -> dict:
    """После шага «Содержание». Возвращает {"decks": [{"title", "topics", "slides": n}], "why", "slides_total"}."""
    from concurrent.futures import ThreadPoolExecutor

    from .llm import Gateway
    prog, content = res["program"], res.get("content") or {}
    gw = gateway or Gateway()
    targets, why = slide_targets((res.get("extra") or {}).get("requirements_text") or res.get("request") or "", prog, res.get("calendar") or [])
    tc_by = {t["topic_id"]: (t, m["materials"]) for m in content.get("modules", []) for t in m["topics"]}
    topics = {tp["id"]: tp for m in prog["modules"] for tp in m["topics"]}
    req = prog.get("request") or {}
    ctx = {"title": prog["title"], "audience": req.get("audience") or "—",
           "requirements": (res.get("extra") or {}).get("requirements_text") or res.get("request", "")}
    need = sorted({tid for d in targets for tid in d["topics"] if tid in topics})

    def one(tid):
        tc, mats = tc_by.get(tid, ({}, []))
        return tid, topic_slides(ctx, topics[tid], tc, mats, gw)

    with ThreadPoolExecutor(max_workers=2) as ex:
        made = dict(ex.map(one, need))
    tests = [a for a in content.get("assessments", []) if a["kind"] == "тест"]
    decks = []
    for d in targets:
        tids = [t for t in d["topics"] if t in topics]
        srcs = list(dict.fromkeys(u for t in tids for u in tc_by.get(t, ({}, []))[0].get("sources", [])))
        from .export_kit import question_stem
        qs = [question_stem(a) for a in tests if a.get("topic") in tids]
        part = {}
        for t in tids:
            sl = made.get(t, [])
            a, b = (d.get("share") or {}).get(t, (0.0, 1.0))
            i0, i1 = round(a * len(sl)), round(b * len(sl))
            part[t] = sl[i0:max(i1, i0 + 1)] if sl else []
        cont = {t for t in tids if (d.get("share") or {}).get(t, (0, 1))[0] > 0}
        decks.append({"title": d["title"], "topics": tids, "cont": cont,
                      "titles": {t: topics[t]["title"] + (" (продолжение)" if t in cont else "") for t in tids},
                      "slides": part, "questions": qs, "sources": srcs})
    total = render(decks, prog, path)
    return {"why": why, "slides_total": total,
            "decks": [{"title": d["title"], "topics": d["topics"], "slides": sum(len(v) for v in d["slides"].values())} for d in decks]}
