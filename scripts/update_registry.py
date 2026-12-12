"""Скачивает реестр профстандартов Минтруда и сравнивает с прошлой выгрузкой.

Запускать БЕЗ VPN: сайт profstandart.rosmintrud.ru не пускает зарубежные адреса.

Как устроен сайт (проверено 17.10.2026):
  * таблица на странице — единственное место, где есть «Дата вступления в силу» и «Дата утраты силы»;
    показывается постранично (20/50/100 строк), колонки включаются формой «Настройки отображения полей»;
  * «Скачать в XML» — POST-форма со списком ID стандартов (fn[]) только ТЕКУЩЕЙ страницы;
  * «Скачать в CSV» — весь реестр без учёта фильтра, без дат вступления/утраты силы.

Поэтому скрипт:
  1. включает колонки «Номер/дата приказа», «Область», «Вид» и 100 строк на страницу;
  2. проходит все страницы таблицы с фильтром набора и собирает строки + ID стандартов;
  3. для наборов с полным текстом отправляет форму XML со всеми ID (пачками) и склеивает в один файл;
  4. для «all» дополнительно скачивает CSV и дозаполняет из него недостающие поля;
  5. сравнивает таблицу с прошлой выгрузкой и пишет отчёт.

Наборы:
  all      — весь реестр, только таблица (даты, приказы)            → data/raw/registry/table_all_<дата>.csv
  06       — раздел 06 «Связь, ИКТ»: таблица + полный текст (XML)   → data/raw/ps/ps_06_<дата>.xml
  pedagog  — «Педагог» в названии: таблица + полный текст (XML)     → data/raw/ps/ps_pedagog_<дата>.xml

  py scripts/update_registry.py                 # все наборы
  py scripts/update_registry.py --only 06
  py scripts/update_registry.py --insecure      # если ошибка SSL-сертификата
"""
from __future__ import annotations

import argparse
import csv
import io
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

from common import RAW, REPORTS, TODAY, ensure_dirs, latest_file, log, make_session

BASE = ("https://profstandart.rosmintrud.ru/obshchiy-informatsionnyy-blok/"
        "natsionalnyy-reestr-professionalnykh-standartov/reestr-professionalnykh-standartov/")
XML_URL = urljoin(BASE, "wservGenXMLSave.php")
CSV_URL = urljoin(BASE, "CreateCSV4ALL.php")

# RANGE_PROFACT=799 — внутренний номер раздела 06 на сайте (виден в адресе после фильтра).
PRESETS = {
    "all":     {"params": {}, "xml": False},
    "06":      {"params": {"RANGE_PROFACT": "799"}, "xml": True},
    "pedagog": {"params": {"NAME": "Педагог"}, "xml": True},
}
# Колонки, которые включаем в «Настройках отображения полей» (имена чекбоксов на сайте).
EXTRA_FIELDS = ["N_ORDER", "DATE_STATEMENT", "RANGE_PROFACT", "KIND_PROFACT"]
XML_BATCH = 100

REG_DIR = RAW / "registry"
PS_DIR = RAW / "ps"
DEBUG_DIR = RAW / "registry" / "_debug"

# Заголовки колонок на сайте и в CSV → наши имена.
COLS = {
    "Регистрационный номер": "reg_number",
    "Код профессионального стандарта": "code",
    "Область профессиональной деятельности": "area",
    "Вид профессиональной деятельности": "kind",
    "Наименование": "name",
    "Номер приказа Минтруда России": "order_number",
    "Дата приказа Минтруда России": "order_date",
    "Ответственная организация – разработчик": "developer",
    "Дата вступления в силу": "effective_from",
    "Дата утраты силы": "expires",
}
CSV_COLS = {  # английские заголовки «Скачать в CSV»
    "standard_number": "reg_number", "standard_code": "code", "professional_area": "area",
    "professional_type": "kind", "standard_name": "name", "order_Mintrud": "order_raw",
}
OUT_COLS = ["reg_number", "code", "name", "order_number", "order_date",
            "effective_from", "expires", "area", "kind", "developer", "element_id"]
KEY = ("reg_number", "order_number")          # одна редакция стандарта
WATCH = ("code", "name", "order_date", "effective_from", "expires")


def norm_header(h: str) -> str | None:
    if h in OUT_COLS:                      # наша собственная таблица table_*.csv
        return h
    if h in CSV_COLS:
        return CSV_COLS[h]
    h = re.sub(r"\s+", " ", h).strip().replace("—", "–").replace(" - ", " – ")
    for ru, en in COLS.items():
        if h.lower().startswith(ru.lower()[:20]):
            return en
    return None


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


