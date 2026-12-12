"""Общие пути и HTTP-сессия для скриптов обновления данных."""
from __future__ import annotations

import datetime as dt
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # папка проекта
DATA = ROOT / "data"
RAW = DATA / "raw"
CURATED = DATA / "curated"
PROCESSED = DATA / "processed"
REPORTS = DATA / "reports"

TODAY = dt.date.today().isoformat()

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def ensure_dirs(*dirs: Path) -> None:
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_session(insecure: bool = False):
    """requests-сессия с браузерным User-Agent.

    insecure=True отключает проверку SSL-сертификата. Нужно для сайтов
    с сертификатом российского УЦ (НУЦ Минцифры), если он не установлен
    в системе. Лучше установить сертификат, но для разового запуска можно так.
    """
    try:
        import requests
    except ImportError:
        sys.exit("Нет пакета requests. Установите: py -m pip install -r scripts/requirements.txt")
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "ru-RU,ru;q=0.9"})
    if insecure:
        import urllib3
        urllib3.disable_warnings()
        s.verify = False
    return s


def latest_file(folder: Path, pattern: str, exclude: Path | None = None) -> Path | None:
    files = sorted(p for p in folder.glob(pattern) if p != exclude)
    return files[-1] if files else None


def log(msg: str) -> None:
    print(msg, flush=True)
