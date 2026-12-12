"""Собирает базу знаний агента data/kb.sqlite из всех собранных данных.

Только стандартная библиотека Python (sqlite3 + FTS5). Интернет не нужен.

Источники (пути относительно корня проекта):
  data/raw/ps/*.xml                      полный текст профстандартов (свежий файл по каждому набору)
  data/raw/registry/table_all_*.csv      таблица всего реестра (даты вступления/утраты силы)
  data/curated/manifest_norm.csv         нормативка: реквизиты, статусы, замены
  data/processed/norm_txt/<id>.txt       тексты нормативных документов (UTF-8)
  data/curated/templates_acr.json        схема шаблонов АЦР
  data/curated/sources.csv               белый список источников
  data/curated/ai_services_ru.csv        ИИ-сервисы и их доступность в РФ
  data/curated/tech_pypi_*.csv, tech_eol_*.csv   версии библиотек и сроки поддержки

Результат: data/kb.sqlite (пересоздаётся целиком, ~секунды). В Git не коммитится.

  py scripts/build_kb.py            # собрать
  py scripts/build_kb.py --check    # собрать и прогнать проверочные запросы
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DB = DATA / "kb.sqlite"

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);

-- Реестр профстандартов (все 1675 редакций; полный текст — только для части)
CREATE TABLE ps_standard(
  id INTEGER PRIMARY KEY,
  reg_number TEXT, code TEXT, name TEXT,
  order_number TEXT, order_date TEXT, effective_from TEXT, expires TEXT,
  status TEXT,               -- действует | ещё не вступил | утратил силу | заменён более новой редакцией
  area TEXT, kind TEXT, developer TEXT,
  has_fulltext INTEGER DEFAULT 0, source_file TEXT,
  UNIQUE(reg_number, order_number)
);
CREATE INDEX ix_ps_code ON ps_standard(code);

CREATE TABLE ps_otf(id INTEGER PRIMARY KEY, ps_id INTEGER REFERENCES ps_standard(id),
  code TEXT, name TEXT, level TEXT, job_titles TEXT, education TEXT, experience TEXT);
CREATE TABLE ps_tf(id INTEGER PRIMARY KEY, ps_id INTEGER REFERENCES ps_standard(id),
  otf_id INTEGER REFERENCES ps_otf(id), code TEXT, name TEXT, level TEXT, chunk_id TEXT);
CREATE INDEX ix_tf_ps ON ps_tf(ps_id);
CREATE TABLE ps_tf_item(id INTEGER PRIMARY KEY, tf_id INTEGER REFERENCES ps_tf(id),
  kind TEXT,                  -- action | skill | knowledge
  text TEXT);
CREATE INDEX ix_item_tf ON ps_tf_item(tf_id);

-- Нормативка
CREATE TABLE norm_doc(id TEXT PRIMARY KEY, type TEXT, organ TEXT, number TEXT, date TEXT, title TEXT,
  edition TEXT, status TEXT, replaced_by TEXT, scope TEXT, reg_minjust TEXT, url TEXT, file TEXT, checked TEXT,
  citation TEXT);             -- готовая строка для раздела «Нормативно-правовые документы»
CREATE TABLE norm_part(id INTEGER PRIMARY KEY, doc_id TEXT REFERENCES norm_doc(id),
  part TEXT,                  -- «Статья 76» / «фрагмент 3»
  title TEXT, text TEXT);

-- Шаблоны АЦР
CREATE TABLE template(code TEXT PRIMARY KEY, name TEXT, issued_document TEXT,
  requires_prof_standard INTEGER, legal_basis_required TEXT, json TEXT);
CREATE TABLE template_section(template TEXT, sec_id TEXT, parent TEXT, ord INTEGER, title TEXT,
  required INTEGER, type TEXT, table_json TEXT, rules TEXT, PRIMARY KEY(template, sec_id));
CREATE TABLE known_trap(id INTEGER PRIMARY KEY, where_ TEXT, issue TEXT, agent_must TEXT);

-- Справочники
CREATE TABLE source(id INTEGER PRIMARY KEY, direction TEXT, type TEXT, title TEXT, author TEXT,
  publisher TEXT, year TEXT, url TEXT, status TEXT);
CREATE TABLE ai_service(name TEXT PRIMARY KEY, developer TEXT, purpose TEXT, url TEXT,
  available_ru TEXT, registration TEXT, free TEXT, age TEXT, status TEXT, note TEXT, source_url TEXT, checked TEXT);
CREATE TABLE tech_pypi(package TEXT PRIMARY KEY, version TEXT, released TEXT, url TEXT);
CREATE TABLE tech_eol(product TEXT, cycle TEXT, release TEXT, eol TEXT, status TEXT, latest TEXT, lts TEXT,
  PRIMARY KEY(product, cycle));

-- Полнотекстовый поиск
CREATE VIRTUAL TABLE fts_tf USING fts5(tf_id UNINDEXED, ps_code, ps_name, otf_name, tf_code, tf_name, items,
  tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE fts_ps USING fts5(ps_id UNINDEXED, code, name, kind, tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE fts_norm USING fts5(part_id UNINDEXED, doc_id, part, title, text,
  tokenize='unicode61 remove_diacritics 2');
"""


