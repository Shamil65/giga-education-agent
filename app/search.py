"""Поиск материалов и проверка источников по доверенным доменам через Yandex Search API (шаги 8–9).

Зачем: лекции, задания и тесты пишутся не «по памяти модели», а по выжимкам из первоисточников
(официальная документация, нормативка), а литература проверяется на существование (каталоги РГБ, издательства).

    search(query, domains)      — синхронный запрос с ограничением site:…, только доверенные домены в ответе
    domains_for(text)           — какие доверенные домены подключить к теме (по ключевым словам)
    verify_book(title, author)  — книга найдена в каталоге/у издательства → ссылка, иначе «не подтверждено»

Деньги: синхронный запрос ≈ 0,49 ₽ (тариф в trusted_domains.json → api). Лимит в рублях за сутки (МСК) — в коде:
при превышении SearchUnavailable, агент работает по своей базе и белому списку и помечает «не подтверждено».
Кэш — data/cache/search_cache.json (повтор того же запроса бесплатный). Учёт — logs/search_usage.jsonl.
Параметры поиска задаются через окружение (YANDEX_SEARCH_API_KEY, YANDEX_FOLDER_ID).

    python3 -m app.search "pandas группировка данных"            # один запрос (≈0,5 ₽) — проверка ключа и формата
    python3 -m app.search "pandas группировка" --dry             # показать запрос и домены, без обращения к API
"""
from __future__ import annotations

import base64
import csv
import datetime as dt
import hashlib
import json
import math
from urllib.parse import urlsplit
import os
import re
import sys
import time
import threading
from functools import wraps
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "data" / "curated" / "trusted_domains.json"
SOURCES = ROOT / "data" / "curated" / "sources.csv"
CACHE = ROOT / "data" / "cache" / "search_cache.json"
USAGE = ROOT / "logs" / "search_usage.jsonl"
MSK = dt.timezone(dt.timedelta(hours=3))


class SearchUnavailable(RuntimeError):
    """Нет ключа, исчерпан дневной лимит или API недоступен — агент переходит на запасной режим."""


# ---------------------------------------------------------------- доверенные домены

def load_config() -> dict:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    docs = {d["domain"]: {"domain": d["domain"], "keywords": [k.lower() for k in d["keywords"]]} for d in cfg["docs"]}
    if SOURCES.exists():                       # официальная документация из белого списка источников
        with SOURCES.open(encoding="utf-8-sig") as f:
            for r in csv.DictReader(f, delimiter=";"):
                site = _base((r.get("издатель_или_сайт") or "").strip())
                if "." not in site or " " in site or r.get("тип") == "норматив":
                    continue
                kw = docs.setdefault(site, {"domain": site, "keywords": []})["keywords"]
                parts = site.split(".")
                label = parts[1] if parts[0] in ("docs", "developer", "developers") and len(parts) > 2 else parts[0]
                # ключи: имя продукта из домена (pandas, postgresql, kubernetes) + направление целой фразой
                for k in (label, r["направление"].lower()):
                    if len(k) >= 3 and k not in kw:
                        kw.append(k)
    docs = {_base(d): {**v, "domain": _base(d)} for d, v in docs.items()}
    cfg["docs_index"] = list(docs.values())
    return cfg


def _base(domain: str) -> str:
    return domain.lower().removeprefix("www.")


def is_trusted(domain: str, allowed: list[str]) -> bool:
    d = _base(domain)
    return any(d == _base(a) or d.endswith("." + _base(a)) for a in allowed)


def domains_for(text: str, cfg: dict | None = None, limit: int | None = None) -> list[str]:
    """Домены документации, чьи ключевые слова встречаются в теме (по началу слова). Порядок — по числу совпадений."""
    cfg = cfg or load_config()
    limit = limit or cfg["api"]["max_sites_per_query"]
    t = " " + re.sub(r"[^a-zа-яё0-9+#./ -]+", " ", (text or "").lower()) + " "
    scored = []
    for d in cfg["docs_index"]:
        hits = sum(1 for k in d["keywords"] if k and f" {k.strip()}" in t)        # с начала слова: «sql» в «sql-запросы»
        if hits:
            scored.append((hits, d["domain"]))
    return [d for _, d in sorted(scored, key=lambda x: (-x[0], x[1]))][:limit]


def build_query(text: str, domains: list[str]) -> str:
    """Текст + (site:a | site:b …); весь запрос ≤ 400 символов (ограничение API) — лишние домены отбрасываются."""
    text = re.sub(r"\s+", " ", text).strip()[:200]
    sites: list[str] = []
    for d in domains:
        cand = sites + [f"site:{_base(d)}"]
        if len(f"{text} ({' | '.join(cand)})") > 400:
            break
        sites = cand
    return f"{text} ({' | '.join(sites)})" if sites else text


# ---------------------------------------------------------------- ответ Яндекса (XML)

