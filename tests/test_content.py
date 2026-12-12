import uuid
"""Содержание комплекта (app/content.py), kit.docx и GIFT — на подставной модели, подставном поиске и подставной базе."""
import tempfile
import unittest
from pathlib import Path

import app.pipeline as P
import app.request_llm as R
import app.search as S
from app.slides import DeckOut, slide_targets
from app.content import (ExtraQuestionsOut, ExtrasOut, LecturesOut, ModuleContentOut, QuestionOut, VerifyOut,
                         check_question, requested_test_size, resolve_answer, select_final_test)
from tests.test_pipeline import QUERIES, FakeGW
from tests.test_run import FakeKB


def q(text, ans, ro):
    return {"text": text, "options": ["А) один", "Б) два", "В) три", "Г) четыре"], "answer": ans, "outcome_id": ro}


class ContentGW(FakeGW):
    def json_call(self, schema, messages, model=None, max_tokens=0, step=""):
        self.calls.append(step)
        if schema is ModuleContentOut:
            return ModuleContentOut.model_validate({"topics": [
                {"topic_id": "", "lecture": ["Понятие", "Пример", "Практика"],
                 "seminar": {"title": "Разбор", "text": "Сделайте X по данным Y", "criteria": ["верно", "полно", "в срок"],
                             "outcome_ids": ["РО1"]},
                 "questions": [q(f"Сколько? {uuid.uuid4().hex}", "Б", "РО-1"), q("Плохой ключ?", "Д", "РО-1")], "source_ids": ["1", "9"]}
                for _ in range(3)]})
        if schema is ExtrasOut:
            return ExtrasOut.model_validate({"books_main": [{"title": "Linux. Командная строка", "author": "Шоттс У."},
                                                            {"title": "Linux. Руководство администратора", "author": "Немет Э."}],
                                             "books_extra": [{"title": "Выдуманная книга", "author": "Никто"}],
                                             "software": ["Python", "Docker"], "final_requirements": ["отчёт"],
                                             "final_example": "Защитить отчёт", "final_procedure": "доклад 10 минут",
                                             "final_criteria": [{"name": "полнота", "points": 60}, {"name": "защита", "points": 40}]})
        if schema is VerifyOut:                       # рецензент: один вопрос и одно задание с ошибкой
            import re
            ids = re.findall(r"^(В-\d+|З-\d+) ", messages[-1]["content"], re.M)
            q_id = next((i for i in ids if i.startswith("В")), None)
            t_id = next((i for i in ids if i.startswith("З")), None)
            return VerifyOut.model_validate({"problems": [p for p in (
                {"id": q_id, "problem": "два верных ответа"} if q_id else None,
                {"id": t_id, "problem": "неверная граница возраста"} if t_id else None) if p]})
        if schema is DeckOut:
            return DeckOut.model_validate({"slides": [{"title": "Что такое переменная", "bullets": ["Имя и значение", "x = 5"],
                                                       "code": "x = 5\nprint(x)", "notes": "покажите в IDLE"},
                                                      {"title": "Типы", "bullets": ["int", "str"] * 5}]})
        if schema is LecturesOut:
            return LecturesOut.model_validate({"topics": [{"topic_id": "", "lecture": ["пункт 1", "пункт 2"]}] * 5})
        if schema is ExtraQuestionsOut:
            return ExtraQuestionsOut.model_validate({"questions": [q(f"Доп {r}", "А", r) for r in ("РО-1", "РО-2", "РО-3")
                                                                   for _ in range(2)]})
        return super().json_call(schema, messages, model, max_tokens, step)


class TestRules(unittest.TestCase):
    def test_bad_patterns(self):
        bad = [q("Какой оператор?", "Г", "РО-1") | {"options": ["==", "=", "!=", "all of the above"]},
               q("Что вернёт функция из примера выше?", "Б", "РО-1"),
               q("Как ответит ваш бот на «пока»?", "Б", "РО-1")]
        for b in bad:
            item, err = check_question(QuestionOut.model_validate(b), {"РО-1"}, None)
            self.assertIsNone(item, b["text"])

    def test_requested_test_size(self):
        self.assertEqual(requested_test_size(QUERIES["Q1"]["request"]), 10)
        self.assertEqual(requested_test_size("итоговый тест из 20 вопросов"), 20)
        self.assertIsNone(requested_test_size(QUERIES["Q3"]["request"]))

    def test_select_final_test(self):
        tests = [{"id": f"В-{i}", "outcomes": [f"РО-{1 + i % 3}"]} for i in range(12)]
        sel = select_final_test(tests, ["РО-1", "РО-2", "РО-3"], 10)
        self.assertEqual(len(sel), 10)
        self.assertEqual({x["outcomes"][0] for x in sel}, {"РО-1", "РО-2", "РО-3"})