# ---------------------------------------------------------------- утилиты

def clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def parse_date(s: str) -> dt.date | None:
    for f in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime((s or "").strip(), f).date()
        except ValueError:
            pass
    return None


def norm_order(s: str) -> str:
    return re.sub(r"[\s№N]", "", s or "").lower()


def status_of(eff: str, exp: str, today: dt.date) -> str:
    e, x = parse_date(eff), parse_date(exp)
    if e and e > today:
        return "ещё не вступил"
    if x and x <= today:
        return "утратил силу"
    return "действует"


def latest(folder: Path, pattern: str) -> Path | None:
    files = sorted(folder.glob(pattern))
    return files[-1] if files else None


def read_csv(path: Path | None) -> list[dict]:
    if not path or not path.exists():
        return []
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f, delimiter=";"))


def latest_xmls() -> list[Path]:
    groups: dict[str, Path] = {}
    for p in sorted((DATA / "raw" / "ps").glob("*.xml")):
        groups[re.sub(r"_\d{4}-\d{2}-\d{2}$", "", p.stem)] = p
    return list(groups.values())


# ---------------------------------------------------------------- загрузчики

def load_registry(con: sqlite3.Connection, today: dt.date) -> int:
    rows = read_csv(latest(DATA / "raw" / "registry", "table_all_*.csv"))
    for r in rows:
        con.execute(
            "INSERT OR IGNORE INTO ps_standard(reg_number,code,name,order_number,order_date,effective_from,expires,"
            "status,area,kind,developer) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (r.get("reg_number", ""), r.get("code", ""), clean(r.get("name")), r.get("order_number", ""),
             r.get("order_date", ""), r.get("effective_from", ""), r.get("expires", ""),
             status_of(r.get("effective_from", ""), r.get("expires", ""), today),
             clean(r.get("area")), clean(r.get("kind")), clean(r.get("developer"))))
    # несколько действующих редакций одного рег. номера → старые «заменены»
    by_reg: dict[str, list[tuple]] = {}
    for pid, reg, od in con.execute("SELECT id, reg_number, order_date FROM ps_standard WHERE status='действует'"):
        by_reg.setdefault(reg, []).append((parse_date(od) or dt.date.min, pid))
    for lst in by_reg.values():
        for _, pid in sorted(lst)[:-1]:
            con.execute("UPDATE ps_standard SET status='заменён более новой редакцией' WHERE id=?", (pid,))
    return len(rows)


def ps_id_for(con, reg: str, order: str, code: str, name: str, order_date: str, src: str) -> int:
    for pid, o in con.execute("SELECT id, order_number FROM ps_standard WHERE reg_number=?", (reg,)):
        if norm_order(o) == norm_order(order):
            con.execute("UPDATE ps_standard SET has_fulltext=1, source_file=? WHERE id=?", (src, pid))
            return pid
    # нет в таблице реестра (не скачана) — добавляем без дат
    cur = con.execute("INSERT INTO ps_standard(reg_number,code,name,order_number,order_date,status,has_fulltext,"
                      "source_file) VALUES(?,?,?,?,?,'нет данных',1,?)", (reg, code, name, order, order_date, src))
    return cur.lastrowid


