"""Материалы модулей из каталога официальной документации — бесплатно, без Yandex Search.

Каталог data/curated/docs_index.json («раздел → адрес») собирается заранее обходом оглавлений официальных сайтов
(scripts/build_docs_index.py, список сайтов — data/curated/docs_sites.json). При сборке курса:
  1. сайты подбираются по направлению программы (слова directions сайта есть в теме, модулях или запросе);
  2. разделы — по совпадению с темами модуля; русские слова темы дополняются английскими терминами
     (data/curated/docs_glossary.json), чтобы находить разделы англоязычной документации;
  3. выбранные страницы читаются напрямую (тот же сайт, ≤ 1,5 МБ, 8 с), текст хранится 7 суток в
     data/cache/docs_pages.json; модели передаются самые близкие к теме фрагменты со ссылкой на страницу.
Каталог не находит подходящих разделов — агент переходит к прежним шагам (кэш, справочник, Yandex Search).
LIBRARY_OFFLINE=1 (тесты) — страницы не читаются.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from .llm_control import BudgetStop
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "data" / "curated" / "docs_index.json"
GLOSSARY = ROOT / "data" / "curated" / "docs_glossary.json"
PAGES = ROOT / "data" / "cache" / "docs_pages.json"
TTL = 7 * 86400
_lock = threading.RLock()
_failed: dict[str, float] = {}
_down: dict[str, float] = {}     # сайт не ответил: его страницы 10 минут не читаем
BUDGET_SEC = 20                  # на чтение страниц одного модуля, чтобы зависший сайт не тормозил сборку


class _Redirect308(urllib.request.HTTPRedirectHandler):
    """Python 3.10 не следует по 308 Permanent Redirect — следуем как по 301."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        source, dest = urlsplit(req.full_url), urlsplit(newurl)
        if dest.scheme != "https" or dest.hostname != source.hostname or dest.username or dest.password:
            raise ValueError("перенаправление за пределы официального сайта")
        if code == 308:
            code = 301
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_301


_OPENER = urllib.request.build_opener(_Redirect308)
_GENERIC = {"введение", "основы", "основ", "работа", "работы", "практика", "практикум", "использование", "применение",
            "модуль", "тема", "часть", "базовые", "базовый", "обзор", "знакомство", "итоговая", "итоговый", "проект",
            "the", "and", "for", "with", "how", "using", "guide", "user", "reference", "documentation", "docs", "index",
            "introduction", "overview", "page", "next", "previous", "home", "edit", "contents"}


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-zа-яё0-9#+]+", (text or "").lower()) if len(w) >= 3 and w not in _GENERIC]


def expand(text: str, glossary: dict | None = None) -> set[str]:
    """Слова темы (первые 6 букв) + английские термины для русских слов из словаря."""
    glossary = glossary if glossary is not None else _load(GLOSSARY)
    out: set[str] = set()
    for w in _words(text):
        out.add(w[:6])
        if re.match(r"[а-яё]", w):
            for key, en in glossary.items():
                if not key.startswith("_") and w.startswith(key):
                    out.update(x[:6] for e in en for x in _words(e))
    return out


def sites_for(program_text: str, index: dict) -> set[str]:
    low = f" {program_text.lower()} "
    return {sid for sid, s in index.get("sites", {}).items() if any(d.lower() in low for d in s.get("directions", []))}


EMB_VEC = ROOT / "data" / "emb" / "docs_vectors.f32"
EMB_META = ROOT / "data" / "emb" / "docs_vectors.json"
QCACHE = ROOT / "data" / "emb" / "docs_query_cache.json"
INSTRUCT = "Instruct: Найди раздел официальной документации, который объясняет тему учебного модуля\nQuery: "
SEM_MIN = 0.45          # ниже — раздел не про тему модуля (калибровка — tests/… и прогоны)
_emb: dict = {}


