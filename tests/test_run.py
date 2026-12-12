"""Единая точка входа (app.run) и выгрузка .docx по шаблону АЦР — на подставной модели и подставной базе (без шлюза и kb.sqlite)."""
import json
import tempfile
import unittest
from pathlib import Path

import app.pipeline as P
import app.request_llm as R
from app.kb import KB
from tests.test_pipeline import QUERIES, FakeGW


class FakeKB:
    def __init__(self, *a, **k):
        pass

    def search(self, q, gateway=None, k=10):
        return [{"score": 1, "ps_code": "06.026", "ps_name": "Системный администратор ИКС", "tf_code": "A/01.4",
                 "tf_name": "Администрирование Linux серверов", "level": 4, "chunk_id": "c1"},
                {"score": .9, "ps_code": "06.026", "ps_name": "Системный администратор ИКС", "tf_code": "B/02.5",
                 "tf_name": "Мониторинг и устранение инцидентов", "level": 5, "chunk_id": "c2"}]

    ps_ranking = staticmethod(KB.ps_ranking)

    def tf_details(self, cid):
        return {"otf_name": "Администрирование ИКС", "order_number": "680н", "order_date": "29.09.2020",
                "action": ["Мониторинг работы серверов и устранение инцидентов"], "skill": [], "knowledge": []}


class TestRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        R.CACHE = Path(self.tmp.name) / "c.json"
        self._kb, P.KB = P.KB, FakeKB
        self.out = Path(self.tmp.name) / "out"

    def tearDown(self):
        P.KB = self._kb
        self.tmp.cleanup()

    def _run(self, qid, **kw):
        from app.run import run
        return run(QUERIES[qid]["request"], gateway=FakeGW(), out_dir=self.out, **kw)

    def test_q5_docx_matches_plan(self):
        from app.export_docx import docx_text
        r = self._run("Q5")
        self.assertEqual(r["stage"], "frame")
        self.assertEqual(r["hours_total"], 256)
        d = self.out / r["id"]
        self.assertTrue((d / "program.docx").exists() and (d / "program.json").exists())
        txt = docx_text(d / "program.docx")
        self.assertIn("ПОВЫШЕНИЯ КВАЛИФИКАЦИИ В ФОРМЕ СТАЖИРОВКИ", txt)
        self.assertIn("Приказом № ____-ОБР от «___» __________ 20__ г.", txt)        # реквизиты пустые
        self.assertIn("Итого (час.) | 256 | 0 | 0 | 0 | 254", txt)                   # 254 СРС + 2 ИА, контактных 0
        self.assertIn("№ 266", txt)
        for bad in ("№ 499", "№ 816", "17-ОБР", "01.04.2015"):                        # ловушки образцов не переносятся
            self.assertNotIn(bad, txt)
        self.assertIn("Удостоверение о повышении квалификации", txt)
        comp = r["completeness"]
        self.assertIn("1.3", comp["filled"])
        self.assertIn("2.1", comp["filled"])
        self.assertTrue(all(p["step"] for p in comp["pending"]))                      # незаполненное — с указанием шага
        self.assertIn("2.5.2", [p["id"] for p in comp["pending"]])

    def test_q1_orp_without_ps(self):
        from app.export_docx import docx_text
        r = self._run("Q1")
        txt = docx_text(self.out / r["id"] / "program.docx")
        self.assertIn("ОБЩЕРАЗВИВАЮЩАЯ ПРОГРАММА", txt)
        self.assertIn("№ 629", txt)
        self.assertNotIn("Профессиональный стандарт", txt)
        self.assertNotIn("№ 266", txt)
        self.assertEqual(r["tf_info"], [])
        self.assertIn("Итого часов | 16", txt)

    def test_q4_auto_assumptions_or_questions(self):
        r = self._run("Q4")                                                            # по умолчанию — сначала вопросы (Q4.1)
        self.assertEqual(r["stage"], "questions")
        self.assertTrue(0 < len(r["questions"]) <= 5)
        self.assertIn("Объём", r["answer_template"])
        self.assertFalse((self.out).exists() and any(self.out.iterdir()))           # программа не собиралась
        r = self._run("Q4", auto=True)                                                 # явный режим допущений
        self.assertEqual(r["stage"], "frame")
        self.assertTrue(any("Объём" in a for a in r["assumptions"]))
        self.assertEqual(r["hours_total"], 72)
        ans = QUERIES["Q4"]["clarification_answers"]
        r = self._run("Q4", answers=ans)                                               # с ответами методиста
        self.assertEqual(r["stage"], "frame")
        self.assertFalse(any("Объём" in a for a in r["assumptions"]))
        self.assertEqual(r["hours_total"], 72)
        saved = json.loads((self.out / r["id"] / "program.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["program"]["program_type"], "ПК")


class TestNorms(unittest.TestCase):
    def test_only_active(self):
        from app.norms import load, program_norms
        docs = load()
        self.assertFalse(docs["pr-499"]["active"])
        self.assertFalse(docs["pr-816"]["active"])
        self.assertTrue(docs["pp-1678"]["active"])
        pk = [d["id"] for d in program_norms("ПК", "очно-заочная с применением ДОТ")]
        self.assertEqual(pk[:3], ["273-FZ", "pr-266", "pp-1678"])
        self.assertIn("vk-1013", pk)
        self.assertNotIn("pp-1678", [d["id"] for d in program_norms("ПК", "очная")])
        self.assertEqual([d["id"] for d in program_norms("ОРП", "очная")], ["273-FZ", "pr-629", "ps-09-3242"])
        self.assertIn("21.04.2015", docs["vk-1013"]["citation"])


class TestReviewQ3(unittest.TestCase):
    """Разбор настоящего .docx Q3 (18.10, 05:40)."""

    def test_outcome_kind_from_text(self):
        from app.generate import outcome_kind
        self.assertEqual(outcome_kind("Знать синтаксис Python", "умение"), "знание")
        self.assertEqual(outcome_kind("Уметь строить графики", "знание"), "умение")
        self.assertEqual(outcome_kind("Владеть навыками SQL", "умение"), "навык")
        self.assertEqual(outcome_kind("Анализ данных", "навык"), "навык")

    def test_calendar_uses_requested_weeks(self):
        from app.hours import spread_cap
        from app.models import HourRules
        self.assertEqual(spread_cap(72, 8, HourRules(weeks=4), 5), 4)              # 72 ч на 4 недели — 4 ч/день, а не 8
        self.assertEqual(spread_cap(72, 8, HourRules(), 5), 8)                     # срока нет — профиль
        self.assertEqual(spread_cap(16, 2, HourRules(weeks=4, lesson_hours=2), 2), 2)  # явное занятие — не трогаем
        self.assertEqual(spread_cap(256, 4, HourRules(weeks=8, max_hours_per_day=4), 7), 4)


def _sample_docx(path):
    """Синтетическая программа ПК с ошибкой как в образце стажировки: итоговая строка не сходится с разделами."""
    import docx
    d = docx.Document()
    d.add_paragraph("ДОПОЛНИТЕЛЬНАЯ ПРОФЕССИОНАЛЬНАЯ ПРОГРАММА ПОВЫШЕНИЯ КВАЛИФИКАЦИИ")
    d.add_heading("1.1. Аннотация программы", level=2)
    d.add_paragraph("Разработана на основе приказа Минобрнауки России от 23.08.2017 № 816. Профессиональный стандарт 06.015.")
    d.add_heading("2.1. Учебный план", level=2)
    rows = [["№ п/п", "Наименование разделов", "Трудоёмкость, всего (час.)", "ЛК", "ПР", "ЛБ", "СРС (час.)", "Форма аттестации"],
            ["1", "Анализ требований", "46", "0", "0", "0", "46", "зачёт"],
            ["1.1", "Сбор требований", "20", "0", "10", "0", "10", ""],
            ["1.2", "Моделирование", "26", "0", "0", "0", "26", ""],
            ["", "Итоговая аттестация", "2", "", "", "", "", "защита"],
            ["", "Итого (час.)", "48", "0", "10", "0", "36", ""]]
    t = d.add_table(rows=0, cols=8)
    for r in rows:
        cells = t.add_row().cells
        for i, v in enumerate(r):
            cells[i].text = v
    d.save(str(path))


class TestAttachments(TestRun):
    def test_sample_checked_and_not_copied(self):
        from app.attachments import analyze_all
        from app.export_docx import docx_text
        from app.run import run
        sample = Path(self.tmp.name) / "образец.docx"
        _sample_docx(sample)
        ref = analyze_all([(sample, "образец.docx")])
        f = ref["files"][0]
        self.assertEqual(f["kind"], "программа ПК")
        codes = {i["code"] for i in f["issues"]}
        self.assertIn("plan.module_sum", codes)                                       # ПР 0 в разделе, 10 в темах
        self.assertIn("norm.repealed", codes)                                         # приказ № 816
        self.assertEqual(ref["ps_codes"], ["06.015"])
        self.assertEqual(ref["structure"]["modules"], ["1 Анализ требований"])
        r = run(QUERIES["Q5"]["request"], gateway=FakeGW(), out_dir=self.out, attachments=[(sample, "образец.docx")])
        self.assertEqual(r["stage"], "frame")
        txt = docx_text(self.out / r["id"] / "program.docx")
        sheet = txt.split("Лист проверки")[1]
        self.assertIn("образец.docx", sheet)
        self.assertIn("НЕ перенесены", sheet)
        self.assertNotIn("№ 816", txt.split("Лист проверки")[0])                       # в самой программе — только действующие

    def test_request_mentions_repealed_order(self):
        from app.run import run
        r = run(QUERIES["Q5"]["request"] + " Программа по приказу Минобрнауки № 499.", gateway=FakeGW(), out_dir=self.out)
        self.assertIn("norm.repealed", {i["code"] for i in r["request_issues"]})

    def test_formats(self):
        from app.attachments import extract_text
        p = Path(self.tmp.name) / "a.txt"
        p.write_text("Профессиональный стандарт «Педагог» 01.001", encoding="utf-8")
        self.assertIn("01.001", extract_text(p))
        with self.assertRaises(ValueError):
            extract_text(Path(self.tmp.name) / "a.xls")


class TestRulesGeneral(unittest.TestCase):
    """Правила разбора — общие, не под формулировки открытых запросов."""

    def test_practice_share_forms(self):
        from app.parse_rules import extract
        for text, v in (("Практики не меньше половины часов.", 0.5), ("практических занятий не менее 60% часов", 0.6),
                        ("Практика — не менее двух третей объёма.", 2 / 3), ("практики минимум 70 процентов", 0.7)):
            self.assertAlmostEqual(extract(text).hour_rules.practice_min_share, v, msg=text)

    def test_entry_and_form(self):
        from app.parse_rules import extract
        self.assertEqual(extract("для аналитиков, которые сейчас работают в 1С и Excel.").entry_level, "работают в 1С и Excel")
        self.assertEqual(extract("стажировка, аудиторные занятия не предусмотрены").form, "стажировка (без аудиторных занятий)")
        self.assertEqual(extract("стажировка в компании").form, "стажировка")
        self.assertEqual(extract("не более 6 академических часов в день").hour_rules.max_hours_per_day, 6)


if __name__ == "__main__":
    unittest.main()
