"""Только сервисы, доступные в России (кейс, Q2.5), и возрастные ограничения для школьников."""
import unittest

from app.services_check import check_services


class TestServices(unittest.TestCase):
    def test_blocked_service_removed_and_reported(self):
        c = {"modules": [{"topics": [{"id": "1.1", "lecture": ["Генерация плана урока в ChatGPT"], "seminar": None}]}],
             "assessments": [], "extras": {"software": ["ChatGPT", "GigaChat", "Midjourney v6"], "final": {}}}
        iss = check_services(c, "учителя школ", "ПК")
        self.assertEqual(c["extras"]["software"], ["GigaChat"])
        codes = [i.code for i in iss]
        self.assertGreaterEqual(codes.count("content.service_unavailable"), 3)   # 2 из ПО + упоминание в лекции
        self.assertTrue(any("1.1" in i.where for i in iss))
        self.assertNotIn("content.service_age", codes)                              # учителя — взрослые

    def test_school_age_warning(self):
        c = {"modules": [{"topics": [{"id": "2.1", "lecture": ["Рисуем в Шедевруме"]}]}], "assessments": [],
             "extras": {"software": []}}
        iss = check_services(c, "ученики 10–11 классов", "ОРП")
        self.assertEqual([i.code for i in iss], ["content.service_age"])

    def test_clean_text_no_issues(self):
        c = {"modules": [{"topics": [{"id": "1.1", "lecture": ["Списки и словари в Python"]}]}], "assessments": [],
             "extras": {"software": ["Python 3.13", "VS Code"]}}
        self.assertEqual(check_services(c, "аналитики банка", "ПК"), [])


if __name__ == "__main__":
    unittest.main()
