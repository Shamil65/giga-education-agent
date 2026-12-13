"""Книги из каталога Российской государственной библиотеки (search.rsl.ru) — бесплатно, без Yandex Search.

Зачем: литературу нельзя выдумывать (кейс, требование G4). Поэтому книги не придумывает модель:
  1. код ищет в каталоге РГБ по направлению и темам программы и отбирает свежие издания (книги, не диссертации);
  2. модель выбирает из нумерованного списка номера (как трудовые функции) — выдумать книгу так нельзя;
  3. книгу, которую модель всё же назвала сама, код ищет в каталоге по фамилии автора и названию;
     не нашлась — в программу не попадает, а уходит методисту в «Лист проверки».
Описание книги (автор, название, город, издательство, год, страницы, ISBN, ссылка на запись) берётся из записи
каталога, а не из текста модели.

Каталог отвечает на тот же запрос, что и его сайт (форма поиска → JSON с HTML-выдачей). Запросы идут по одному,
не чаще раза в секунду, ответы кэшируются на 30 суток (data/cache/rsl_cache.json). Каталог недоступен —
LibraryUnavailable, агент продолжает по старой схеме и помечает книги «не подтверждено».
LIBRARY_OFFLINE=1 (тесты) — сеть не используется.
"""
from __future__ import annotations

import datetime as dt
import html as htmllib
import http.cookiejar
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "data" / "curated" / "library.json"
CACHE = ROOT / "data" / "cache" / "rsl_cache.json"
SITE = "https://search.rsl.ru"
RECORD = SITE + "/ru/record/{}"

DEFAULTS = {"min_main": 4, "min_extra": 3, "min_internet": 5, "years_back": 8, "max_candidates": 16,
            "max_queries": 6, "min_pages": 60, "cache_days": 30, "timeout_sec": 10, "pause_sec": 1.0}

PARSER = 2          # версия разбора выдачи: кэш с другой версией перечитывается
_lock = threading.Lock()
_session: dict = {}
_last = [0.0]
_down: dict = {}     # каталог не ответил: 10 минут не ждём его снова (иначе каждый запрос — таймаут)
DOWN_SEC = 600


class LibraryUnavailable(RuntimeError):
    """Каталог РГБ не ответил (нет сети, сбой, офлайн-режим)."""


def config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update({k: v for k, v in json.loads(CONFIG.read_text(encoding="utf-8")).items() if not k.startswith("_")})
    except (OSError, ValueError):
        pass
    return cfg


# ---------------------------------------------------------------- разбор выдачи

def _text(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", htmllib.unescape(s)).strip()


def _initials(author: str) -> str:
    """«Цуканова, Нина Ивановна.» → «Цуканова, Н. И.»"""
    author = author.strip().rstrip(".")
    if "," not in author:
        return author
    sur, rest = author.split(",", 1)
    ini = " ".join(f"{p[0]}." for p in re.findall(r"[A-ZА-ЯЁ][a-zа-яё-]*", rest))
    return f"{sur.strip()}, {ini}".strip(", ")


def parse_record(rid: str, author: str, main: str, cat: str = "") -> dict | None:
    """Одна запись выдачи → книга. None — не книга (диссертация, автореферат, статья, без выходных данных)."""
    main = _text(main)
    author = _text(author)
    low = main.lower()
    if cat == "rsl07" or re.search(r"дис\.|диссертац|автореф|конференц|сборник|материалы\s|труды|тезисы|\sт\.\s\d", low):
        return None
    main = re.sub(r"\s*\[Текст\]", "", main)
    segs = [x.strip() for x in main.split(" - ")]
    imprint = pages = edition = None
    for seg in segs[1:]:
        if imprint is None:
            imprint = re.match(r"(?P<place>[^:]{2,60}?)\s:\s(?P<pub>[^,]{2,80}?),\s(?:cop\.\s|©\s?)?(?P<year>(?:19|20)\d{2})", seg)
        if pages is None:
            pages = re.match(r"(\d{2,4})(?:,\s\[\d+\])?\sс\.", seg)
        if edition is None:
            edition = re.match(r"\d+-е изд[^-]*?\.", seg)
    if not imprint:
        return None
    m = imprint
    isbn = re.search(r"ISBN\s([\dXx-]{10,17})", main)
    head = segs[0].split(" / ")[0]
    parts = [p.strip() for p in head.split(" : ")]
    title = parts[0].split(" = ")[0].strip()
    sub = next((p for p in parts[1:] if len(p) <= 60 and p.lower() not in title.lower() and not p.startswith("[")), "")       # «учебное пособие», «практическое руководство»
    resp = segs[0].split(" / ", 1)[1].split(" ; ")[0].split("; [")[0].strip().rstrip(".") if " / " in segs[0] else ""
    year = int(m.group("year"))
    ref = f"{_initials(author).rstrip('.')}. " if author else ""
    ref += title + (f" : {sub}" if sub else "") + (f" / {resp}" if resp else "") + "."
    if edition:
        ref += f" — {edition.group(0).strip()}"
    ref += f" — {m.group('place').strip()} : {m.group('pub').strip()}, {year}."
    if pages:
        ref += f" — {pages.group(1)} с."
    if isbn:
        ref += f" — ISBN {isbn.group(1)}."
    return {"id": rid, "title": title, "subtitle": sub, "author": _initials(author) or resp,
            "place": m.group("place").strip(), "publisher": m.group("pub").strip(), "year": str(year),
            "pages": int(pages.group(1)) if pages else None, "isbn": isbn.group(1) if isbn else "",
            "url": RECORD.format(rid), "ref": ref.replace("..", "."), "descr": main[:600]}


def parse_html(content: str) -> list[dict]:
    out = []
    for block in re.split(r'<div class="row search-container[^"]*"', content)[1:]:
        rid = re.match(r'\s*data-id="(\d+)"', block)
        if not rid:
            continue
        cat = re.search(r'data-cat="(\w+)"', block)
        au = re.search(r'class="js-item-authorinfo"[^>]*>(.*?)</b>', block, re.S)
        mi = re.search(r'class="js-item-maininfo"[^>]*>(.*?)</span>', block, re.S)
        if not mi:
            continue
        rec = parse_record(rid.group(1), au.group(1) if au else "", mi.group(1), cat.group(1) if cat else "")
        if rec:
            out.append(rec)
    return out


# ---------------------------------------------------------------- сеть и кэш

def _cache() -> dict:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_cache(c: dict) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CACHE)


