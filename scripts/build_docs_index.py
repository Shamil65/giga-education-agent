"""Каталог официальной документации: обход оглавлений → data/curated/docs_index.json («раздел → адрес»).

Зачем: материалы к лекциям (выжимки официальной документации) агент берёт из этого каталога бесплатно —
читает нужные страницы напрямую. Платный Yandex Search нужен только для тем, которых в каталоге нет.

    python3 scripts/build_docs_index.py            # все сайты из data/curated/docs_sites.json
    python3 scripts/build_docs_index.py docker git # выборочно (остальные записи каталога сохраняются)
    python3 scripts/build_docs_index.py --embed    # векторы разделов (Giga-Embeddings через шлюз, ≈ 3 ₽ на 5–6 тыс.
                                                   # разделов; только новые) → data/emb/docs_vectors.* — поиск по смыслу

Берутся только ссылки внутри prefix сайта, с текстом ссылки (это и есть название раздела), без якорей.
Запросы по одному, пауза 0,5 с, не больше max_pages страниц оглавлений и max_entries разделов на сайт.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import time
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent
SITES = ROOT / "data" / "curated" / "docs_sites.json"
OUT = ROOT / "data" / "curated" / "docs_index.json"
UA = "Mozilla/5.0 (ACR program agent; docs index)"
MAX_PAGES = 25
MAX_ENTRIES = 600


class _Redirect308(urllib.request.HTTPRedirectHandler):
    """Python 3.10 не следует по 308 Permanent Redirect — следуем как по 301."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code == 308:
            code = 301
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_301


_OPENER = urllib.request.build_opener(_Redirect308)


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href = None
        self._text: list[str] = []
        self._skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        if tag == "title":
            self._in_title = False
        if tag == "a" and self._href:
            text = re.sub(r"\s+", " ", " ".join(self._text)).strip(" ¶#")
            self.links.append((self._href, text))
            self._href = None

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._href is not None and not self._skip:
            self._text.append(data)


def fetch(url: str) -> tuple[str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ru,en;q=0.8"})
    with _OPENER.open(req, timeout=20) as r:
        final = r.geturl()
        if "text/html" not in r.headers.get("Content-Type", ""):
            raise ValueError("не HTML")
        return final, r.read(3_000_000).decode(r.headers.get_content_charset() or "utf-8", "replace")


def norm(u: str) -> str:
    p = urlsplit(u)
    return urlunsplit((p.scheme, p.netloc, p.path, p.query, ""))


def crawl(site: dict) -> tuple[list[dict], list[str]]:
    seen_pages: set[str] = set()
    entries: dict[str, dict] = {}
    errors: list[str] = []
    queue = [(u, 0) for u in site["toc"]]
    while queue and len(seen_pages) < MAX_PAGES and len(entries) < MAX_ENTRIES:
        url, depth = queue.pop(0)
        if norm(url) in seen_pages:
            continue
        seen_pages.add(norm(url))
        try:
            final, html = fetch(url)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{url}: {type(e).__name__}: {e}"[:200])
            continue
        time.sleep(0.5)
        p = Links()
        p.feed(html)
        for href, text in p.links:
            if not href or href.startswith(("mailto:", "javascript:")) or len(text) < 3 or len(text) > 140:
                continue
            u = norm(urljoin(final, href))
            if not u.startswith(site["prefix"]) or re.search(r"\.(png|jpg|svg|pdf|zip|tar|gz)$", u, re.I):
                continue
            if u not in entries:
                entries[u] = {"title": text, "url": u, "site": site["id"]}
                if depth < site.get("depth", 0):
                    queue.append((u, depth + 1))
    return list(entries.values())[:MAX_ENTRIES], errors


def embed() -> None:
    """Векторы названий разделов («Сайт: раздел»). Уже посчитанные адреса не пересчитываются."""
    import array
    sys.path.insert(0, str(ROOT))
    from app.llm import Gateway, MODEL_EMBED
    idx = json.loads(OUT.read_text(encoding="utf-8"))
    vec_p, meta_p = ROOT / "data" / "emb" / "docs_vectors.f32", ROOT / "data" / "emb" / "docs_vectors.json"
    old_meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {"urls": []}
    old = array.array("f")
    if vec_p.exists():
        old.frombytes(vec_p.read_bytes())
    dim = old_meta.get("dim")
    have = {u: old[i * dim:(i + 1) * dim] for i, u in enumerate(old_meta["urls"])} if dim else {}
    todo = [e for e in idx["entries"] if e["url"] not in have]
    names = {k: v["name"] for k, v in idx["sites"].items()}
    gw = Gateway(purpose="test")
    print("новых разделов:", len(todo))
    for i in range(0, len(todo), 32):
        part = todo[i:i + 32]
        vecs = gw.embed([f"{names.get(e['site'], e['site'])}: {e['title']}" for e in part], model=MODEL_EMBED, step="docs.index")
        for e, v in zip(part, vecs):
            have[e["url"]] = array.array("f", v)
            dim = len(v)
        if i % 640 == 0:
            print(" ", i + len(part), "/", len(todo))
    urls = [e["url"] for e in idx["entries"] if e["url"] in have]
    out = array.array("f")
    for u in urls:
        out.extend(have[u])
    vec_p.parent.mkdir(parents=True, exist_ok=True)
    vec_p.write_bytes(out.tobytes())
    meta_p.write_text(json.dumps({"model": MODEL_EMBED, "dim": dim, "urls": urls}, ensure_ascii=False), encoding="utf-8")
    print("векторов:", len(urls), "→", vec_p)


def main(argv: list[str]) -> None:
    if "--embed" in argv:
        return embed()
    cfg = json.loads(SITES.read_text(encoding="utf-8"))
    only = set(argv)
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {"sites": {}, "entries": []}
    entries = [e for e in old["entries"] if only and e["site"] not in only]
    sites = {k: v for k, v in old.get("sites", {}).items() if only and k not in only}
    for s in cfg["sites"]:
        if only and s["id"] not in only:
            continue
        got, errors = crawl(s)
        print(f"{s['id']:10} {len(got):4} разделов  {'; '.join(errors)[:160]}")
        entries += got
        sites[s["id"]] = {"name": s["name"], "directions": s["directions"], "count": len(got), "errors": errors[:3]}
    OUT.write_text(json.dumps({"built": dt.date.today().isoformat(), "sites": sites, "entries": entries},
                              ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    print("итого разделов:", len(entries), "→", OUT)


if __name__ == "__main__":
    main(sys.argv[1:])