def _txt(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def parse_xml(raw: bytes | str) -> list[dict]:
    """XML выдачи → [{url, domain, title, headline, passages}]. Ошибка «ничего не найдено» (код 15) → []."""
    root = ET.fromstring(raw if isinstance(raw, bytes) else raw.encode("utf-8"))
    err = root.find("./response/error")
    if err is not None:
        if err.get("code") == "15":
            return []
        raise SearchUnavailable(f"Yandex Search: ошибка {err.get('code')}: {_txt(err)}")
    out = []
    for doc in root.iter("doc"):
        out.append({"url": _txt(doc.find("url")), "domain": _txt(doc.find("domain")), "title": _txt(doc.find("title")),
                    "headline": _txt(doc.find("headline")),
                    "passages": [_txt(p) for p in doc.findall("./passages/passage")]})
    return out


# ---------------------------------------------------------------- ключ, лимит, кэш

def _env() -> tuple[str, str]:
    key, folder = os.environ.get("YANDEX_SEARCH_API_KEY"), os.environ.get("YANDEX_FOLDER_ID")
    if not (key and folder):
        raise SearchUnavailable("Задайте YANDEX_SEARCH_API_KEY и YANDEX_FOLDER_ID")
    return key, folder


def spent_today() -> float:
    if not USAGE.exists():
        return 0.0
    today = dt.datetime.now(MSK).strftime("%Y-%m-%d")
    total = 0.0
    for line in USAGE.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            raise SearchUnavailable("Журнал расходов повреждён: новые платные запросы остановлены") from None
        if not isinstance(r, dict) or not isinstance(r.get("rub", 0), (int, float)) or not math.isfinite(r.get("rub", 0)):
            raise SearchUnavailable("Некорректная запись расходов: новые платные запросы остановлены")
        if r.get("date") == today:
            if r.get("kind") == "budget_reset":
                total = 0.0
            else:
                total += r.get("rub") or 0.0
    return total


def _log(rec: dict) -> None:
    USAGE.parent.mkdir(parents=True, exist_ok=True)
    with USAGE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _cache() -> dict:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    except ValueError:
        return {}


def _post(url: str, body: dict, key: str, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Authorization": f"Api-Key {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------- поиск

_search_lock = threading.RLock()


def _serialized(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        # Budget check, request, accounting and cache update form one transaction.
        with _search_lock:
            USAGE.parent.mkdir(parents=True, exist_ok=True)
            with USAGE.with_suffix(".lock").open("a+") as lockfile:
                try:
                    import fcntl
                except ImportError:
                    fcntl = None  # Windows local tests; production Linux uses interprocess locking.
                if fcntl: fcntl.flock(lockfile, fcntl.LOCK_EX)
                try:
                    return fn(*args, **kwargs)
                finally:
                    if fcntl: fcntl.flock(lockfile, fcntl.LOCK_UN)
    return wrapped


@_serialized
def reset_budget_today(reason: str = "По запросу пользователя") -> dict:
    """Start a fresh daily allowance, preserving the complete usage history."""
    rec = {"date": dt.datetime.now(MSK).strftime("%Y-%m-%d"), "ts": dt.datetime.now(MSK).isoformat(),
           "kind": "budget_reset", "previous_estimate_rub": round(spent_today(), 6), "rub": 0, "reason": reason}
    _log(rec)
    return rec


_last_request = 0.0


_down: dict = {}     # Yandex отказал (нет денег 402, ключ удалён 401/403, лимит 429, сеть): 10 минут не обращаемся
DOWN_SEC = 600


@_serialized
def search(text: str, domains: list[str] | None = None, cfg: dict | None = None, post=None) -> dict:
    """Синхронный поиск. Возвращает {"query", "results": [только доверенные домены], "cached", "rub"}.
    domains=None — домены подбираются по теме; пустой список — без ограничения сайтами (результаты всё равно фильтруются
    по общему белому списку: документация + нормативка + книги)."""
    cfg = cfg or load_config()
    api = cfg["api"]
    if domains is None:
        domains = domains_for(text, cfg)
    q = build_query(text, domains)
    allowed = domains or ([d["domain"] for d in cfg["docs_index"]] + cfg["norms"] + cfg["books"])
    key_c = hashlib.sha256(q.encode("utf-8")).hexdigest()
    cache = _cache()
    if key_c in cache:
        return {"query": q, "results": cache[key_c], "cached": True, "rub": 0.0}
    if spent_today() + api["price_sync_rub"] > api["daily_limit_rub"]:
        raise SearchUnavailable(
            f"Достигнут внутренний расчётный лимит поиска: {spent_today():.2f} из {api['daily_limit_rub']} ₽ за сутки МСК. "
            "Это оценка приложения, а не баланс или фактическое списание Yandex Cloud. "
            "Лимит обновляется в 00:00 МСК; используются кэш и локальная база.")
    if _down and time.time() - _down["t"] < DOWN_SEC:
        raise SearchUnavailable(_down["why"])
    key, folder = _env()
    body = {"query": {"searchType": "SEARCH_TYPE_RU", "queryText": q, "familyMode": "FAMILY_MODE_MODERATE"},
            "groupSpec": {"groupMode": "GROUP_MODE_DEEP", "groupsOnPage": str(api["groups_on_page"]), "docsInGroup": "1"},
            "maxPassages": str(api["max_passages"]), "l10n": "LOCALIZATION_RU", "folderId": folder,
            "responseFormat": "FORMAT_XML"}
    rate_path = USAGE.with_suffix(".last_request")
    try: last = float(rate_path.read_text())
    except (OSError, ValueError): last = 0.0
    time.sleep(min(1.05, max(0, 1.05 - (time.time() - last))))
    rate_path.write_text(str(time.time()))
    # Reserve before sending: even an ambiguous timeout cannot overspend the cap.
    _log({"date": dt.datetime.now(MSK).strftime("%Y-%m-%d"), "query": q,
          "rub": api["price_sync_rub"], "kind": "reservation", "mode": "sync"})
    t0 = time.time()
    try:
        r = (post or _post)(api["endpoint_sync"], body, key, api["timeout_sec"])
    except urllib.error.HTTPError as e:
        msg = e.read().decode("utf-8", "replace").replace(key, "[REDACTED]")[:600]
        _log({"date": dt.datetime.now(MSK).strftime("%Y-%m-%d"), "query": q, "error": f"HTTP {e.code}", "detail": msg, "rub": 0.0})
        if (e.code in (401, 402, 403, 429) or e.code >= 500) and os.environ.get("LIBRARY_OFFLINE") != "1":
            _down.update(t=time.time(), why=f"Yandex Search HTTP {e.code} — поиск отключён на {DOWN_SEC // 60} мин, "
                                             "материалы берутся из каталога документации, базы и кэша")
        raise SearchUnavailable(f"Yandex Search HTTP {e.code}: {msg}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        if os.environ.get("LIBRARY_OFFLINE") != "1":
            _down.update(t=time.time(), why=f"Yandex Search недоступен ({e}) — поиск отключён на {DOWN_SEC // 60} мин")
        raise SearchUnavailable(f"Yandex Search недоступен: {e}") from None
    try:
        raw = base64.b64decode(r.get("rawData") or "", validate=True)
        found = parse_xml(raw)
    except (ValueError, ET.ParseError, AttributeError) as e:
        raise SearchUnavailable("Некорректный ответ Search API: " + str(e)[:150]) from None
    results = [x for x in found if urlsplit(x["url"]).scheme in ("http", "https")
               and is_trusted(urlsplit(x["url"]).hostname or "", allowed)]
    _log({"date": dt.datetime.now(MSK).strftime("%Y-%m-%d"), "ts": dt.datetime.now(MSK).strftime("%H:%M:%S"),
          "query": q, "found": len(found), "trusted": len(results), "rub": 0.0, "kind": "completed",
          "sec": round(time.time() - t0, 1)})
    cache[key_c] = results
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CACHE)
    return {"query": q, "results": results, "cached": False, "rub": api["price_sync_rub"]}


def _words(s: str) -> set[str]:
    return {w[:6] for w in re.findall(r"[a-zа-яё0-9]+", (s or "").lower()) if len(w) >= 4}


def verify_book(title: str, author: str = "", cfg: dict | None = None, post=None) -> dict:
    """Существует ли книга: ищем «название» + автор в каталогах (РГБ, eLibrary) и у издательств/книжных каталогов.
    Подтверждено, если в заголовке найденной страницы есть ≥ 2/3 значимых слов названия."""
    cfg = cfg or load_config()
    # без кавычек: в каталогах РГБ название часто записано с другими знаками («Python для детей : самоучитель…»)
    names = " ".join(w for w in re.findall(r"[A-Za-zА-Яа-яЁё-]+", author or "") if len(w) > 2)
    res = search(f"{title} {names}".strip(), domains=cfg["books"][:cfg["api"]["max_sites_per_query"]], cfg=cfg, post=post)
    need = _words(title)
    for x in res["results"]:
        have = _words(x["title"] + " " + x["headline"])
        author_words = _words(names)
        if need and len(need & have) >= max(1, math.ceil(len(need) * 2 / 3)) and (not author_words or bool(author_words & have)):
            return {"status": "подтверждено", "url": x["url"], "title": x["title"], "query": res["query"]}
    return {"status": "не подтверждено", "url": None, "query": res["query"]}


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    text = " ".join(args) or "pandas группировка и агрегация данных"
    cfg = load_config()
    doms = domains_for(text, cfg)
    print("домены:", doms)
    print("запрос:", build_query(text, doms))
    print(f"потрачено сегодня: {spent_today():.2f} ₽ из {cfg['api']['daily_limit_rub']} ₽")
    if "--dry" in sys.argv:
        sys.exit(0)
    r = search(text, doms, cfg)
    print(f"{'из кэша' if r['cached'] else f'стоимость ≈ {r[chr(114)+chr(117)+chr(98)]:.2f} ₽'}; доверенных результатов: {len(r['results'])}")
    for x in r["results"]:
        print(f"\n• {x['title']}\n  {x['url']}\n  {(x['passages'] or [x['headline']])[0][:250]}")
