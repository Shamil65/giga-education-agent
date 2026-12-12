"""Материалы из каталога официальной документации: выбор сайта и разделов, словарь RU→EN, чтение с кэшем — без сети."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import docs_index as D

INDEX = {"sites": {"pandas": {"name": "Документация pandas", "directions": ["pandas", "анализ данных"]},
                   "docker": {"name": "Документация Docker", "directions": ["docker", "devops"]}},
         "entries": [
             {"title": "Group by: split-apply-combine", "url": "https://pandas.pydata.org/docs/user_guide/groupby.html", "site": "pandas"},
             {"title": "Merge, join, concatenate and compare", "url": "https://pandas.pydata.org/docs/user_guide/merging.html", "site": "pandas"},
             {"title": "Working with missing data", "url": "https://pandas.pydata.org/docs/user_guide/missing_data.html", "site": "pandas"},
             {"title": "Docker volumes", "url": "https://docs.docker.com/engine/storage/volumes/", "site": "docker"}]}
GLOSSARY = {"групп": ["groupby", "group"], "объедин": ["merge", "join"], "пропуск": ["missing", "nan"], "том": ["volume"]}


class DocsIndexTest(unittest.TestCase):
    def test_expand_ru_to_en(self):
        self.assertTrue({"groupb", "merge"} <= D.expand("Группировка и объединение таблиц", GLOSSARY))

    def test_find_by_program_direction(self):
        hits = D.find("Группировка данных и объединение таблиц", "Анализ данных на Python, pandas", 3, INDEX, GLOSSARY)
        urls = [h["url"] for h in hits]
        self.assertIn("https://pandas.pydata.org/docs/user_guide/groupby.html", urls)
        self.assertNotIn("https://docs.docker.com/engine/storage/volumes/", urls)      # Docker не относится к программе
        self.assertEqual(D.find("Группировка", "История искусства", 3, INDEX, GLOSSARY), [])  # нет сайта направления

    def test_materials_read_and_cache(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return "Group by: split-apply-combine. " * 40 + "groupby aggregates rows by keys. " * 20

        with TemporaryDirectory() as tmp, patch.object(D, "PAGES", Path(tmp) / "pages.json"), \
                patch.object(D, "_load", side_effect=lambda p: INDEX if p == D.INDEX else GLOSSARY if p == D.GLOSSARY else {} if not Path(p).exists() else __import__("json").loads(Path(p).read_text())):
            mats, cached = D.materials("Группировка данных", "pandas анализ данных", 2, fetch=fetch)
            self.assertTrue(mats and not cached)
            self.assertEqual(mats[0]["origin"], "docs_index")
            self.assertTrue(mats[0]["title"].startswith("Документация pandas: "))
            self.assertTrue(mats[0]["passages"])
            n = len(calls)
            mats2, cached2 = D.materials("Группировка данных", "pandas анализ данных", 2, fetch=fetch)
            self.assertTrue(cached2)                          # второй раз — из кэша, без чтения страниц
            self.assertEqual(len(calls), n)

    def test_offline(self):
        self.assertEqual(D.materials("Группировка", "pandas"), ([], True))   # LIBRARY_OFFLINE=1 в тестах


if __name__ == "__main__":
    unittest.main()
