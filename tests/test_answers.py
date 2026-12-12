"""Ответы методиста на уточняющие вопросы попадают в программу без подписи поля («Входной уровень: …»)."""
import unittest

from app.parse_rules import extract
from app.pipeline import full_text


class TestAnswers(unittest.TestCase):
    def test_answer_values_without_labels(self):
        t = full_text("Нужен курс по Docker для наших разработчиков.",
                      {"Входной уровень": "пишут на Python, с контейнерами не работали",
                       "Итоговая аттестация": "защита проекта", "Слушатели": "бэкенд-разработчики"})
        p = extract(t)
        self.assertEqual(p.entry_level, "пишут на Python, с контейнерами не работали")
        self.assertEqual(p.final_attestation, "защита проекта")
        self.assertEqual(p.audience, "бэкенд-разработчики")
        self.assertEqual(p.source["entry_level"], "ответ методиста")


class TestRolePs(unittest.TestCase):
    """Профессия слушателей → профстандарт раздела 01 (прогон 18.10, Q2: учителям поиск давал 06.015)."""

    def test_roles(self):
        from app.pipeline import role_ps
        self.assertEqual(role_ps("учителя школ Ингушетии"), ["01.001"])
        self.assertEqual(role_ps("учителя информатики 7–11 классов"), ["01.001"])
        self.assertEqual(role_ps("преподаватели колледжа и мастера производственного обучения"), ["01.015"])
        self.assertEqual(role_ps("педагоги дополнительного образования"), ["01.003"])
        self.assertEqual(role_ps("школьные психологи"), ["01.002"])
        self.assertEqual(role_ps("аналитики банка"), [])
        self.assertEqual(role_ps(None), [])


if __name__ == "__main__":
    unittest.main()