def _vectors():
    """Векторы разделов каталога (scripts/build_docs_index.py --embed) или None."""
    if "m" not in _emb:
        _emb["m"] = None
        try:
            import numpy as np
            meta = json.loads(EMB_META.read_text(encoding="utf-8"))
            m = np.frombuffer(EMB_VEC.read_bytes(), dtype=np.float32).reshape(len(meta["urls"]), meta["dim"])
            _emb["m"] = (meta, m / np.linalg.norm(m, axis=1, keepdims=True), {u: i for i, u in enumerate(meta["urls"])})
        except (OSError, ValueError, ImportError, KeyError):
            pass
    return _emb["m"]


def _embed_query(text: str, model: str, gateway=None):
    import hashlib
    full = INSTRUCT + text
    key = hashlib.sha256((model + "\n" + full).encode("utf-8")).hexdigest()
    cache = _load(QCACHE)
    if key not in cache:
        from .llm import Gateway
        cache[key] = (gateway or Gateway()).embed([full], model=model, step="docs.query")[0]
        QCACHE.parent.mkdir(parents=True, exist_ok=True)
        QCACHE.write_text(json.dumps(cache), encoding="utf-8")
    return cache[key]


def find(query: str, program_text: str, limit: int = 3, index: dict | None = None, glossary: dict | None = None,
         gateway=None, semantic: bool | None = None) -> list[dict]:
    """Разделы каталога для темы модуля. Сайты — по направлению программы (а если тема называет технологию —
    только её сайты). Ранжирование: по смыслу (векторы Giga-Embeddings, если построены) или по словам
    названия и адреса раздела (русские слова темы дополняются английскими терминами)."""
    index = index if index is not None else _load(INDEX)
    sites = sites_for(program_text, index)
    if not sites:
        return []
    named = {sid for sid in sites if any(re.match(r"[a-z]", d) and re.search(r"(?<![a-z])" + re.escape(d.strip().lower()), query.lower())
                                         for d in index["sites"][sid].get("directions", []))}
    if named:                       # тема модуля сама называет технологию («Docker», «pandas») — только её сайты
        sites = named
    need = expand(query, glossary)
    pool = []
    own = {sid: {w[:6] for d in index["sites"][sid].get("directions", []) for w in _words(d)} for sid in sites}
    for e in index.get("entries", []):
        if e["site"] in sites:
            path = urlsplit(e["url"]).path.replace("/", " ").replace("-", " ").replace("_", " ")
            # 19.10: «Python/C API» и «keyword — Testing for Python keywords» для «веб-разработки на Python»
            pool.append((e, len((need - own[e["site"]]) & {w[:6] for w in _words(e["title"] + " " + path)})))
    vec = _vectors() if (semantic is not False and os.environ.get("LIBRARY_OFFLINE") != "1") else None
    scored = []
    if vec:
        meta, mat, pos = vec
        try:
            import numpy as np
            q = np.asarray(_embed_query(query, meta["model"], gateway), dtype=np.float32)
            q = q / np.linalg.norm(q)
            for e, hits in pool:
                i = pos.get(e["url"])
                if i is not None:
                    cos = float(mat[i] @ q)
                    if cos >= SEM_MIN:
                        scored.append((cos + 0.02 * hits, e))
        except BudgetStop:
            raise
        except Exception:  # noqa: BLE001 — недоступность: ранжирование по словам
            scored = []
    if not scored:
        best_hits = max((h for _, h in pool), default=0)
        scored = [(h - 0.001 * len(e["title"]), e) for e, h in pool if h and h >= max(2 if len(need) >= 3 else 1, best_hits - 1)]
    scored.sort(key=lambda x: -x[0])
    out, pages, titles = [], set(), set()
    for sc, e in scored:
        page, title = e["url"].split("#")[0], e["title"].lower()
        if page in pages or title in titles:
            continue
        pages.add(page)
        titles.add(title)
        out.append(dict(e, score=round(sc, 3)))
        if len(out) >= limit:
            break
    return out


