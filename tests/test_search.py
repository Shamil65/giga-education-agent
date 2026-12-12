"""Модуль поиска по доверенным источникам (app/search.py) — без обращения к API: подставной ответ Яндекса."""
import base64
import json
import tempfile
import unittest
from pathlib import Path

import app.search as S

XML = """<?xml version="1.0" encoding="utf-8"?>
<yandexsearch version="1.0"><response><results><grouping>
<group><doc><url>https://pandas.pydata.org/docs/user_guide/groupby.html</url><domain>pandas.pydata.org</domain>
<title>Group by: split-apply-combine — <hlword>pandas</hlword> documentation</title><headline>GroupBy</headline>
<passages><passage>By “group by” we are referring to a process involving <hlword>splitting</hlword> the data</passage></passages></doc></group>
<group><doc><url>https://someblog.example.com/pandas</url><domain>someblog.example.com</domain><title>Мой курс по pandas</title>
<headline></headline><passages><passage>скопированный курс</passage></passages></doc></group>
<group><doc><url>https://search.rsl.ru/ru/record/01001</url><domain>search.rsl.ru</domain>
<title>Python и анализ данных / Маккинни У.</title><headline>ДМК Пресс, 2023</headline><passages/></doc></group>
</grouping></results></response></yandexsearch>"""

NOT_FOUND = """<yandexsearch version="1.0"><response><error code="15">Sorry, there are no results</error></response></yandexsearch>"""


class FakePost:
    def __init__(self, xml=XML):
        self.calls, self.xml = [], xml

    def __call__(self, url, body, key, timeout):
        self.calls.append(body)
        return {"rawData": base64.b64encode(self.xml.encode("utf-8")).decode()}


class TestSearch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self._paths = (S.CACHE, S.USAGE)
        S.CACHE, S.USAGE = t / "cache.json", t / "usage.jsonl"
        import os
        self._env = {k: os.environ.get(k) for k in ("YANDEX_SEARCH_API_KEY", "YANDEX_FOLDER_ID")}
        os.environ.update({"YANDEX_SEARCH_API_KEY": "test", "YANDEX_FOLDER_ID": "f"})

    def tearDown(self):
        import os
        S.CACHE, S.USAGE = self._paths
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_parse_and_filter_trusted(self):
        docs = S.parse_xml(XML)
        self.assertEqual(len(docs), 3)
        self.assertIn("pandas documentation", docs[0]["title"])
        self.assertIn("splitting", docs[0]["passages"][0])
        self.assertEqual(S.parse_xml(NOT_FOUND), [])
        post = FakePost()
        r = S.search("pandas группировка", ["pandas.pydata.org"], post=post)
        self.assertEqual([x["domain"] for x in r["results"]], ["pandas.pydata.org"])     # блог отброшен
        self.assertIn("site:pandas.pydata.org", post.calls[0]["query"]["queryText"])

    def test_cache_and_budget(self):
        post = FakePost()
        S.search("pandas группировка", ["pandas.pydata.org"], post=post)
        r = S.search("pandas группировка", ["pandas.pydata.org"], post=post)
        self.assertTrue(r["cached"])
        self.assertEqual(len(post.calls), 1)                                              # повтор бесплатный
        cfg = S.load_config()
        cfg["api"]["daily_limit_rub"] = 1.0
        S.search("numpy массивы", ["numpy.org"], cfg=cfg, post=post)                    # 2 × 0,49 ₽ ≤ 1 ₽ — ещё можно
        with self.assertRaises(S.SearchUnavailable):
            S.search("matplotlib графики", ["matplotlib.org"], cfg=cfg, post=post)      # лимит исчерпан
        self.assertAlmostEqual(S.spent_today(), 2 * cfg["api"]["price_sync_rub"])

    def test_query_limit_400(self):
        q = S.build_query("тема " * 100, [f"docs{i}.example.org" for i in range(30)])
        self.assertLessEqual(len(q), 400)

    def test_domains_for_topic(self):
        self.assertEqual(S.domains_for("pandas группировка и агрегация данных")[:1], ["pandas.pydata.org"])
        self.assertIn("kotlinlang.org", S.domains_for("Kotlin корутины Android"))
        self.assertNotIn("bdu.fstec.ru", S.domains_for("pandas группировка данных"))   # «данных» не тянет ФСТЭК

    def test_verify_book(self):
        r = S.verify_book("Python и анализ данных", "Маккинни", post=FakePost())
        self.assertEqual(r["status"], "подтверждено")
        self.assertIn("rsl.ru", r["url"])
        r = S.verify_book("Несуществующая книга про всё", "Иванов", post=FakePost(NOT_FOUND))
        self.assertEqual(r["status"], "не подтверждено")

    def test_no_key(self):
        import os
        os.environ.pop("YANDEX_SEARCH_API_KEY")
        home = os.environ.get("HOME")
        os.environ["HOME"] = self.tmp.name
        try:
            with self.assertRaises(S.SearchUnavailable):
                S.search("pandas", ["pandas.pydata.org"])
        finally:
            if home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = home


if __name__ == "__main__":
    unittest.main()
