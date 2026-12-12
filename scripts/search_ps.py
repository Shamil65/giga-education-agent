"""Поиск трудовых функций профстандартов по смыслу (эмбеддинги) + проверка на тестовых запросах.

Запускать на ВМ после embed_ps.py:
    python3 scripts/search_ps.py --test                       # 4 тестовых запроса кейса, сравнение с полнотекстовым поиском
    python3 scripts/search_ps.py "DevOps-инженер: Linux, CI/CD, контейнеры"   # свой запрос

Запрос векторизуется с инструкцией (так работают instruct-модели эмбеддингов), куски ТФ — без неё.
Каждый запрос стоит доли копейки. В выдаче — только ДЕЙСТВУЮЩИЕ стандарты (статус из kb.sqlite).
Только стандартная библиотека Python (numpy используется, если установлен — быстрее).
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from embed_ps import META, ROOT, VEC, Gateway, load_env  # noqa: E402

DB = ROOT / "data" / "kb.sqlite"
INSTRUCT = ("Instruct: Найди трудовые функции профессиональных стандартов, которым соответствует "
            "описанная образовательная программа или профессия\nQuery: ")

TESTS = [  # (метка, запрос методиста своими словами, ожидаемые коды ПС) — те же, что в build_kb.py --check
    ("Q2 ИИ в работе учителя",
     "Повышение квалификации учителей школ: готовить с помощью нейросетей планы уроков, задания и проверочные работы",
     ["01.001"]),
    ("Q3 Анализ данных на Python",
     "Анализ данных на Python для сотрудников банков: pandas, визуализация, SQL для выгрузки данных, основы статистики",
     ["06.042", "06.046", "06.011"]),
    ("Q4 Кибербезопасность",
     "Кибербезопасность: защита информации, информационная безопасность организации",
     ["06.030", "06.031", "06.032", "06.033", "06.034", "06.053"]),
    ("Q5 DevOps",
     "DevOps-инженер от Linux до CI/CD: администрирование Linux, контейнеры, автоматизация сборки и развертывания",
     ["06.026", "06.027", "06.028"]),
]


class Index:
    def __init__(self):
        if not (META.exists() and VEC.exists()):
            sys.exit("Нет векторов. Сначала: python3 scripts/embed_ps.py")
        self.meta = json.loads(META.read_text(encoding="utf-8"))
        self.rows, self.dim = self.meta["rows"], self.meta["dim"]
        raw = VEC.read_bytes()
        try:
            import numpy as np
            m = np.frombuffer(raw, dtype=np.float32).reshape(len(self.rows), self.dim)
            self.np = np
            self.mat = m / np.linalg.norm(m, axis=1, keepdims=True)
        except ImportError:
            self.np = None
            v = array("f")
            v.frombytes(raw)
            self.mat = []
            for i in range(len(self.rows)):
                row = v[i * self.dim:(i + 1) * self.dim]
                n = math.sqrt(sum(x * x for x in row)) or 1.0
                self.mat.append([x / n for x in row])
        self.gw = Gateway(*load_env())
        self.con = sqlite3.connect(DB) if DB.exists() else None
        if not self.con:
            print("Внимание: нет data/kb.sqlite — названия и статусы не подставятся.")

    def scores(self, query: str) -> dict[str, float]:
        q, _ = self.gw.embed(self.meta["model"], [INSTRUCT + query])
        q = q[0]
        n = math.sqrt(sum(x * x for x in q)) or 1.0
        if self.np is not None:
            s = self.mat @ (self.np.asarray(q, dtype=self.np.float32) / n)
            vals = s.tolist()
        else:
            qn = [x / n for x in q]
            vals = [sum(a * b for a, b in zip(r, qn)) for r in self.mat]
        best: dict[str, float] = {}
        for r, v in zip(self.rows, vals):      # у длинной ТФ несколько частей — берём лучшую
            if v > best.get(r["id"], -1):
                best[r["id"]] = v
        return best

    def tf_info(self, chunk_id: str):
        if not self.con:
            return None
        return self.con.execute(
            "SELECT s.code, s.name, s.status, t.code, t.name FROM ps_tf t JOIN ps_standard s ON s.id=t.ps_id "
            "WHERE t.chunk_id=?", (chunk_id,)).fetchone()

    def search(self, query: str, k_tf: int = 10, only_active: bool = True):
        best = sorted(self.scores(query).items(), key=lambda x: -x[1])
        tfs, ps = [], {}
        for cid, sc in best:
            info = self.tf_info(cid)
            if info is None and self.con:
                continue
            if only_active and info and info[2] != "действует":
                continue
            code = info[0] if info else cid.split("|")[0]
            if code not in ps:
                ps[code] = (sc, info[1] if info else "")
            if len(tfs) < k_tf:
                tfs.append((sc, info, cid))
            if len(ps) >= 8 and len(tfs) >= k_tf:
                break
        return tfs, ps


def fts_top(con, q: str) -> list[str]:
    rows = con.execute(
        "SELECT DISTINCT s.code FROM fts_tf f JOIN ps_tf t ON t.id=f.tf_id JOIN ps_standard s ON s.id=t.ps_id "
        "WHERE fts_tf MATCH ? AND s.status='действует' ORDER BY bm25(fts_tf) LIMIT 40", (q,)).fetchall()
    out = []
    for (c,) in rows:
        if c not in out:
            out.append(c)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("query", nargs="*", help="текст запроса")
    ap.add_argument("--test", action="store_true", help="прогнать тестовые запросы кейса")
    ap.add_argument("--all", action="store_true", help="показывать и недействующие стандарты")
    a = ap.parse_args()
    idx = Index()
    print(f"Векторов: {len(idx.rows)}, модель {idx.meta['model']}, размерность {idx.dim}\n")

    if a.test:
        total_hit = total = 0
        for label, q, expected in TESTS:
            _, ps = idx.search(q, only_active=not a.all)
            top = list(ps)[:8]
            hit = [e for e in expected if e in top]
            total_hit += len(hit)
            total += len(expected)
            print(f"{label:28} эмбеддинги топ-8: {', '.join(top)}  → {len(hit)}/{len(expected)}")
        print(f"\nИтого найдено ожидаемых: {total_hit}/{total}  (полнотекстовый поиск давал 1+3+6+1 = 11/13)")
        return

    if not a.query:
        ap.error("укажите запрос или --test")
    q = " ".join(a.query)
    tfs, ps = idx.search(q, only_active=not a.all)
    print("Профстандарты:")
    for code, (sc, name) in list(ps.items())[:8]:
        print(f"  {sc:.3f}  {code}  {name}")
    print("\nТрудовые функции:")
    for sc, info, cid in tfs:
        print(f"  {sc:.3f}  {info[0]} {info[3]}  {info[4]}" if info else f"  {sc:.3f}  {cid}")


if __name__ == "__main__":
    main()
