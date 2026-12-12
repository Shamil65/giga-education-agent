"""Актуализация старой программы: устаревшие версии инструментов в образце находятся по справочнику endoflife."""
import unittest
from unittest.mock import patch

from app.actualize import outdated_tools


EOL_FIXTURE = {
    "postgresql": [
        {"cycle": "9.6", "status": "не поддерживается", "eol": "2021-11-11"},
        {"cycle": "17", "status": "поддерживается", "eol": ""},
    ],
    "python": [{"cycle": "2.7", "status": "не поддерживается", "eol": "2020-01-01"}],
    "ubuntu": [{"cycle": "18.04", "status": "не поддерживается", "eol": "2023-05-31"}],
    "django": [{"cycle": "2.2", "status": "не поддерживается", "eol": "2022-04-11"}],
}


@patch("app.actualize.eol_table", return_value=EOL_FIXTURE)
class TestActualize(unittest.TestCase):
    def test_outdated_found(self, _table):
        msgs = [i.message for i in outdated_tools("Лабораторные на PostgreSQL 9.6 и Python 2.7, ОС Ubuntu 18.04", "образец")]
        self.assertEqual(len(msgs), 3)
        self.assertTrue(any("PostgreSQL 9.6" in m and "актуальная ветка" in m for m in msgs))

    def test_supported_versions_silent(self, _table):
        self.assertEqual(outdated_tools("Python 3.13, PostgreSQL 17, Kubernetes 1.34"), [])

    def test_no_versions_silent(self, _table):
        self.assertEqual(outdated_tools("Основы Python и SQL, работа в Docker"), [])


if __name__ == "__main__":
    unittest.main()