def load_ps_fulltext(con: sqlite3.Connection) -> tuple[int, int, int]:
    n_ps = n_tf = n_items = 0
    for xml in latest_xmls():
        root = ET.parse(xml).getroot()
        for ps in root.iter("ProfessionalStandart"):
            t = lambda p: clean(ps.findtext(p))  # noqa: E731
            code, name = t("FirstSection/CodeKindProfessionalActivity"), t("NameProfessionalStandart")
            reg, order = t("RegistrationNumber"), t("OrderNumber")
            pid = ps_id_for(con, reg, order, code, name, t("DateOfApproval"), xml.name)
            if not con.execute("SELECT kind FROM ps_standard WHERE id=?", (pid,)).fetchone()[0]:
                con.execute("UPDATE ps_standard SET kind=? WHERE id=?", (t("FirstSection/KindProfessionalActivity"), pid))
            n_ps += 1
            seen: dict[str, int] = {}
            for otf in ps.iter("GeneralizedWorkFunction"):
                o = lambda p: clean(otf.findtext(p))  # noqa: E731
                ocur = con.execute(
                    "INSERT INTO ps_otf(ps_id,code,name,level,job_titles,education,experience) VALUES(?,?,?,?,?,?,?)",
                    (pid, o("CodeOTF"), o("NameOTF"), o("LevelOfQualification"),
                     "; ".join(clean(x.text) for x in otf.iter("PossibleJobTitle") if x.text),
                     "; ".join(clean(x.text) for x in otf.iter("EducationalRequirement") if x.text),
                     "; ".join(clean(x.text) for x in otf.iter("RequirementsWorkExperience") if x.text)))
                for tf in otf.iter("ParticularWorkFunction"):
                    tcode, tname = clean(tf.findtext("CodeTF")), clean(tf.findtext("NameTF"))
                    cid = f"{reg}|{norm_order(order)}|{tcode}"
                    seen[cid] = seen.get(cid, 0) + 1
                    if seen[cid] > 1:
                        cid += f"#{seen[cid]}"           # дубли кодов ТФ в реестре (06.034 H/01.7)
                    level = tcode.split(".")[-1] if "." in tcode else o("LevelOfQualification")
                    tcur = con.execute("INSERT INTO ps_tf(ps_id,otf_id,code,name,level,chunk_id) VALUES(?,?,?,?,?,?)",
                                       (pid, ocur.lastrowid, tcode, tname, level, cid))
                    items = []
                    for tag, kind in (("LaborAction", "action"), ("RequiredSkill", "skill"), ("NecessaryKnowledge", "knowledge")):
                        for e in tf.iter(tag):
                            if e.text and e.text.strip():
                                items.append((tcur.lastrowid, kind, clean(e.text)))
                    con.executemany("INSERT INTO ps_tf_item(tf_id,kind,text) VALUES(?,?,?)", items)
                    con.execute("INSERT INTO fts_tf(tf_id,ps_code,ps_name,otf_name,tf_code,tf_name,items) "
                                "VALUES(?,?,?,?,?,?,?)",
                                (tcur.lastrowid, code, name, o("NameOTF"), tcode, tname, " ; ".join(i[2] for i in items)))
                    n_tf += 1
                    n_items += len(items)
    return n_ps, n_tf, n_items


def citation(d: dict) -> str:
    """Строка для раздела «Нормативно-правовые документы»."""
    t, org, num, date, title = d["тип"], d["орган"], d["номер"], d["дата"], d["название"]
    title = title.split(" (вместе с")[0]
    if t == "федеральный закон":
        s = f"Федеральный закон от {date} № {num} «{title}»"
    elif t == "письмо":
        s = f"Письмо {org.replace('России', 'России')} от {date} № {num} «{title}»"
    elif t == "постановление":
        s = f"Постановление {org.replace('Правительство РФ', 'Правительства Российской Федерации')} от {date} № {num} «{title}»"
    else:
        org_g = {"Минобрнауки России": "Минобрнауки России", "Минпросвещения России": "Минпросвещения России",
                 "Минтруд России": "Минтруда России"}.get(org, org)
        s = f"Приказ {org_g} от {date} № {num} «{title}»"
        if d.get("рег_Минюст"):
            s += f" (зарегистрирован в Минюсте России {d['рег_Минюст'].replace(' N ', ' № ')})"
    if d.get("редакция", "").startswith("ред."):
        s += f" ({d['редакция'].split(';')[0].split(' (')[0]})"
    return s + "."


