"""Обновляет актуальные версии библиотек и сроки поддержки технологий.

Источники:
  PyPI JSON API       https://pypi.org/pypi/<пакет>/json        — последняя версия и дата релиза
  endoflife.date API  https://endoflife.date/api/<продукт>.json — какие версии поддерживаются и до когда

Что отслеживать — в scripts/tech_config.json (можно дополнять).

Выход:
  data/curated/tech_pypi_<дата>.csv  — пакет; версия; дата релиза; ссылка
  data/curated/tech_eol_<дата>.csv   — продукт; версия; дата выхода; поддержка до; статус; последняя минорная
  data/reports/tech_<дата>.md        — что изменилось с прошлого запуска

  py scripts/update_tech.py
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
from pathlib import Path

from common import CURATED, REPORTS, TODAY, ensure_dirs, latest_file, log, make_session

CFG = Path(__file__).with_name("tech_config.json")


class Offline(Exception):
    pass


def guard(fails: list[int], e: Exception, site: str) -> None:
    """Три ошибки соединения подряд — сайт недоступен, дальше не мучаемся."""
    if "Connection" in type(e).__name__ or "Proxy" in str(e) or "Timeout" in type(e).__name__:
        fails[0] += 1
        if fails[0] >= 3:
            raise Offline(f"{site} недоступен (нет интернета, VPN или блокировка): {e}")
    else:
        fails[0] = 0


def pypi(session, pkgs: list[str]) -> list[dict]:
    out, fails = [], [0]
    for p in pkgs:
        try:
            r = session.get(f"https://pypi.org/pypi/{p}/json", timeout=30)
            r.raise_for_status()
            j = r.json()
            ver = j["info"]["version"]
            files = j.get("releases", {}).get(ver) or []
            date = min((f["upload_time"][:10] for f in files), default="")
            out.append({"package": j["info"]["name"], "version": ver, "released": date,
                        "url": f"https://pypi.org/project/{p}/"})
            log(f"  pypi {p}: {ver} ({date})")
            fails[0] = 0
        except Exception as e:  # noqa: BLE001
            log(f"  pypi {p}: ошибка {type(e).__name__}")
            guard(fails, e, "pypi.org")
    return out


def eol_status(eol, today: dt.date) -> str:
    if eol is False:
        return "поддерживается"
    if eol is True:
        return "не поддерживается"
    try:
        return "поддерживается" if dt.date.fromisoformat(str(eol)) > today else "не поддерживается"
    except ValueError:
        return "нет данных"


def eol(session, products: list[str]) -> list[dict]:
    out, today, fails = [], dt.date.today(), [0]
    for p in products:
        try:
            r = session.get(f"https://endoflife.date/api/{p}.json", timeout=30)
            if r.status_code == 404:
                log(f"  eol {p}: нет такого продукта на endoflife.date — проверьте имя")
                continue
            r.raise_for_status()
            for c in r.json():
                out.append({"product": p, "cycle": str(c.get("cycle", "")), "release": c.get("releaseDate", ""),
                            "eol": c.get("eol", ""), "status": eol_status(c.get("eol"), today),
                            "latest": c.get("latest", ""), "lts": c.get("lts", "")})
            sup = [x["cycle"] for x in out if x["product"] == p and x["status"] == "поддерживается"]
            log(f"  eol {p}: поддерживаются {', '.join(sup[:6]) or '—'}")
            fails[0] = 0
        except Exception as e:  # noqa: BLE001
            log(f"  eol {p}: ошибка {type(e).__name__}")
            guard(fails, e, "endoflife.date")
    return out


def save(rows: list[dict], path: Path) -> None:
    if not rows:
        return
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), delimiter=";")
        w.writeheader()
        w.writerows(rows)


def load(path: Path | None) -> list[dict]:
    if not path:
        return []
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f, delimiter=";"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--insecure", action="store_true")
    a = ap.parse_args()
    ensure_dirs(CURATED, REPORTS)
    cfg = json.loads(CFG.read_text(encoding="utf-8"))
    s = make_session(a.insecure)

    f_py, f_eol = CURATED / f"tech_pypi_{TODAY}.csv", CURATED / f"tech_eol_{TODAY}.csv"
    prev_py = load(latest_file(CURATED, "tech_pypi_*.csv", exclude=f_py))
    prev_eol = load(latest_file(CURATED, "tech_eol_*.csv", exclude=f_eol))

    py, ev = [], []
    try:
        log("PyPI…")
        py = pypi(s, cfg["pypi"])
        save(py, f_py)
    except Offline as e:
        log(f"  ✗ {e}")
    try:
        log("endoflife.date…")
        ev = eol(s, cfg["eol"])
        save(ev, f_eol)
    except Offline as e:
        log(f"  ✗ {e}")
    if not py and not ev:
        log("\nНичего не скачано — проверьте интернет и запустите снова.")
        return

    L = [f"# Изменения версий и сроков поддержки — {TODAY}", ""]
    old = {r["package"]: r["version"] for r in prev_py}
    ups = [f"- {r['package']}: {old[r['package']]} → {r['version']}" for r in py
           if r["package"] in old and old[r["package"]] != r["version"]]
    L += [f"## Новые версии пакетов ({len(ups)})"] + ups + [""]
    old_s = {(r["product"], r["cycle"]): r["status"] for r in prev_eol}
    ends = [f"- {r['product']} {r['cycle']}: {old_s[(r['product'], r['cycle'])]} → {r['status']}"
            for r in ev if (r["product"], r["cycle"]) in old_s and old_s[(r["product"], r["cycle"])] != r["status"]]
    new_c = [f"- {r['product']} {r['cycle']} (вышла {r['release']})" for r in ev
             if prev_eol and (r["product"], r["cycle"]) not in old_s]
    L += [f"## Сменился статус поддержки ({len(ends)})"] + ends + [""]
    L += [f"## Новые версии продуктов ({len(new_c)})"] + new_c + [""]
    if not prev_py:
        L.append("_Первый запуск — сравнивать не с чем._")
    rep = REPORTS / f"tech_{TODAY}.md"
    rep.write_text("\n".join(L) + "\n", encoding="utf-8")
    got = ", ".join(f.name for f, rows in ((f_py, py), (f_eol, ev)) if rows)
    log(f"\nГотово: {got}; отчёт {rep.name}")


if __name__ == "__main__":
    main()
