"""Режет профстандарты (XML реестра) на куски для эмбеддингов и находит, что пересчитать.

Не ходит в интернет, работает только с уже скачанными файлами. Только стандартная библиотека Python.

Вход:
  data/raw/ps/*.xml                  — выгрузки «Скачать в XML» (берётся свежая по каждому набору)
  data/raw/registry/table_*.csv      — таблица реестра из update_registry.py (для дат и статуса)
  data/processed/embedded_hashes.json — что уже векторизовано (пишет шаг эмбеддингов; если нет — всё новое)

Выход (data/processed/):
  ps_standards.csv   — список стандартов с приказами, датами и статусом на сегодня
  ps_chunks.jsonl    — по одной строке на трудовую функцию: текст для эмбеддинга + хэш
  embed_queue.jsonl  — только новые и изменённые куски (их и отправлять в эмбеддинги)
  embed_delete.txt   — id кусков, которых больше нет (удалить их векторы)

Ключ куска = рег. номер ПС + номер приказа + код ТФ, поэтому старая и новая редакции
одного стандарта хранятся отдельно, а одинаковые коды разных стандартов (бывает в реестре) не путаются.

  py scripts/build_ps_chunks.py
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from common import PROCESSED, RAW, TODAY, ensure_dirs, latest_file, log, sha256

PS_DIR = RAW / "ps"
REG_DIR = RAW / "registry"
PRICE_RUB_PER_M = 32.22      # Giga-Embeddings, ₽ за 1 млн токенов
CHARS_PER_TOKEN = 3.5        # грубая оценка для русского текста
MAX_CHARS = 12000            # ~3,4 тыс. токенов: с запасом до лимита модели 4096


def txt(e, path: str) -> str:
    return re.sub(r"\s+", " ", (e.findtext(path) or "")).strip()


def items(e, tag: str) -> list[str]:
    return [re.sub(r"\s+", " ", x.text).strip() for x in e.iter(tag) if x.text and x.text.strip()]


def latest_xmls() -> list[Path]:
    """Свежий файл по каждому набору: ps_06_2026-10-17.xml и ps_06_2026-10-24.xml → берём второй."""
    groups: dict[str, Path] = {}
    for p in sorted(PS_DIR.glob("*.xml")):
        stem = re.sub(r"_\d{4}-\d{2}-\d{2}$", "", p.stem)
        groups[stem] = p
    return list(groups.values())


def parse_date(s: str) -> dt.date | None:
    s = (s or "").strip()
    for f in ("%d.%m.%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def load_registry() -> dict[tuple[str, str], dict]:
    """Даты вступления/утраты силы из самой свежей таблицы реестра.

    Порядок: table_all_*.csv (из update_registry.py) → registry_all_*.csv/.xlsx (скачано вручную
    с сайта) → любые table_*.csv по разделам.
    """
    from update_registry import rows_from_csv, rows_from_xlsx   # без сети, только разбор файлов
    rows: list[dict] = []
    f = latest_file(REG_DIR, "table_all_*.csv")
    if f:
        rows = rows_from_csv(f)
    else:
        f = latest_file(REG_DIR, "registry_*.csv") or latest_file(REG_DIR, "registry_*.xlsx")
        if f:
            rows = rows_from_xlsx(f) if f.suffix == ".xlsx" else rows_from_csv(f)
        else:
            for t in sorted(REG_DIR.glob("table_*.csv")):
                rows += rows_from_csv(t)
    if f:
        log(f"Таблица реестра: {f.name} ({len(rows)} строк)")
    return {(r.get("reg_number", "").strip(), norm_order(r.get("order_number", ""))): r for r in rows}


def norm_order(s: str) -> str:
    return re.sub(r"[\s№N]", "", (s or "")).lower()


def status(eff: str, exp: str, today: dt.date, in_registry: bool = True) -> str:
    """Статус редакции на дату. У старых стандартов на сайте даты бывают пустыми — считаем действующими,
    если стандарт есть в реестре (замена более новой редакцией учитывается отдельно, см. mark_replaced)."""
    if not in_registry:
        return "нет данных"
    e, x = parse_date(eff), parse_date(exp)
    if e and e > today:
        return "ещё не вступил"
    if x and x <= today:
        return "утратил силу"
    return "действует"


def mark_replaced(standards: list[dict]) -> None:
    """Если у одного рег. номера несколько действующих редакций — все, кроме самой новой, «заменён»."""
    def key(s):
        d = parse_date(s.get("order_date", ""))
        return d or dt.date.min
    groups: dict[str, list[dict]] = {}
    for s in standards:
        if s["status"] == "действует":
            groups.setdefault(s["reg_number"], []).append(s)
    for g in groups.values():
        if len(g) > 1:
            for s in sorted(g, key=key)[:-1]:
                s["status"] = "заменён более новой редакцией"


def main() -> None:
    ensure_dirs(PROCESSED)
    today = dt.date.today()
    reg = load_registry()
    if not reg:
        log("⚠ Нет таблицы реестра (data/raw/registry/table_*.csv) — статусы будут «нет данных».")

    standards, chunks = [], []
    seen_ids: dict[str, int] = {}   # в реестре бывают дубли кодов ТФ внутри стандарта (напр. 06.034 H/01.7)
    for xml in latest_xmls():
        root = ET.parse(xml).getroot()
        for ps in root.iter("ProfessionalStandart"):
            code = txt(ps, "FirstSection/CodeKindProfessionalActivity")
            name = txt(ps, "NameProfessionalStandart")
            regn = txt(ps, "RegistrationNumber")
            order = txt(ps, "OrderNumber")
            r = reg.get((regn, norm_order(order)), {})
            st = status(r.get("effective_from", ""), r.get("expires", ""), today, bool(r))
            std = {
                "reg_number": regn, "code": code, "name": name, "order_number": order,
                "order_date": txt(ps, "DateOfApproval"),
                "effective_from": r.get("effective_from", ""), "expires": r.get("expires", ""),
                "status": st, "source_file": xml.name,
            }
            standards.append(std)
            for otf in ps.iter("GeneralizedWorkFunction"):
                o_code, o_name, o_lvl = txt(otf, "CodeOTF"), txt(otf, "NameOTF"), txt(otf, "LevelOfQualification")
                for tf in otf.iter("ParticularWorkFunction"):
                    tf_code, tf_name = txt(tf, "CodeTF"), txt(tf, "NameTF")
                    acts, skills, know = items(tf, "LaborAction"), items(tf, "RequiredSkill"), items(tf, "NecessaryKnowledge")
                    head = (f"Профстандарт {code} «{name}». ОТФ {o_code} «{o_name}», уровень {o_lvl}. "
                            f"ТФ {tf_code} «{tf_name}».")
                    body = (f" Трудовые действия: {'; '.join(acts)}. Необходимые умения: {'; '.join(skills)}."
                            f" Необходимые знания: {'; '.join(know)}.")
                    parts = [body[i:i + MAX_CHARS] for i in range(0, len(body), MAX_CHARS)] or [""]
                    for n, part in enumerate(parts):
                        cid = f"{regn}|{norm_order(order)}|{tf_code}" + (f"|p{n+1}" if len(parts) > 1 else "")
                        seen_ids[cid] = seen_ids.get(cid, 0) + 1
                        if seen_ids[cid] > 1:
                            cid += f"#{seen_ids[cid]}"
                        text = head + part
                        chunks.append({
                            "id": cid, "ps_code": code, "ps_name": name, "reg_number": regn,
                            "order_number": order, "_std": std, "otf_code": o_code, "otf_name": o_name,
                            "level": o_lvl, "tf_code": tf_code, "tf_name": tf_name,
                            "labor_actions": acts, "skills": skills, "knowledge": know,
                            "text": text, "hash": sha256(text),
                        })

    mark_replaced(standards)
    for c in chunks:
        c["status"] = c.pop("_std")["status"]

    # --- сохраняем
    with (PROCESSED / "ps_standards.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(standards[0]), delimiter=";")
        w.writeheader()
        w.writerows(standards)
    with (PROCESSED / "ps_chunks.jsonl").open("w", encoding="utf-8") as f:
        for c in chunks:
            f.write(json.dumps(c, ensure_ascii=False) + "\n")

    # --- что пересчитать
    state_file = PROCESSED / "embedded_hashes.json"
    done = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    queue = [c for c in chunks if done.get(c["id"]) != c["hash"]]
    current = {c["id"] for c in chunks}
    gone = sorted(set(done) - current)
    with (PROCESSED / "embed_queue.jsonl").open("w", encoding="utf-8") as f:
        for c in queue:
            f.write(json.dumps({"id": c["id"], "text": c["text"], "hash": c["hash"]}, ensure_ascii=False) + "\n")
    (PROCESSED / "embed_delete.txt").write_text("\n".join(gone) + ("\n" if gone else ""), encoding="utf-8")

    # --- сводка
    by_status: dict[str, int] = {}
    for s in standards:
        by_status[s["status"]] = by_status.get(s["status"], 0) + 1
    q_chars = sum(len(c["text"]) for c in queue)
    q_tok = q_chars / CHARS_PER_TOKEN
    log(f"Файлы: {', '.join(p.name for p in latest_xmls())}")
    log(f"Стандартов (редакций): {len(standards)}; статусы на {TODAY}: {by_status}")
    log(f"Кусков (ТФ): {len(chunks)}")
    log(f"К векторизации: {len(queue)} кусков, ~{q_tok/1e6:.2f} млн токенов, ~{q_tok/1e6*PRICE_RUB_PER_M:.0f} ₽")
    log(f"К удалению: {len(gone)}")
    log(f"Результат: {PROCESSED}")


if __name__ == "__main__":
    main()