def split_norm(text: str) -> list[tuple[str, str, str]]:
    """Законы — по статьям; остальное — по фрагментам ~1500 символов по границам абзацев."""
    arts = list(re.finditer(r"^Статья (\d+(?:\.\d+)*)\. (.+)$", text, re.M))
    if len(arts) >= 5:
        out = []
        for i, m in enumerate(arts):
            end = arts[i + 1].start() if i + 1 < len(arts) else len(text)
            out.append((f"Статья {m.group(1)}", clean(m.group(2)), text[m.start():end].strip()))
        return out
    paras, out, buf, n = [p.strip() for p in text.split("\n\n") if p.strip()], [], "", 0
    for p in paras:
        if len(buf) + len(p) > 1500 and buf:
            n += 1
            out.append((f"фрагмент {n}", "", buf))
            buf = ""
        buf += ("\n\n" if buf else "") + p
    if buf:
        out.append((f"фрагмент {n + 1}", "", buf))
    return out


def load_norm(con: sqlite3.Connection) -> tuple[int, int]:
    docs = read_csv(DATA / "curated" / "manifest_norm.csv")
    n_parts = 0
    for d in docs:
        con.execute("INSERT INTO norm_doc VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (d["id"], d["тип"], d["орган"], d["номер"], d["дата"], d["название"], d["редакция"], d["статус"],
                     d["заменён_на"], d["применение"], d["рег_Минюст"], d["источник_URL"], d["файл"],
                     d["дата_проверки"], citation(d)))
        txt = DATA / "processed" / "norm_txt" / f"{d['id']}.txt"
        if not txt.exists():
            continue
        for part, title, text in split_norm(txt.read_text(encoding="utf-8")):
            cur = con.execute("INSERT INTO norm_part(doc_id,part,title,text) VALUES(?,?,?,?)", (d["id"], part, title, text))
            con.execute("INSERT INTO fts_norm(part_id,doc_id,part,title,text) VALUES(?,?,?,?,?)",
                        (cur.lastrowid, d["id"], part, title, text))
            n_parts += 1
    return len(docs), n_parts


def load_templates(con: sqlite3.Connection) -> int:
    p = DATA / "curated" / "templates_acr.json"
    if not p.exists():
        return 0
    j = json.loads(p.read_text(encoding="utf-8"))
    n = 0
    for code, t in j["templates"].items():
        con.execute("INSERT INTO template VALUES(?,?,?,?,?,?)",
                    (code, t["name"], t.get("issued_document"), int(bool(t.get("requires_prof_standard"))),
                     json.dumps(t.get("legal_basis_required", []), ensure_ascii=False), json.dumps(t, ensure_ascii=False)))

        def walk(secs, parent):
            nonlocal n
            for i, s in enumerate(secs):
                con.execute("INSERT INTO template_section VALUES(?,?,?,?,?,?,?,?,?)",
                            (code, s["id"], parent, i, s["title"], int(bool(s.get("required"))), s.get("type"),
                             json.dumps(s.get("table"), ensure_ascii=False) if s.get("table") else None,
                             json.dumps(s.get("rules", []), ensure_ascii=False)))
                n += 1
                walk(s.get("children", []), s["id"])
        walk(t["sections"], None)
    for tr in j.get("known_traps_in_samples", []):
        con.execute("INSERT INTO known_trap(where_,issue,agent_must) VALUES(?,?,?)", (tr["where"], tr["issue"], tr["agent_must"]))
    return n


def load_refs(con: sqlite3.Connection) -> dict:
    cur = DATA / "curated"
    src = read_csv(cur / "sources.csv")
    con.executemany("INSERT INTO source(direction,type,title,author,publisher,year,url,status) VALUES(?,?,?,?,?,?,?,?)",
                    [(r["направление"], r["тип"], r["название"], r["автор"], r["издатель_или_сайт"], r["год"], r["url"],
                      r["статус"]) for r in src])
    ai = read_csv(cur / "ai_services_ru.csv")
    con.executemany("INSERT OR REPLACE INTO ai_service VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(r["сервис"], r["разработчик"], r["назначение"], r["url"], r["доступен_в_РФ_без_VPN"],
                      r["регистрация"], r["бесплатно"], r.get("возраст", ""), r["статус"], r.get("примечание", ""),
                      r.get("источник", ""), r.get("дата_проверки", "")) for r in ai])
    py = read_csv(latest(cur, "tech_pypi_*.csv"))
    con.executemany("INSERT OR REPLACE INTO tech_pypi VALUES(?,?,?,?)",
                    [(r["package"], r["version"], r["released"], r["url"]) for r in py])
    eol = read_csv(latest(cur, "tech_eol_*.csv"))
    con.executemany("INSERT OR REPLACE INTO tech_eol VALUES(?,?,?,?,?,?,?)",
                    [(r["product"], r["cycle"], r["release"], r["eol"], r["status"], r["latest"], r["lts"]) for r in eol])
    return {"sources": len(src), "ai_services": len(ai), "pypi": len(py), "eol": len(eol)}