# ---------------------------------------------------------------- сайт

def prepare(session) -> None:
    """Включает нужные колонки и 100 строк на страницу (сайт хранит это в сессии)."""
    try:
        session.get(BASE, params={**{f: "on" for f in EXTRA_FIELDS}, "set_fields": "Применить"}, timeout=60)
        session.post(BASE, data={"PSCount": "100", "save": "Показать"}, timeout=60)
    except Exception as e:  # noqa: BLE001
        log(f"  ⚠ не удалось применить настройки отображения: {e}")


def get_page(session, params: dict, page: int):
    q = {"set_filter": "Y", "PAGEN_1": str(page), "SIZEN_1": "100", **params}
    r = session.get(BASE, params=q, timeout=90)
    r.raise_for_status()
    if not r.encoding or r.encoding.lower() == "iso-8859-1":
        r.encoding = r.apparent_encoding
    return r


def parse_page(html: str) -> list[dict]:
    """Строки таблицы реестра + element_id (ID стандарта на сайте, он же fn[] для XML)."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for table in soup.find_all("table"):
        headers = [norm_header(clean(th.get_text(" ", strip=True))) for th in table.find_all("th")]
        if "name" not in headers or "reg_number" not in headers:
            continue
        rows = []
        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < 3:
                continue
            rec = {h: clean(td.get_text(" ", strip=True)) for h, td in zip(headers, tds) if h}
            a = tr.find("a", href=re.compile(r"ELEMENT_ID=\d+"))
            if a:
                rec["element_id"] = parse_qs(urlparse(a["href"]).query)["ELEMENT_ID"][0]
            if rec.get("name"):
                rows.append(rec)
        return rows
    return []


def scrape(session, preset: str, params: dict, max_pages: int = 200) -> list[dict]:
    rows, seen = [], set()
    for page in range(1, max_pages + 1):
        r = get_page(session, params, page)
        if page == 1:
            (DEBUG_DIR / f"{preset}_page_{TODAY}.html").write_text(r.text, encoding="utf-8")
        got = parse_page(r.text)
        ids = {x.get("element_id") or (x.get("reg_number"), x.get("name")) for x in got}
        if not got or ids <= seen:           # пустая страница или сайт вернул последнюю ещё раз
            break
        seen |= ids
        rows += got
        if page == 1:
            log(f"  колонки: {', '.join(sorted(got[0]))}; строк на странице: {len(got)}")
        if page % 5 == 0:
            log(f"  … страница {page}, строк {len(rows)}")
    return rows


def download_xml(session, ids: list[str], preset: str) -> Path | None:
    """POST формы «Скачать в XML» пачками, склейка в один файл."""
    merged_root, container, total = None, None, 0
    for i in range(0, len(ids), XML_BATCH):
        part = ids[i:i + XML_BATCH]
        data = [("fn[]", x) for x in part] + [("save", "Скачать в XML")]
        r = session.post(XML_URL, data=data, timeout=600, headers={"Referer": BASE})
        body = r.content.lstrip(b"\xef\xbb\xbf").lstrip()
        if not body.startswith(b"<"):
            bad = DEBUG_DIR / f"{preset}_xml_batch{i // XML_BATCH + 1}_{TODAY}.bin"
            bad.write_bytes(r.content)
            log(f"  [xml] пачка {i // XML_BATCH + 1}: ответ не XML (HTTP {r.status_code}, {len(r.content)} байт) → {bad.name}")
            return None
        root = ET.fromstring(body)
        found = root.findall(".//ProfessionalStandart")
        total += len(found)
        if merged_root is None:
            merged_root = root
            container = root.find(".//ProfessionalStandarts")
            if container is None:
                container = root
        else:
            for ps in found:
                container.append(ps)
        log(f"  [xml] пачка {i // XML_BATCH + 1}: {len(found)} стандартов")
    if merged_root is None:
        return None
    out = PS_DIR / f"ps_{preset}_{TODAY}.xml"
    ET.ElementTree(merged_root).write(out, encoding="utf-8", xml_declaration=True)
    log(f"  [xml] сохранено: {out.name} — {total} стандартов из {len(ids)}, {out.stat().st_size / 1e6:.1f} МБ")
    if total < len(ids):
        log("  ⚠ стандартов в XML меньше, чем строк в таблице — проверьте вручную.")
    return out


def download_csv(session) -> list[dict]:
    try:
        r = session.post(CSV_URL, data={"save": "Скачать в CSV"}, timeout=300, headers={"Referer": BASE})
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        log(f"  [csv] ошибка: {e}")
        return []
    path = REG_DIR / f"registry_csv_{TODAY}.csv"
    path.write_bytes(r.content)
    rows = rows_from_csv(path)
    log(f"  [csv] сохранено: {path.name}, строк {len(rows)}")
    return rows


# ---------------------------------------------------------------- чтение файлов (используется и build_ps_chunks)

def split_order(rec: dict) -> dict:
    """«605н от 31.08.2021» → order_number=605н, order_date=31.08.2021."""
    raw = rec.pop("order_raw", "")
    if raw and not rec.get("order_number"):
        m = re.match(r"\s*(\S+)\s+от\s+(\d{2}\.\d{2}\.\d{4})", raw)
        rec["order_number"], rec["order_date"] = (m.group(1), m.group(2)) if m else (raw.strip(), "")
    return rec


def rows_from_csv(path: Path) -> list[dict]:
    raw = path.read_bytes()
    text = ""
    for enc in ("utf-8-sig", "cp1251"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    reader = csv.reader(io.StringIO(text), delimiter=";")
    header = [norm_header(h.strip()) for h in next(reader, [])]
    out = []
    for row in reader:
        rec = {h: v.strip() for h, v in zip(header, row) if h}
        if any(rec.values()):
            out.append(split_order(rec))
    return out


def rows_from_xlsx(path: Path) -> list[dict]:
    from openpyxl import load_workbook
    ws = load_workbook(path, read_only=True).active
    it = ws.iter_rows(values_only=True)
    header = [norm_header(str(h or "")) for h in next(it)]
    out = []
    for row in it:
        rec = {h: ("" if v is None else str(v)).strip() for h, v in zip(header, row) if h}
        if any(rec.values()):
            out.append(split_order(rec))
    return out


def _d(s: str) -> str:
    """dd.mm.yyyy → yyyy-mm-dd для сортировки (пусто → '')."""
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", s or "")
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else ""


def fill_from_csv(rows: list[dict], csv_rows: list[dict]) -> int:
    """Дозаполняет приказ/область/вид из CSV, если их нет в HTML-таблице.

    Сопоставление по рег. номеру; если редакций несколько — по названию, а если и названия
    одинаковые — по порядку дат (более поздний приказ ↔ более поздняя дата вступления в силу).
    """
    by_reg: dict[str, list[dict]] = {}
    for c in csv_rows:
        by_reg.setdefault(c.get("reg_number", ""), []).append(c)
    html_by_reg: dict[str, list[dict]] = {}
    for r in rows:
        html_by_reg.setdefault(r.get("reg_number", ""), []).append(r)

    pairs: list[tuple[dict, dict]] = []
    for reg, hs in html_by_reg.items():
        cs = by_reg.get(reg, [])
        if not cs:
            continue
        rest_h, rest_c = [], list(cs)
        for h in hs:
            m = [c for c in rest_c if h.get("order_number") and c.get("order_number") == h["order_number"]]
            if not m:
                m = [c for c in rest_c if clean(c.get("name", "")).lower() == clean(h.get("name", "")).lower()]
            if len(m) == 1:
                pairs.append((h, m[0]))
                rest_c.remove(m[0])
            else:
                rest_h.append(h)
        if rest_h and len(rest_h) == len(rest_c):
            hs_sorted = sorted(rest_h, key=lambda r: (_d(r.get("effective_from", "")) or "0000", r.get("element_id", "")))
            cs_sorted = sorted(rest_c, key=lambda c: _d(c.get("order_date", "")) or "0000")
            pairs += list(zip(hs_sorted, cs_sorted))
        elif rest_h:
            # строк меньше, чем редакций: берём самый поздний приказ, изданный до вступления в силу
            for h in rest_h:
                eff = _d(h.get("effective_from", ""))
                ok = [c for c in rest_c if eff and _d(c.get("order_date", "")) and _d(c["order_date"]) <= eff]
                if ok:
                    c = max(ok, key=lambda c: _d(c["order_date"]))
                    pairs.append((h, c))
                    rest_c.remove(c)

    filled = 0
    for h, c in pairs:
        for k in ("order_number", "order_date", "area", "kind"):
            if not h.get(k) and c.get(k):
                h[k] = c[k]
                filled += 1
    return filled


def write_csv(rows: list[dict], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=OUT_COLS, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


# ---------------------------------------------------------------- сравнение

def diff(old: list[dict], new: list[dict]) -> dict:
    k = lambda r: tuple(r.get(x, "") for x in KEY)  # noqa: E731
    o, n = {k(r): r for r in old}, {k(r): r for r in new}
    changed = []
    for key in o.keys() & n.keys():
        d = {f: (o[key].get(f, ""), n[key].get(f, "")) for f in WATCH if o[key].get(f, "") != n[key].get(f, "")}
        if d:
            changed.append((n[key], d))
    return {"added": [n[x] for x in n.keys() - o.keys()],
            "removed": [o[x] for x in o.keys() - n.keys()],
            "changed": changed}


def write_report(preset: str, d: dict, prev: Path | None, total: int) -> Path:
    ensure_dirs(REPORTS)
    p = REPORTS / f"registry_{preset}_{TODAY}.md"
    L = [f"# Изменения реестра ПС — набор «{preset}», {TODAY}", "",
         f"Строк: {total}. Сравнение с: {prev.name if prev else 'нет прошлой выгрузки (первый запуск)'}", ""]
    fmt = lambda r: f"{r.get('code','')} {r.get('name','')} (приказ {r.get('order_number','')} от {r.get('order_date','')})"  # noqa: E731
    if prev:
        L += [f"## Новые ({len(d['added'])})"] + [f"- {fmt(r)}" for r in d["added"]] + [""]
        L += [f"## Исчезли ({len(d['removed'])})"] + [f"- {fmt(r)}" for r in d["removed"]] + [""]
        L += [f"## Изменились ({len(d['changed'])})"]
        for r, ch in d["changed"]:
            L.append(f"- {fmt(r)}: " + "; ".join(f"{f}: «{a}» → «{b}»" for f, (a, b) in ch.items()))
    p.write_text("\n".join(L) + "\n", encoding="utf-8")
    return p


# ---------------------------------------------------------------- main

def run(preset: str, session, csv_rows: list[dict]) -> None:
    cfg = PRESETS[preset]
    log(f"\n=== Набор «{preset}» ===")
    rows = scrape(session, preset, cfg["params"])
    if not rows:
        log(f"  !!! таблица не найдена. Пришлите data/raw/registry/_debug/{preset}_page_{TODAY}.html")
        return
    if csv_rows and any(not r.get("order_number") for r in rows):
        n = fill_from_csv(rows, csv_rows)
        log(f"  дозаполнено из CSV полей: {n}")
    missing = sum(1 for r in rows if not r.get("order_number"))
    if missing:
        log(f"  ⚠ без номера приказа: {missing} строк (не удалось однозначно сопоставить)")

    out = REG_DIR / f"table_{preset}_{TODAY}.csv"
    prev = latest_file(REG_DIR, f"table_{preset}_*.csv", exclude=out)
    old = [r for r in (rows_from_csv(prev) if prev else []) if r.get("reg_number")]
    write_csv(rows, out)
    log(f"  таблица: {out.name}, строк: {len(rows)}")
    d = diff(old, rows)
    rep = write_report(preset, d, prev if old else None, len(rows))
    if old:
        log(f"  изменения: новых {len(d['added'])}, исчезло {len(d['removed'])}, изменилось {len(d['changed'])} → {rep.name}")

    if cfg["xml"]:
        ids = [r["element_id"] for r in rows if r.get("element_id")]
        if not ids:
            log("  ⚠ нет ID стандартов для XML — скачайте «Скачать в XML» вручную.")
        elif not download_xml(session, ids, preset):
            log("  ⚠ полный текст (XML) не скачан — скачайте кнопкой «Скачать в XML» вручную.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", choices=PRESETS, action="append", help="какие наборы обновить")
    ap.add_argument("--insecure", action="store_true", help="не проверять SSL-сертификат")
    a = ap.parse_args()
    ensure_dirs(REG_DIR, PS_DIR, DEBUG_DIR)
    s = make_session(a.insecure)
    try:
        prepare(s)
        log("CSV всего реестра (для номеров приказов, области и вида)…")
        csv_rows = download_csv(s)
        for p in a.only or list(PRESETS):
            run(p, s, csv_rows)
    except Exception as e:  # noqa: BLE001
        if "SSL" in type(e).__name__ or "SSL" in str(e):
            sys.exit(f"\nОшибка SSL: {e}\nЗапустите с --insecure или установите сертификаты НУЦ Минцифры.")
        raise
    log("\nГотово. Дальше: py scripts/build_ps_chunks.py")


if __name__ == "__main__":
    main()
