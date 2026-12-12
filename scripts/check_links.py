"""Проверяет, что ссылки из списка источников открываются.

Вход:  data/curated/sources.csv — разделитель «;», колонка url (или URL). Остальные колонки любые.
Выход: data/reports/links_<дата>.csv — те же строки + http_status, ok, checked.

  py scripts/check_links.py
  py scripts/check_links.py --file data/curated/my_links.csv
"""
from __future__ import annotations

import argparse
import csv
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from common import CURATED, REPORTS, ROOT, TODAY, ensure_dirs, log, make_session


def check(session, url: str) -> tuple[str, bool]:
    try:
        r = session.head(url, timeout=20, allow_redirects=True)
        if r.status_code in (403, 405) or r.status_code >= 500:
            r = session.get(url, timeout=30, allow_redirects=True, stream=True)
        return str(r.status_code), r.status_code < 400
    except Exception as e:  # noqa: BLE001
        return type(e).__name__, False


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", default=str(CURATED / "sources.csv"))
    ap.add_argument("--insecure", action="store_true")
    a = ap.parse_args()
    src = Path(a.file) if Path(a.file).is_absolute() else ROOT / a.file
    if not src.exists():
        log(f"Нет файла {src}. Создайте CSV с колонкой url (разделитель «;»).")
        return
    ensure_dirs(REPORTS)
    with src.open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    col = next((c for c in (rows[0].keys() if rows else []) if c.strip().lower() == "url"), None)
    if not col:
        log("В файле нет колонки url.")
        return
    s = make_session(a.insecure)
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(lambda r: check(s, r[col].strip()) if r[col].strip() else ("", False), rows))
    bad = 0
    for r, (code, ok) in zip(rows, res):
        r.update(http_status=code, ok="да" if ok else "НЕТ", checked=TODAY)
        if not ok:
            bad += 1
            log(f"  ✗ {code}  {r[col]}")
    out = REPORTS / f"links_{TODAY}.csv"
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), delimiter=";")
        w.writeheader()
        w.writerows(rows)
    log(f"Проверено {len(rows)}, не открываются {bad}. Отчёт: {out}")


if __name__ == "__main__":
    main()