# ---------------------------------------------------------------- проверка

CHECKS = [  # (запрос методиста, FTS-запрос, какие коды ПС ожидаем в топе)
    ("Q2: ИИ в работе учителя", "педагог* учебн*", ["01.001"]),
    ("Q3: анализ данных на Python", "анализ* данных", ["06.042", "06.046", "06.011"]),
    ("Q4: кибербезопасность", "защит* информаци*", ["06.030", "06.031", "06.032", "06.033", "06.034", "06.053"]),
    ("Q5: DevOps, Linux, CI/CD", "администрирован* сетев* OR развертывани* OR операционн* систем*", ["06.026", "06.027", "06.028"]),
]


def run_checks(con: sqlite3.Connection) -> None:
    print("\nПроверка поиска ТФ по тестовым запросам (FTS, без эмбеддингов):")
    for label, q, expected in CHECKS:
        rows = con.execute(
            "SELECT DISTINCT s.code FROM fts_tf f JOIN ps_tf t ON t.id=f.tf_id JOIN ps_standard s ON s.id=t.ps_id "
            "WHERE fts_tf MATCH ? AND s.status='действует' ORDER BY bm25(fts_tf) LIMIT 40", (q,)).fetchall()
        top = []
        for (c,) in rows:
            if c not in top:
                top.append(c)
        hit = [e for e in expected if e in top[:8]]
        print(f"  {label:32} топ-8: {', '.join(top[:8])}  → найдено ожидаемых: {len(hit)}/{len(expected)}")
    print("\nПроверка нормативки:")
    for doc, part in (("273-FZ", "Статья 76"), ("273-FZ", "Статья 75"), ("152-FZ", "Статья 3")):
        r = con.execute("SELECT title, length(text) FROM norm_part WHERE doc_id=? AND part=?", (doc, part)).fetchone()
        print(f"  {doc} {part}: {r[0] if r else 'НЕ НАЙДЕНО'} ({r[1] if r else 0} симв.)")
    for (cit,) in con.execute("SELECT citation FROM norm_doc WHERE status LIKE 'действует%' LIMIT 3"):
        print("  ·", cit)
    print("\nКод ТФ из образца АЦР (06.015 C/14.6):",
          con.execute("SELECT t.name, s.status FROM ps_tf t JOIN ps_standard s ON s.id=t.ps_id "
                      "WHERE s.code='06.015' AND t.code='C/14.6' AND s.status='действует'").fetchone())


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--check", action="store_true", help="после сборки прогнать проверочные запросы")
    a = ap.parse_args()
    db = Path(a.db)
    tmp = db.with_suffix(".tmp")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    today = dt.date.today()

    n_reg = load_registry(con, today)
    n_ps, n_tf, n_items = load_ps_fulltext(con)
    con.execute("INSERT INTO fts_ps(ps_id,code,name,kind) SELECT id, code, name, coalesce(kind,'') FROM ps_standard")
    n_docs, n_parts = load_norm(con)
    n_sec = load_templates(con)
    refs = load_refs(con)
    con.executemany("INSERT INTO meta VALUES(?,?)", [("built_at", dt.datetime.now().isoformat(timespec="seconds")),
                                                     ("status_date", today.isoformat())])
    con.commit()
    if a.check:
        run_checks(con)
    con.close()
    if db.exists():
        db.unlink()
    tmp.rename(db)

    print(f"\nГотово: {db}  ({db.stat().st_size / 1e6:.1f} МБ)")
    print(f"  реестр ПС: {n_reg} редакций; полный текст: {n_ps} ПС, {n_tf} ТФ, {n_items} пунктов (действия/умения/знания)")
    print(f"  нормативка: {n_docs} документов, {n_parts} статей/фрагментов")
    print(f"  шаблоны АЦР: {n_sec} разделов; справочники: {refs}")


if __name__ == "__main__":
    main()