def _opener(timeout: int):
    if _session.get("op") and time.time() - _session.get("t", 0) < 1800:
        return _session["op"], _session["tok"]
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent", "Mozilla/5.0 (ACR program agent; catalog lookup)")]
    page = op.open(SITE + "/ru/search", timeout=timeout).read().decode("utf-8", "ignore")
    tok = re.search(r'name="csrf-token" content="([^"]+)"', page)
    if not tok:
        raise LibraryUnavailable("каталог РГБ: не найден ключ формы поиска")
    _session.update(op=op, tok=tok.group(1), t=time.time())
    return op, tok.group(1)


def fetch(query: str, cfg: dict) -> str:
    """HTML выдачи каталога по запросу (первые 10 записей). Заменяется в тестах."""
    if os.environ.get("LIBRARY_OFFLINE") == "1":
        raise LibraryUnavailable("каталог РГБ отключён (LIBRARY_OFFLINE=1)")
    try:
        op, tok = _opener(cfg["timeout_sec"])
        wait = cfg["pause_sec"] - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        data = urllib.parse.urlencode({"SearchFilterForm[search]": query, "_csrf": tok}).encode()
        req = urllib.request.Request(SITE + "/site/ajax-search?language=ru", data=data,
                                     headers={"X-CSRF-Token": tok, "X-Requested-With": "XMLHttpRequest"})
        raw = op.open(req, timeout=cfg["timeout_sec"]).read()
        _last[0] = time.time()
        return json.loads(raw).get("content") or ""
    except LibraryUnavailable:
        raise
    except Exception as e:  # noqa: BLE001 — сеть, HTTP, JSON: для агента это «каталог недоступен»
        _session.clear()
        raise LibraryUnavailable(f"каталог РГБ недоступен: {type(e).__name__}: {e}"[:200]) from e


def search(query: str, cfg: dict | None = None) -> list[dict]:
    """Книги по запросу (из кэша, если запрос был за последние cache_days суток)."""
    cfg = cfg or config()
    q = re.sub(r"\s+", " ", query).strip()[:200]
    if not q:
        return []
    with _lock:
        c = _cache()
        hit = c.get(q.lower())
        if hit and hit.get("v") == PARSER and time.time() - hit.get("t", 0) < cfg["cache_days"] * 86400:
            return hit["books"]
        if _down and time.time() - _down["t"] < DOWN_SEC:
            raise LibraryUnavailable(_down["why"])
        try:
            books = parse_html(fetch(q, cfg))
        except LibraryUnavailable as e:
            if os.environ.get("LIBRARY_OFFLINE") != "1":
                _down.update(t=time.time(), why=f"{e} (повтор через {DOWN_SEC // 60} мин)")
            raise
        c = _cache()
        c[q.lower()] = {"t": time.time(), "v": PARSER, "books": books}
        _save_cache(c)
        return books


