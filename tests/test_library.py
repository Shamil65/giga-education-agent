"""Литература из каталога РГБ: разбор выдачи, выбор по номеру, сверка книг модели, минимумы — без сети."""
import unittest
from unittest.mock import patch

from app import library as L
from app.content import ExtrasOut, catalog_books


def item(rid, author, main, cat="rsl01"):
    return (f'<div class="row search-container pt10" data-id="{rid}"><div class="doc-cover" data-cat="{cat}"></div>'
            f'<b class="js-item-authorinfo" data-id="{rid}">{author}</b><br/>'
            f'<span class="search-descr"><span class="js-item-maininfo" data-id="{rid}">{main}</span></span></div>')


HTML = "".join([
    item("01", "Цуканова, Нина Ивановна.", "Библиотека <b>Pandas</b> в задачах анализа данных : учебное пособие / Н. И. Цуканова. - Москва : Курс, 2025. - 318, [1] с. : ил.; ISBN 978-5-906923-13-4"),
    item("02", "Зверева, Мария Борисовна.", "Анализ данных на языке Python : учебное пособие / М. Б. Зверева ; Министерство науки. - Воронеж : ВГУ, 2023. - 150 с."),
    item("03", "Иванов, Иван.", "Методы анализа данных : дис. ... канд. техн. наук. - Москва, 2022. - 180 с."),
    item("04", "", "Интерэкспо ГЕО-Сибирь. Т. 7. - Новосибирск : СГУГиТ, 2024. - 263 с."),
    item("05", "Лутц, Марк.", "Изучаем Python [Текст] / Марк Лутц ; [пер. с англ.]. - 5-е изд. - Санкт-Петербург : Диалектика, 2020. - 832 с."),
    item("06", "Маккинни, Уэс.", "Python и анализ данных / Уэс Маккинни. - 3-е изд. - Москва : ДМК Пресс, 2023. - 536 с."),
    item("07", "Старый, Автор.", "Анализ данных в Excel / А. Старый. - Москва : Мир, 2001. - 300 с."),
])
CTX = {"title": "Анализ данных на Python", "direction": "анализ данных",
       "modules": [{"id": "1", "title": "Библиотека pandas"}, {"id": "2", "title": "Визуализация"}], "audience": "сотрудники банка"}


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.p = patch.object(L, "fetch", lambda q, cfg: HTML)
        self.c = patch.object(L, "_cache", lambda: {})
        self.s = patch.object(L, "_save_cache", lambda c: None)
        for x in (self.p, self.c, self.s):
            x.start()

    def tearDown(self):
        for x in (self.p, self.c, self.s):
            x.stop()

    def test_parse(self):
        books = L.parse_html(HTML)
        self.assertEqual([b["id"] for b in books], ["01", "02", "05", "06", "07"])    # без диссертации и сборника
        b = books[0]
        self.assertEqual((b["author"], b["place"], b["publisher"], b["year"], b["pages"]), ("Цуканова, Н. И.", "Москва", "Курс", "2025", 318))
        self.assertIn("— Москва : Курс, 2025. — 318 с.", b["ref"])
        self.assertEqual(b["url"], "https://search.rsl.ru/ru/record/01")
        self.assertNotIn("[Текст]", books[2]["ref"])
        self.assertIn("5-е изд.", books[2]["ref"])

    def test_candidates_recent_only(self):
        ids = [b["id"] for b in L.candidates(CTX)]
        self.assertNotIn("07", ids)                                  # 2001 год — старше years_back
        self.assertIn("01", ids)

    def test_verify(self):
        self.assertEqual(L.verify("Изучаем Python", "Лутц М.")["id"], "05")
        self.assertIsNone(L.verify("Искусственный интеллект в образовании: перспективы", "Смирнов А. В."))
        self.assertIsNone(L.verify("Изучаем Python", "Доусон М."))  # название совпало, автор — нет

    def test_catalog_books(self):
        cands = L.candidates(CTX)
        lib = dict(L.config(), min_main=2, min_extra=2)
        n = {b["id"]: i for i, b in enumerate(cands, 1)}
        out = ExtrasOut.model_validate({"main_ids": [n["01"], 99], "extra_ids": [str(n["02"])],
                                        "books_main": [{"title": "Изучаем Python", "author": "Лутц М."},
                                                       {"title": "Выдуманная книга об ИИ", "author": "Смирнов А. В."}]})
        main, extra, issues = catalog_books(CTX, out, cands, lib)
        urls = [b["url"] for b in main + extra]
        self.assertEqual(len(urls), len(set(urls)))
        self.assertTrue(all(b["status"] == "подтверждено" and b["source"] == "каталог РГБ" and b["ref"] for b in main + extra))
        self.assertEqual(main[0]["how"], "выбрана моделью из каталога")
        self.assertIn("названа моделью, найдена в каталоге", [b["how"] for b in main])
        self.assertNotIn("Выдуманная книга об ИИ", [b["title"] for b in main + extra])
        self.assertIn("sources.dropped", [i.code for i in issues])
        self.assertEqual((len(main), len(extra)), (2, 2))
        self.assertNotIn("sources.books_short", [i.code for i in issues])
        _, _, issues = catalog_books(CTX, out, cands, dict(lib, min_main=4, min_extra=3))   # в каталоге всего 4 свежих
        self.assertIn("sources.books_short", [i.code for i in issues])

    def test_offline_raises(self):
        self.p.stop()
        try:
            with self.assertRaises(L.LibraryUnavailable):
                L.search("python новая строка")
        finally:
            self.p.start()


if __name__ == "__main__":
    unittest.main()