class _Text:
    """Текст страницы без скриптов, стилей и навигации."""
    def __init__(self):
        from html.parser import HTMLParser

        class P(HTMLParser):
            def __init__(s):
                super().__init__()
                s.skip, s.parts = 0, []

            def handle_starttag(s, tag, attrs):
                if tag in ("script", "style", "nav", "footer", "header", "aside"):
                    s.skip += 1

            def handle_endtag(s, tag):
                if tag in ("script", "style", "nav", "footer", "header", "aside"):
                    s.skip = max(0, s.skip - 1)

            def handle_data(s, data):
                if not s.skip and data.strip():
                    s.parts.append(data.strip())
        self.p = P()


def read_page(url: str) -> str:
    """Страница официальной документации → текст. Перенаправления — только в пределах того же сайта."""
    host = urlsplit(url).hostname
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (ACR program agent)", "Accept-Language": "ru,en;q=0.8"})
    with _OPENER.open(req, timeout=8) as r:
        if urlsplit(r.geturl()).hostname != host:
            raise ValueError("перенаправление на другой сайт")
        if "text/html" not in r.headers.get("Content-Type", ""):
            raise ValueError("не HTML")
        data = r.read(1_500_001)
        if len(data) > 1_500_000:
            raise ValueError("страница слишком большая")
        t = _Text()
        t.p.feed(data.decode(r.headers.get_content_charset() or "utf-8", "replace"))
    text = "\n".join(t.p.parts)
    if len(text) < 300:
        raise ValueError("на странице нет текста")
    return text


def _passages(text: str, need: set[str], n: int = 3) -> list[str]:
    chunks = [text[i:i + 800] for i in range(0, len(text), 600)]
    chunks.sort(key=lambda c: len(need & {w[:6] for w in _words(c)}), reverse=True)
    return chunks[:n]


def materials(query: str, program_text: str, limit: int = 3, fetch=None, gateway=None) -> tuple[list[dict], bool]:
    """Фрагменты официальной документации для темы модуля → (материалы, все из кэша)."""
    if os.environ.get("LIBRARY_OFFLINE") == "1" and fetch is None:
        return [], True
    index = _load(INDEX)
    entries = find(query, program_text, limit + 2, index, gateway=gateway)
    if not entries:
        return [], True
    need = expand(query)
    out, cached_all = [], True
    with _lock:
        pages = _load(PAGES)
        changed = False
        now = time.time()
        for e in entries:
            page = e["url"].split("#")[0]
            saved = pages.get(page) or {}
            if now - saved.get("time", 0) < TTL and saved.get("text"):
                text, when = saved["text"], saved["time"]
            else:
                host = urlsplit(page).hostname or ""
                if now - _failed.get(page, 0) < 600 or now - _down.get(host, 0) < 600 or time.time() - now > BUDGET_SEC:
                    continue
                try:
                    text, when = (fetch or read_page)(page), now
                except (TimeoutError, OSError) as e:  # сайт не отвечает — пропускаем все его страницы
                    _failed[page] = now
                    if not isinstance(e, urllib.error.HTTPError):
                        _down[host] = now
                    continue
                except Exception:  # noqa: BLE001 — не открылась: пропускаем, не выдаём за подтверждение
                    _failed[page] = now
                    continue
                pages[page] = {"time": now, "text": text[:200_000]}
                changed, cached_all = True, False
            site = index["sites"].get(e["site"], {}).get("name", e["site"])
            ps = _passages(text, need)
            out.append({"title": f"{site}: {e['title']}", "url": e["url"], "domain": urlsplit(e["url"]).hostname,
                        "headline": ps[0][:300] if ps else "", "passages": ps, "origin": "docs_index",
                        "checked_at": dt.datetime.fromtimestamp(when, dt.timezone.utc).isoformat()})
            if len(out) >= limit:
                break
        if changed:
            PAGES.parent.mkdir(parents=True, exist_ok=True)
            tmp = PAGES.with_suffix(".tmp")
            tmp.write_text(json.dumps(pages, ensure_ascii=False), encoding="utf-8")
            tmp.replace(PAGES)
    return out, cached_all