# ---------------------------------------------------------------- подбор и сверка

_STOP = {"основы", "введение", "работа", "работы", "применение", "использование", "практика", "практикум", "курс",
         "модуль", "тема", "часть", "базовый", "базовые", "основ", "для", "как", "при", "итоговая", "аттестация",
         "проект", "проекта", "защита", "программа", "программы", "повышение", "квалификации", "обучение"}


def _words(s: str) -> set[str]:
    return {w[:6] for w in re.findall(r"[a-zа-яё0-9+#]+", (s or "").lower()) if len(w) >= 3 and w not in _STOP}


def queries_for(ctx: dict, limit: int) -> list[str]:
    """Запросы к каталогу: направление программы, затем названия модулей (без служебных слов)."""
    out: list[str] = []
    for s in [ctx.get("direction") or "", ctx.get("title") or ""] + [m.get("title", "") for m in ctx.get("modules", [])]:
        s = re.sub(r"[«»\"()]", " ", s)
        s = re.sub(r"^\s*(модуль|тема)\s*\d*[.:]?\s*", "", s, flags=re.I)
        words = [w for w in re.findall(r"[A-Za-zА-Яа-яЁё0-9+#-]+", s) if w.lower() not in _STOP and len(w) >= 2]
        q = " ".join(words[:5])
        if len(q) >= 4 and q.lower() not in [x.lower() for x in out]:
            out.append(q)
        if len(out) >= limit:
            break
    return out


def candidates(ctx: dict, cfg: dict | None = None) -> list[dict]:
    """Свежие книги из каталога по темам программы, лучшие сверху (совпадение с темами, затем новизна)."""
    cfg = cfg or config()
    min_year = dt.date.today().year - cfg["years_back"]
    topic = _words(" ".join([ctx.get("title") or "", ctx.get("direction") or ""] + [m.get("title", "") for m in ctx.get("modules", [])]))
    found: dict[str, dict] = {}
    score: dict[str, float] = {}
    qs = queries_for(ctx, cfg["max_queries"])
    school = bool(re.search(r"школ|класс|дет|подрост", (ctx.get("audience") or "").lower()))
    wider = [f"{qs[0]} для школьников" if school else f"{qs[0]} учебное пособие", f"{qs[0]} для начинающих"] if qs else []
    raw = 0
    for q in qs + wider:
        if q in wider and len(found) >= cfg["min_main"] + cfg["min_extra"] + 2:
            break                                   # расширенные запросы — только если книг мало
        res = search(q, cfg)
        raw += len(res)
        for b in res:
            if int(b["year"]) < min_year or (b.get("pages") or 0) < cfg["min_pages"]:
                continue
            key = " ".join(sorted(_words(b["title"])))
            if not key or key in {" ".join(sorted(_words(x["title"]))) for x in found.values() if x["id"] != b["id"]}:
                continue
            found.setdefault(b["id"], b)
            overlap = len(_words(b["title"] + " " + b.get("subtitle", "")) & topic)
            score[b["id"]] = score.get(b["id"], 0) + 1 + overlap + (int(b["year"]) - min_year) / 10
    if qs and not raw:          # каталог «отвечает», но без единой записи (сбой, сменилась разметка): не доверяем ему
        raise LibraryUnavailable("каталог РГБ не вернул ни одной записи — проверка книг по каталогу пропущена")
    ranked = sorted(found.values(), key=lambda b: -score[b["id"]])
    return ranked[:cfg["max_candidates"]]


def verify(title: str, author: str = "", cfg: dict | None = None) -> dict | None:
    """Книга, названная моделью, → запись каталога или None. Совпасть должны фамилия автора (если указан)
    и не меньше 60 % значимых слов названия."""
    cfg = cfg or config()
    sur = (re.findall(r"[A-Za-zА-Яа-яЁё-]{3,}", author or "") or [""])[0]
    want = _words(title)
    if not want:
        return None
    for q in ([f"{sur} {title}"] if sur else []) + [title]:
        for b in search(q, cfg):
            have = _words(b["title"] + " " + b.get("subtitle", ""))
            if len(want & have) < max(1, 0.6 * len(want)):
                continue
            if sur and sur[:5].lower() not in (b["author"] + " " + b["descr"]).lower():
                continue
            return b
    return None


def as_item(b: dict, how: str) -> dict:
    """Запись каталога → элемент списка литературы программы."""
    return {"title": b["title"], "author": b["author"], "publisher": b["publisher"], "year": b["year"],
            "place": b.get("place", ""), "pages": b.get("pages"), "isbn": b.get("isbn", ""), "ref": b["ref"],
            "url": b["url"], "status": "подтверждено", "source": "каталог РГБ", "how": how}
