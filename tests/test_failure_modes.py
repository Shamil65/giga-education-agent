"""Сбои внешних сервисов не должны останавливать сборку курса: Яндекс без денег/ключа, каталог РГБ недоступен или
отвечает пусто, сайты документации не открываются. Подставная модель, без сети."""
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import app.pipeline as P
import app.request_llm as R
import app.search as S
from app import docs_index as D
from app import library as L
from tests.test_content import ContentGW
from tests.test_pipeline import QUERIES
from tests.test_run import FakeKB


def http_error(code):
    def post(*a, **k):
        raise urllib.error.HTTPError("https://searchapi.api.cloud.yandex.net", code, "Payment Required", {}, None)
    return post


class FailureModes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        R.CACHE = Path(self.tmp.name) / "c.json"
        self._kb, P.KB = P.KB, FakeKB
        self.patches = [patch.object(S, "_env", lambda: ("key", "folder")),
                        patch.object(S, "spent_today", lambda: 0.0),
                        patch.object(S, "_cache", lambda: {}),
                        patch.object(S, "_log", lambda rec: None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        P.KB = self._kb
        L._down.clear()
        D._down.clear()
        S._down.clear()
        self.tmp.cleanup()

    def run_q1(self):
        from app.run import run
        t = time.time()
        r = run(QUERIES["Q1"]["request"], gateway=ContentGW(), out_dir=Path(self.tmp.name) / "o", content=True)
        return r, time.time() - t

    def assert_kit(self, r):
        self.assertIn("content", r)
        d = Path(self.tmp.name) / "o" / r["id"]
        for f in ("program.docx", "kit.docx", "tests.gift", "program.json"):
            self.assertTrue((d / f).exists(), f)

    def test_yandex_out_of_money_and_catalog_down(self):
        """Яндекс отвечает 402 (нет денег) или 403 (ключ удалён сторожем), каталог РГБ недоступен — курс собирается,
        книги помечены «не подтверждено»."""
        for code in (402, 403):
            with patch.object(S, "_post", http_error(code)), \
                 patch.object(L, "fetch", side_effect=L.LibraryUnavailable("нет сети")):
                r, _ = self.run_q1()
                self.assert_kit(r)
                books = r["content"]["extras"]["books_main"]
                self.assertTrue(books and all(b["status"] == "не подтверждено" for b in books))
                codes = {i["code"] for i in r["content"]["issues"]}
                self.assertIn("sources.catalog_unavailable", codes)

    def test_yandex_refusal_not_repeated(self):
        """После отказа Яндекса (402) следующие запросы не отправляются 10 минут — не тратим время на каждый модуль."""
        calls = []

        def post(*a, **k):
            calls.append(1)
            http_error(402)()
        import os
        with patch.object(S, "_post", post), patch.object(S, "USAGE", Path(self.tmp.name) / "u.jsonl"), \
             patch.dict(os.environ, {"LIBRARY_OFFLINE": "0"}):
            for i in range(3):
                with self.assertRaises(S.SearchUnavailable):
                    S.search(f"docker volumes {i}", ["docs.docker.com"])
        self.assertEqual(len(calls), 1)

    def test_book_check_unexpected_error(self):
        """Проверка книги падает непредвиденной ошибкой — курс всё равно собирается."""
        with patch.object(S, "verify_book", side_effect=RuntimeError("сбой")), \
             patch.object(S, "_post", http_error(402)), \
             patch.object(L, "fetch", side_effect=L.LibraryUnavailable("нет сети")):
            r, _ = self.run_q1()
            self.assert_kit(r)

    def test_catalog_answers_empty(self):
        """Каталог отвечает, но без записей (сменилась разметка) — книги модели не выбрасываются как «не найденные»."""
        with patch.object(S, "_post", http_error(402)), patch.object(L, "fetch", return_value=""), \
             patch.object(L, "_cache", lambda: {}), patch.object(L, "_save_cache", lambda c: None):
            r, _ = self.run_q1()
            self.assert_kit(r)
            self.assertTrue(r["content"]["extras"]["books_main"])
            self.assertNotIn("sources.dropped", {i["code"] for i in r["content"]["issues"]})

    def test_catalog_hangs_only_once(self):
        """Каталог не отвечает — после первой неудачи он считается недоступным, следующие запросы не ждут таймаут."""
        calls = []

        def slow(q, cfg):
            calls.append(q)
            raise L.LibraryUnavailable("таймаут")
        import os
        with patch.object(L, "fetch", side_effect=slow), patch.object(L, "_cache", lambda: {}), \
             patch.dict(os.environ, {"LIBRARY_OFFLINE": "0"}):
            for _ in range(3):
                with self.assertRaises(L.LibraryUnavailable):
                    L.search("python " + str(_))
        self.assertEqual(len(calls), 1)

    def test_docs_site_down_skipped(self):
        """Сайт документации не открывается — его страницы пропускаются без ожидания, после первой неудачи."""
        index = {"sites": {"pandas": {"name": "pandas", "directions": ["pandas"]}},
                 "entries": [{"title": f"Group by {i}", "url": f"https://pandas.pydata.org/p{i}.html", "site": "pandas"} for i in range(5)]}
        calls = []

        def fetch(url):
            calls.append(url)
            raise TimeoutError("timeout")
        with patch.object(D, "_load", side_effect=lambda p: index if p == D.INDEX else {"групп": ["group"]} if p == D.GLOSSARY else {}):
            mats, _ = D.materials("Группировка group", "pandas", 3, fetch=fetch)
        self.assertEqual(mats, [])
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