class TestAnswers(unittest.TestCase):
    def test_resolve(self):
        opts = ["А) один", "Б) два", "В) три", "Г) четыре"]
        for a, i in (("Б", 1), ("б)", 1), ("B", 1), ("2", 1), ("вариант 3", 2), ("четыре", 3), ("Г) четыре", 3)):
            self.assertEqual(resolve_answer(a, opts), i, a)
        self.assertIsNone(resolve_answer("Д", opts))
        self.assertIsNone(resolve_answer("пять", opts))

    def test_check_question(self):
        item, err = check_question(QuestionOut.model_validate(q("Сколько?", "Б", "РО1")), {"РО-1"}, None)
        self.assertEqual((item["answer"], item["outcome"], item["options"][0]), ("Б) два", "РО-1", "один"))
        item, err = check_question(QuestionOut.model_validate({"text": "x", "options": ["a", "b"], "answer": "a"}), {"РО-1"}, "РО-1")
        self.assertIsNone(item)


class TestContent(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        self.resolver_patch = patch("app.source_resolver.resolve", side_effect=lambda text, domains: S.search(text, domains))
        self.resolver_patch.start()
        self.tmp = tempfile.TemporaryDirectory()
        R.CACHE = Path(self.tmp.name) / "c.json"
        self._kb, P.KB = P.KB, FakeKB
        self._s, self._v = S.search, S.verify_book
        S.search = lambda text, domains=None, cfg=None, post=None: {"query": text, "cached": False, "rub": 0.49, "results": [
            {"url": "https://docs.docker.com/get-started/", "domain": "docs.docker.com", "title": "Get started",
             "headline": "", "passages": ["Docker is an open platform"]}]}
        S.verify_book = lambda title, author="", cfg=None, post=None: (
            {"status": "подтверждено", "url": "https://search.rsl.ru/ru/record/1"} if "Linux" in title
            else {"status": "не подтверждено", "url": None})

    def tearDown(self):
        self.resolver_patch.stop()
        P.KB, S.search, S.verify_book = self._kb, self._s, self._v
        self.tmp.cleanup()

    def test_q5_full_kit(self):
        from app.export_docx import docx_text
        from app.run import run
        out = Path(self.tmp.name) / "out"
        r = run(QUERIES["Q5"]["request"], gateway=ContentGW(), out_dir=out, content=True)
        c = r["content"]
        codes = {i["code"] for i in c["issues"]}
        self.assertIn("content.question_dropped", codes)                       # ключ «Д» при 4 вариантах отброшен
        self.assertIn("sources.dropped", codes)                                # подтверждённых ≥ 2 — выдуманная не включена
        self.assertNotIn("coverage.assessment", codes)                         # каждый РО ≥ 2 оценочных средства
        self.assertIn("content.question_rejected", codes)                       # рецензент отклонил вопрос
        self.assertIn("content.task_review", codes)                             # и сделал замечание по заданию
        rejected = {i["where"] for i in c["issues"] if i["code"] == "content.question_rejected"}
        self.assertFalse(rejected & {a["id"] for a in c["assessments"]})        # отклонённого вопроса в банке нет
        for o in r["program"]["outcomes"]:
            self.assertGreaterEqual(sum(1 for a in c["assessments"] if o["id"] in a["outcomes"]), 2, o["id"])
        self.assertTrue(all(t["sources"] == ["https://docs.docker.com/get-started/"] for m in c["modules"] for t in m["topics"]))
        d = out / r["id"]
        for f in ("program.docx", "kit.docx", "tests.gift", "program.json"):
            self.assertTrue((d / f).exists(), f)
        txt = docx_text(d / "program.docx")
        self.assertIn("[подтверждено: https://search.rsl.ru/ru/record/1]", txt)
        self.assertNotIn("Выдуманная книга", txt.split("Лист проверки")[0])      # в программе её нет, только в отчёте
        self.assertEqual(txt.split("Лист проверки")[0].count("Шоттс"), 1)        # одна книга — одна запись
        self.assertIn("https://docs.docker.com/get-started/", txt)
        self.assertIn("Итого | 100", txt)
        self.assertNotIn("2.5.2", [p["id"] for p in r["completeness"]["pending"]])
        self.assertEqual(r["completeness"]["pending"], [])                     # все разделы шаблона заполнены
        gift = (d / "tests.gift").read_text(encoding="utf-8")
        self.assertIn("$CATEGORY:", gift)
        self.assertIn("=два", gift)
        self.assertEqual(gift.count("{"), sum(1 for a in c["assessments"] if a["kind"] == "тест"))
        kit = docx_text(d / "kit.docx")
        self.assertIn("Ключ: Б) два", kit)
        self.assertIn("План лекции", kit)

    def test_no_search_still_works(self):
        from app.run import run
        def boom(*a, **k):
            raise S.SearchUnavailable("нет ключа")
        S.search = boom
        S.verify_book = boom
        r = run(QUERIES["Q1"]["request"], gateway=ContentGW(), out_dir=Path(self.tmp.name) / "o2", content=True)
        c = r["content"]
        self.assertTrue(c["search_notes"])
        self.assertEqual(c["internet"], [])
        self.assertTrue(all(b["status"] == "не подтверждено" for b in c["extras"]["books_main"]))
        self.assertEqual(c["final_test_requested"], 10)                        # «итоговый тест на 10 вопросов» (Q1.6)
        self.assertEqual(len(c["final_test"]), 10)
        d = Path(self.tmp.name) / "o2" / r["id"]
        gift = (d / "tests.gift").read_text(encoding="utf-8")
        self.assertEqual(gift.split("Итоговый тест")[1].count("{"), 10)
        from app.export_docx import docx_text
        self.assertIn("Итоговый тест (10 вопросов)", docx_text(d / "kit.docx"))


class TestSlides(TestContent):
    def test_targets_from_request(self):
        prog = {"modules": [{"id": "1", "title": "Основы Python", "topics": [{"id": "1.1", "title": "Введение"}, {"id": "1.2", "title": "Циклы"}]},
                            {"id": "2", "title": "Работа с данными в pandas", "topics": [{"id": "2.1", "title": "DataFrame"}]}]}
        cal = [{"items": ["1.1 ЛК 1 ч", "1.1 ПР 1 ч"]}, {"items": ["1.2 ПР 2 ч"]}, {"items": ["2.1 ПР 2 ч"]}]
        d, why = slide_targets("Нужны тест и слайды для первых двух занятий.", prog, cal)
        self.assertEqual([x["topics"] for x in d], [["1.1"], ["1.2"]])
        d, why = slide_targets("Слайды нужны для модуля про pandas.", prog, cal)
        self.assertEqual(d[0]["topics"], ["2.1"])
        d, why = slide_targets("Сделайте слайды для занятий 2 и 3.", prog, cal)
        self.assertEqual([x["topics"] for x in d], [["1.2"], ["2.1"]])
        d, why = slide_targets("Программа без слов о презентациях", prog, cal)
        self.assertEqual(d[0]["topics"], ["1.1", "1.2"])

    def test_q1_pptx(self):
        from pptx import Presentation
        from app.run import run
        out = Path(self.tmp.name) / "s"
        r = run(QUERIES["Q1"]["request"], gateway=ContentGW(), out_dir=out, content=True)
        self.assertIn("slides", r["files"])
        sl = r["slides"]
        self.assertEqual([d["title"] for d in sl["decks"]], ["Занятие 1", "Занятие 2"])      # Q1.7: слайды для занятий 1 и 2
        prs = Presentation(str(out / r["id"] / "slides.pptx"))
        texts = [" ".join(sh.text_frame.text for sh in s.shapes if sh.has_text_frame) for s in prs.slides]
        self.assertEqual(len(texts), sl["slides_total"])
        self.assertTrue(any("Источники" in t for t in texts))
        self.assertTrue(all(t.count("•") <= 5 for t in texts))                                  # ≤ 5 тезисов на слайде


if __name__ == "__main__":
    unittest.main()
