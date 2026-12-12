"""Доступ к базе знаний data/kb.sqlite и гибридный поиск профстандартов (шаг 6, retrieval в RAG).

Гибрид = полнотекстовый поиск (FTS5, по словам) + эмбеддинги (по смыслу, data/emb/ps_vectors.*),
взвешенное слияние рангов (Reciprocal Rank Fusion).

Все параметры поиска — в data/curated/search_config.json (веса, стоп-слова, k), в коде их нет.
Запрос по словам всегда строится из текста автоматически (как в работе агента) — ручных подсказок нет.
Эмбеддинги запросов кэшируются в data/emb/query_cache.json: повторные прогоны оценки бесплатны.

Код ПС/ТФ, название, статус и реквизиты приказа всегда берутся отсюда, а не из текста модели.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "kb.sqlite"
EMB_META = ROOT / "data" / "emb" / "ps_vectors.json"
EMB_VEC = ROOT / "data" / "emb" / "ps_vectors.f32"
QUERY_CACHE = ROOT / "data" / "emb" / "query_cache.json"
CONFIG = ROOT / "data" / "curated" / "search_config.json"

DEFAULT_CONFIG = {
    "rrf_k": 60,
    "weight_fts": 0.4,
    "weight_emb": 1.0,
    "fts_limit": 60,
    "emb_limit": 60,
    "min_word_len": 4,
    "stem_cut": 2,
    "stopwords": [],
    "instruct": "Instruct: Найди трудовые функции профессиональных стандартов, которым соответствует "
                "описанная образовательная программа или профессия\nQuery: ",
}


def load_config(path: Path = CONFIG) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if path.exists():
        cfg.update({k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items() if not k.startswith("_")})
    return cfg


def fts_query(text: str, cfg: dict | None = None) -> str:
    """Свободный текст → запрос FTS5: значимые слова (без стоп-слов) с усечением окончания и * через OR."""
    cfg = cfg or load_config()
    stop = set(cfg["stopwords"])
    n = cfg["min_word_len"]
    words = [w for w in re.findall(r"[a-zа-яё0-9]+", text.lower()) if len(w) >= n and w not in stop]
    cut = cfg["stem_cut"]
    return " OR ".join(f"{w[:max(n, len(w) - cut)]}*" for w in dict.fromkeys(words)) or '""'


def rrf(lists: list[tuple[list[str], float]], k: int) -> dict[str, float]:
    score: dict[str, float] = {}
    for lst, w in lists:
        for rank, cid in enumerate(lst):
            score[cid] = score.get(cid, 0.0) + w / (k + rank + 1)
    return score


class KB:
    def __init__(self, db: Path = DB, cfg: dict | None = None):
        if not db.exists():
            raise FileNotFoundError(f"нет {db} — соберите scripts/build_kb.py или загрузите kb.sqlite")
        self.con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, check_same_thread=False)
        self.cfg = cfg or load_config()
        self._emb = None
        self._qcache: dict | None = None
        self._active = None

    # -------- справки
    def stats(self) -> dict:
        q = lambda s: self.con.execute(s).fetchone()[0]  # noqa: E731
        return {"ps": q("SELECT count(*) FROM ps_standard WHERE id IN (SELECT ps_id FROM ps_tf)"),
                "tf": q("SELECT count(*) FROM ps_tf"),
                "norm_docs": q("SELECT count(*) FROM norm_doc"), "embeddings": EMB_META.exists()}

    def tf(self, ps_code: str, tf_code: str) -> dict | None:
        r = self.con.execute(
            "SELECT s.code, s.name, s.status, t.code, t.name, t.chunk_id FROM ps_tf t JOIN ps_standard s ON s.id=t.ps_id "
            "WHERE s.code=? AND t.code=? ORDER BY (s.status='действует') DESC LIMIT 1", (ps_code, tf_code)).fetchone()
        return dict(zip(("ps_code", "ps_name", "status", "tf_code", "tf_name", "chunk_id"), r)) if r else None

    def tfs_of(self, code: str) -> list[dict]:
        """Все ТФ действующего профстандарта (в формате результатов search) — когда ПС приложен к запросу."""
        rows = self.con.execute(
            "SELECT s.code, s.name, t.code, t.name, t.level, t.chunk_id FROM ps_tf t JOIN ps_standard s ON s.id=t.ps_id "
            "WHERE s.code=? AND s.status='действует' ORDER BY t.id", (code,)).fetchall()
        return [{"score": 0.0, "ps_code": r[0], "ps_name": r[1], "tf_code": r[2], "tf_name": r[3], "level": r[4], "chunk_id": r[5]}
                for r in rows if r[5]]

    def ps_info(self, code: str) -> dict | None:
        """Действующий профстандарт по коду: название, приказ Минтруда (номер, дата), рег. номер — для «Программа
        разработана на основе». При двух стандартах с одним кодом (06.050) берётся действующий с полным текстом."""
        r = self.con.execute(
            "SELECT code, name, order_number, order_date, reg_number, status FROM ps_standard WHERE code=? "
            "ORDER BY (status='действует') DESC, (id IN (SELECT ps_id FROM ps_tf)) DESC LIMIT 1", (code,)).fetchone()
        return dict(zip(("code", "name", "order_number", "order_date", "reg_number", "status"), r)) if r else None

    def check_tf(self, ref: str) -> tuple[bool, str]:
        """«06.015 C/14.6» → существует ли и действует ли. Для самопроверки."""
        m = re.match(r"\s*(\d{2}\.\d{3})\s+([A-Z]/\d{2}\.\d)", ref)
        if not m:
            return False, "неверный формат кода ТФ"
        info = self.tf(m.group(1), m.group(2))
        if not info:
            return False, "такой ТФ нет в базе"
        if info["status"] != "действует":
            return False, f"профстандарт {info['status']}"
        return True, info["tf_name"]

    def tf_details(self, chunk_id: str) -> dict | None:
        """ТФ с действиями, умениями и знаниями — то, что подставляется модели в запрос (RAG)."""
        r = self.con.execute(
            "SELECT t.id, s.code, s.name, s.order_number, s.order_date, o.code, o.name, o.level, t.code, t.name "
            "FROM ps_tf t JOIN ps_standard s ON s.id=t.ps_id LEFT JOIN ps_otf o ON o.id=t.otf_id WHERE t.chunk_id=?",
            (chunk_id,)).fetchone()
        if not r:
            return None
        items: dict[str, list[str]] = {"action": [], "skill": [], "knowledge": []}
        for kind, text in self.con.execute("SELECT kind, text FROM ps_tf_item WHERE tf_id=? ORDER BY id", (r[0],)):
            items.setdefault(kind, []).append(text)
        return {"ps_code": r[1], "ps_name": r[2], "order_number": r[3], "order_date": r[4], "otf_code": r[5],
                "otf_name": r[6], "level": r[7], "tf_code": r[8], "tf_name": r[9], "chunk_id": chunk_id, **items}

    def norm_citations(self, active_only: bool = True) -> list[str]:
        sql = "SELECT citation FROM norm_doc" + (" WHERE status LIKE 'действует%'" if active_only else "")
        return [r[0] for r in self.con.execute(sql)]

    def active_chunks(self) -> set[str]:
        if self._active is None:
            self._active = {c for (c,) in self.con.execute(
                "SELECT t.chunk_id FROM ps_tf t JOIN ps_standard s ON s.id=t.ps_id WHERE s.status='действует'") if c}
        return self._active

    def ps_of(self, chunk_id: str) -> str | None:
        r = self.con.execute("SELECT s.code FROM ps_tf t JOIN ps_standard s ON s.id=t.ps_id WHERE t.chunk_id=?",
                             (chunk_id,)).fetchone()
        return r[0] if r else None

    # -------- поиск по словам
    def search_fts(self, text: str) -> list[str]:
        q = fts_query(text, self.cfg)
        try:
            rows = self.con.execute(
                "SELECT t.chunk_id FROM fts_tf f JOIN ps_tf t ON t.id=f.tf_id JOIN ps_standard s ON s.id=t.ps_id "
                "WHERE fts_tf MATCH ? AND s.status='действует' ORDER BY bm25(fts_tf) LIMIT ?",
                (q, self.cfg["fts_limit"])).fetchall()
        except sqlite3.OperationalError:
            return []
        return [r[0] for r in rows if r[0]]

    # -------- поиск по смыслу
    def _load_emb(self):
        if self._emb is None:
            meta = json.loads(EMB_META.read_text(encoding="utf-8"))
            v = array("f")
            v.frombytes(EMB_VEC.read_bytes())
            dim = meta["dim"]
            try:
                import numpy as np
                m = np.frombuffer(v.tobytes(), dtype=np.float32).reshape(len(meta["rows"]), dim)
                mat = m / np.linalg.norm(m, axis=1, keepdims=True)
            except ImportError:
                np, mat = None, []
                for i in range(len(meta["rows"])):
                    row = v[i * dim:(i + 1) * dim]
                    n = math.sqrt(sum(x * x for x in row)) or 1.0
                    mat.append([x / n for x in row])
            self._emb = (meta, mat, np)
        return self._emb

    def embed_query(self, text: str, gateway=None) -> list[float]:
        """Вектор запроса с кэшем на диске (ключ — модель + инструкция + текст)."""
        meta, _, _ = self._load_emb()
        full = self.cfg["instruct"] + text
        key = hashlib.sha256((meta["model"] + "\n" + full).encode("utf-8")).hexdigest()
        if self._qcache is None:
            self._qcache = json.loads(QUERY_CACHE.read_text(encoding="utf-8")) if QUERY_CACHE.exists() else {}
        if key not in self._qcache:
            from .llm import Gateway
            gw = gateway or Gateway()
            self._qcache[key] = gw.embed([full], model=meta["model"], step="kb.query")[0]
            QUERY_CACHE.parent.mkdir(parents=True, exist_ok=True)
            QUERY_CACHE.write_text(json.dumps(self._qcache), encoding="utf-8")
        return self._qcache[key]

    def search_emb(self, text: str, gateway=None) -> list[str]:
        if not EMB_META.exists():
            return []
        meta, mat, np = self._load_emb()
        q = self.embed_query(text, gateway)
        n = math.sqrt(sum(x * x for x in q)) or 1.0
        if np is not None:
            scores = (mat @ (np.asarray(q, dtype=np.float32) / n)).tolist()
        else:
            qn = [x / n for x in q]
            scores = [sum(a * b for a, b in zip(r, qn)) for r in mat]
        best: dict[str, float] = {}
        for r, s in zip(meta["rows"], scores):     # длинная ТФ = несколько частей, берём лучшую
            if s > best.get(r["id"], -9.0):
                best[r["id"]] = s
        active = self.active_chunks()
        ranked = [c for c, _ in sorted(best.items(), key=lambda x: -x[1]) if c in active]
        return ranked[:self.cfg["emb_limit"]]

    # -------- гибрид
    def search(self, text: str, gateway=None, k: int = 10, mode: str = "hybrid") -> list[dict]:
        """mode: hybrid | fts | emb. Возвращает ТФ (только действующие ПС) с кодами из базы."""
        lists: list[tuple[list[str], float]] = []
        if mode in ("hybrid", "fts"):
            lists.append((self.search_fts(text), self.cfg["weight_fts"] if mode == "hybrid" else 1.0))
        if mode in ("hybrid", "emb"):
            try:
                lists.append((self.search_emb(text, gateway), self.cfg["weight_emb"]))
            except Exception as e:  # шлюз недоступен — работаем по словам с полным весом
                print(f"[kb] эмбеддинги недоступны: {e}")
                lists = [(lst, 1.0) for lst, _ in lists]
        score = rrf(lists, self.cfg["rrf_k"])
        out = []
        for cid, s in sorted(score.items(), key=lambda x: -x[1])[:max(k, 40)]:
            r = self.con.execute(
                "SELECT s.code, s.name, t.code, t.name, t.level FROM ps_tf t JOIN ps_standard s ON s.id=t.ps_id "
                "WHERE t.chunk_id=?", (cid,)).fetchone()
            if r:
                out.append({"score": round(s, 5), "ps_code": r[0], "ps_name": r[1], "tf_code": r[2], "tf_name": r[3],
                            "level": r[4], "chunk_id": cid})
        return out

    @staticmethod
    def ps_ranking(tfs: list[dict]) -> list[str]:
        seen: list[str] = []
        for t in tfs:
            if t["ps_code"] not in seen:
                seen.append(t["ps_code"])
        return seen


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("query", nargs="+")
    ap.add_argument("--mode", default="hybrid", choices=("hybrid", "fts", "emb"))
    a = ap.parse_args()
    kb = KB()
    print("FTS:", fts_query(" ".join(a.query), kb.cfg))
    for t in kb.search(" ".join(a.query), mode=a.mode)[:10]:
        print(f"{t['score']:.5f}  {t['ps_code']} {t['tf_code']}  {t['tf_name']}  ({t['ps_name']})")
