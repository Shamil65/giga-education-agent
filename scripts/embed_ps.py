"""Эмбеддинги трудовых функций профстандартов через настроенный LLM-шлюз.

После настройки шлюза:  python3 scripts/embed_ps.py --dry-run
                                   python3 scripts/embed_ps.py --limit 5     (проба, копейки)
                                   python3 scripts/embed_ps.py               (всё, ~30 ₽)

Что делает:
  data/processed/ps_chunks.jsonl  (id, text, hash — по одному куску на ТФ)
  → POST {OPENAI_BASE_URL}/embeddings  (модель Giga-Embeddings, вектор 2048)
  → data/emb/ps_vectors.f32   сырые float32, строка = один кусок (или часть длинного куска)
    data/emb/ps_vectors.json  описание строк: id куска, часть, hash, модель, размерность
    data/processed/embedded_hashes.json  что уже посчитано (для build_ps_chunks.py)

Инкрементально: повторный запуск считает только новые/изменённые куски и удаляет векторы исчезнувших.
Прогресс сохраняется после каждой пачки — обрыв или 429 ничего не теряют, просто запустите ещё раз.

Ограничения шлюза: ≤2 одновременных запроса, 100 ₽/сутки на команду, 429 при превышении.
Стоимость считаем по usage из ответа (32,22 ₽ за 1 млн токенов) и останавливаемся на --max-rub.
Установите зависимости приложения перед запуском.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from array import array
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHUNKS = ROOT / "data" / "processed" / "ps_chunks.jsonl"
HASHES = ROOT / "data" / "processed" / "embedded_hashes.json"
EMB_DIR = ROOT / "data" / "emb"
VEC = EMB_DIR / "ps_vectors.f32"
META = EMB_DIR / "ps_vectors.json"
LOG = ROOT / "logs" / "embed_ps.log"

RUB_PER_M = 32.22          # ₽ за 1 млн токенов (каталог)
MAX_CHARS = 6000           # длиннее — режем на части (лимит модели 4096 токенов на текст)
CHARS_PER_TOKEN_EST = 3.0  # грубая оценка для --dry-run


# ---------------------------------------------------------------- окружение и HTTP

def load_env() -> tuple[str, str]:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from app.llm import _env

    return _env()


class Gateway:
    def __init__(self, key: str, base: str):
        self.key, self.base = key, base

    def _req(self, method: str, path: str, body: dict | None = None, timeout: int = 120) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.key}", "Content-Type": "application/json"})
        from app.llm import _OPENER

        with _OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def models(self) -> list[str]:
        return [m["id"] for m in self._req("GET", "/models").get("data", [])]

    def embed(self, model: str, texts: list[str]) -> tuple[list[list[float]], int]:
        sys.path.insert(0, str(ROOT)) if str(ROOT) not in sys.path else None
        from app.llm import Gateway as ManagedGateway
        if not hasattr(self, "_managed"):
            self._managed = ManagedGateway.__new__(ManagedGateway)
            import threading, uuid
            from app.llm_control import config
            self._managed.key, self._managed.base = self.key, self.base
            self._managed.purpose = "test"
            self._managed.run_id = uuid.uuid4().hex
            self._managed.budget_rub = config()["test_run_limit_rub"]
            self._managed.spent_rub = 0.0
            self._managed.tokens = 0
            self._managed._lock = threading.Lock()
        response = self._managed._call("/embeddings", {"model":model,"input":texts}, "embed.index")
        vectors = [d["embedding"] for d in sorted(response["data"],key=lambda d:d.get("index",0))]
        usage = response.get("usage") or {}
        return vectors, int(usage.get("total_tokens") or usage.get("prompt_tokens") or 0)


def pick_model(gw: Gateway, wanted: str | None) -> str:
    ids = gw.models()
    if wanted:
        if wanted not in ids:
            log(f"Внимание: модели {wanted} нет в /models: {ids}")
        return wanted
    emb = [m for m in ids if "mbed" in m.lower()]
    if not emb:
        sys.exit(f"В /models нет модели эмбеддингов: {ids}. Укажите --model.")
    return emb[0]


# ---------------------------------------------------------------- данные

def log(msg: str) -> None:
    print(msg, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def split_text(text: str, limit: int = MAX_CHARS) -> list[str]:
    """Длинную ТФ режем по «; » и «. », каждая часть начинается с заголовка (ПС, ОТФ, ТФ)."""
    if len(text) <= limit:
        return [text]
    m = re.search(r"Трудовые действия:|Необходимые умения:|Необходимые знания:", text)
    head = text[:m.start()].strip() if m and m.start() < 1200 else text[:300]
    body = text[len(head):].strip()
    room = limit - len(head) - 1
    parts, cur = [], ""
    for piece in re.split(r"(?<=[;.])\s+", body):
        if cur and len(cur) + len(piece) + 1 > room:
            parts.append(cur)
            cur = ""
        while len(piece) > room:              # совсем длинный кусок без разделителей
            parts.append(piece[:room])
            piece = piece[room:]
        cur = (cur + " " + piece).strip()
    if cur:
        parts.append(cur)
    return [f"{head} {p}" for p in parts]


def load_store() -> tuple[dict, list[dict], array]:
    if META.exists() and VEC.exists():
        meta = json.loads(META.read_text(encoding="utf-8"))
        vec = array("f")
        with VEC.open("rb") as f:
            vec.frombytes(f.read())
        return meta, meta["rows"], vec
    return {}, [], array("f")


def save_store(meta: dict, rows: list[dict], vec: array) -> None:
    EMB_DIR.mkdir(parents=True, exist_ok=True)
    meta = dict(meta, rows=rows, count=len(rows), updated=time.strftime("%Y-%m-%d %H:%M:%S"))
    tmp_v, tmp_m = VEC.with_name(VEC.name + ".tmp"), META.with_name(META.name + ".tmp")
    with tmp_v.open("wb") as f:
        vec.tofile(f)
    tmp_m.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_v, VEC)
    os.replace(tmp_m, META)
    done = {}
    for r in rows:
        done[r["id"]] = r["hash"]
    HASHES.write_text(json.dumps(done, ensure_ascii=False, indent=0), encoding="utf-8")


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="только посчитать объём и цену, без запросов")
    ap.add_argument("--limit", type=int, default=0, help="посчитать только первые N кусков (проба)")
    ap.add_argument("--max-rub", type=float, default=50.0, help="остановиться, когда потрачено столько ₽ (по умолчанию 50)")
    ap.add_argument("--model", default=None, help="имя модели; по умолчанию первая с 'embed' из /models")
    ap.add_argument("--batch", type=int, default=8, help="текстов в одном запросе")
    ap.add_argument("--workers", type=int, default=2, choices=(1, 2), help="одновременных запросов (шлюз: ≤2)")
    a = ap.parse_args()

    chunks = [json.loads(l) for l in CHUNKS.open(encoding="utf-8") if l.strip()]
    meta, rows, vec = load_store()
    dim = meta.get("dim")
    current = {c["id"]: c["hash"] for c in chunks}
    cnt: dict[str, int] = {}
    for r in rows:
        cnt[r["id"]] = cnt.get(r["id"], 0) + 1

    # убрать векторы исчезнувших, изменённых и недосчитанных (часть частей) кусков
    keep = [i for i, r in enumerate(rows)
            if current.get(r["id"]) == r["hash"] and cnt[r["id"]] == r.get("parts", 1)]
    if len(keep) != len(rows) and dim:
        nv = array("f")
        for i in keep:
            nv.extend(vec[i * dim:(i + 1) * dim])
        log(f"Удалено устаревших векторов: {len(rows) - len(keep)}")
        rows, vec = [rows[i] for i in keep], nv

    present = {r["id"] for r in rows}
    todo = [c for c in chunks if c["id"] not in present]
    if a.limit:
        todo = todo[:a.limit]
    items = []
    for c in todo:
        parts = split_text(c["text"])
        items += [(c["id"], c["hash"], k, len(parts), t) for k, t in enumerate(parts)]
    est_tok = sum(len(t) for *_, t in items) / CHARS_PER_TOKEN_EST
    log(f"Кусков всего {len(chunks)}, уже есть {len(rows)} векторов; к расчёту {len(todo)} кусков "
        f"→ {len(items)} текстов; оценка ≈{est_tok/1e6:.2f} млн токенов ≈ {est_tok*RUB_PER_M/1e6:.1f} ₽")
    if a.dry_run or not items:
        if not items:
            log("Всё уже посчитано.")
        if not a.dry_run:
            save_store(meta or {}, rows, vec)
        return

    gw = Gateway(*load_env())
    model = pick_model(gw, a.model or meta.get("model"))
    if meta.get("model") and meta["model"] != model:
        sys.exit(f"Векторы посчитаны моделью {meta['model']}, а сейчас {model}. Удалите data/emb/ и считайте заново.")
    log(f"Модель: {model}; пачка {a.batch}, потоков {a.workers}, стоп на {a.max_rub} ₽")

    batches = [items[i:i + a.batch] for i in range(0, len(items), a.batch)]
    lock = threading.Lock()
    state = {"tokens": 0, "done": 0, "stop": False, "err": None}
    meta = dict(meta, model=model, source="ps_chunks.jsonl", rub_per_m=RUB_PER_M)
    t0 = time.time()

    def work(batch):
        if state["stop"]:
            return
        texts = [t for *_, t in batch]
        try:
            vecs, tok = gw.embed(model, texts)
        except RuntimeError as e:
            if len(batch) > 1 and "HTTP 4" in str(e) and "429" not in str(e):
                for one in batch:          # пачка не прошла (например, длинный текст) — по одному
                    work([one])
                return
            with lock:
                state["stop"], state["err"] = True, str(e)
            return
        with lock:
            for (cid, h, part, nparts, _), v in zip(batch, vecs):
                if meta.get("dim") is None:
                    meta["dim"] = len(v)
                if len(v) != meta["dim"]:
                    state["stop"], state["err"] = True, f"размерность {len(v)} ≠ {meta['dim']}"
                    return
                vec.extend(v)
                rows.append({"id": cid, "part": part, "parts": nparts, "hash": h})
            state["tokens"] += tok or int(sum(len(t) for t in texts) / CHARS_PER_TOKEN_EST)
            state["done"] += 1
            rub = state["tokens"] * RUB_PER_M / 1e6
            if state["done"] % 10 == 0 or state["done"] == len(batches):
                save_store(meta, rows, vec)
                log(f"  пачек {state['done']}/{len(batches)}, токенов {state['tokens']:,}, ≈{rub:.2f} ₽, "
                    f"{time.time() - t0:.0f} с")
            if rub >= a.max_rub:
                state["stop"], state["err"] = True, f"достигнут лимит {a.max_rub} ₽"

    try:
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            list(ex.map(work, batches))
    except KeyboardInterrupt:
        state["err"] = "прервано пользователем"
    finally:
        with lock:
            save_store(meta, rows, vec)
    rub = state["tokens"] * RUB_PER_M / 1e6
    log(f"Итого: векторов {len(rows)}, размерность {meta.get('dim')}, токенов за запуск {state['tokens']:,} ≈ {rub:.2f} ₽")
    if state["err"]:
        log(f"Остановлено: {state['err']}. Запустите ещё раз — посчитается только недостающее.")
        sys.exit(1)
    log(f"Готово: {VEC.relative_to(ROOT)} ({VEC.stat().st_size / 1e6:.1f} МБ). Проверка: python3 scripts/search_ps.py --test")


if __name__ == "__main__":
    main()
