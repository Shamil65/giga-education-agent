"""Замечания по ручному прогону 19.10 (ИБ для сотрудников банка): язык-дубли интернет-ресурсов, уровень ТФ для
слушателей без опыта, добор литературы только по теме программы."""
import unittest
from types import SimpleNamespace as N

from app.content import ExtrasOut, catalog_books, internet_list
from app.pipeline import tf_level_issues


class OutputQuality(unittest.TestCase):
    def test_same_page_in_english_listed_once(self):
        ru = "https://fstec.ru/dokumenty/ukaz-646"
        en = "https://fstec.ru/en/dokumenty/ukaz-646"
        mods = [{"materials": [{"url": en, "title": "Ukaz - FSTEC"}, {"url": ru, "title": "Указ - ФСТЭК"}],
                 "topics": [{"sources": [en, ru]}]}]
        self.assertEqual([x["url"] for x in internet_list(mods)], [ru])

    def test_tf_level_warning_for_beginners(self):
        self.assertEqual(tf_level_issues([N(tf_codes=["06.053 B/01.7"])], "без опыта в ИТ", "сотрудники банка")[0].code, "frame.tf_level")
        self.assertEqual(tf_level_issues([N(tf_codes=["06.001 A/01.3"])], "без опыта", ""), [])      # уровень 3 — ок
        self.assertEqual(tf_level_issues([N(tf_codes=["06.053 B/01.7"])], "опыт администрирования 3 года", ""), [])

    def test_code_fill_only_on_topic(self):
        cands = [{"id": "1", "title": "Защита от фишинга для сотрудников", "subtitle": "", "author": "", "publisher": "x",
                  "year": "2024", "url": "u1", "ref": "r1"},
                 {"id": "2", "title": "Искусственный интеллект и нейросетевые системы", "subtitle": "", "author": "",
                  "publisher": "x", "year": "2026", "url": "u2", "ref": "r2"}]
        ctx = {"title": "Информационная безопасность: защита от фишинга", "direction": "информационная безопасность", "modules": []}
        main, extra, _ = catalog_books(ctx, ExtrasOut(), cands, {"min_main": 2, "min_extra": 1})
        self.assertEqual([b["url"] for b in main + extra], ["u1"])


class ReviewSeverity(unittest.TestCase):
    def test_minor_remarks_keep_question(self):
        from app.content import VerifyOut, verify_items

        class GW:
            def resolve(self, kind):
                return "reason-model"

            def json_call(self, schema, msgs, **k):
                return VerifyOut.model_validate({"problems": [
                    {"id": "В-1", "problem": "Ключ неверный: правильный ответ Б", "severity": "критично"},
                    {"id": "В-2", "problem": "Ключ верный, но термин «веб-фишинг» не стандартный"},
                    {"id": "В-3", "problem": "Ключ верный, но вариант Г также может быть верным"},
                    {"id": "В-4", "problem": "лучше уточнить формулировку", "severity": "замечание"}]})
        items = [{"id": f"В-{i}", "kind": "тест", "text": "q", "answer": "А"} for i in range(1, 5)]
        bad, issues = verify_items({"gw": GW(), "audience": "x", "title": "y", "requirements": ""}, items)
        self.assertEqual(bad, {"В-1", "В-3"})                 # неверный ключ и второй верный вариант — убрать
        self.assertEqual(sorted(i.where for i in issues if i.code == "content.question_note"), ["В-2", "В-4"])


class RefillRejected(unittest.TestCase):
    def test_topics_short_and_refill(self):
        from app.content import TopicQuestionsOut, refill_topics, topics_short
        prog = {"modules": [{"topics": [{"id": "1.1", "title": "Фишинг", "outcomes": ["РО-1"]},
                                        {"id": "1.2", "title": "Пароли", "outcomes": ["РО-2"]}]}]}
        tests = [{"kind": "тест", "topic": "1.1"}, {"kind": "тест", "topic": "1.1"}, {"kind": "тест", "topic": "1.2"}]
        short = topics_short(prog, tests)
        self.assertEqual([(t["id"], k) for t, k in short], [("1.2", 1)])
        seen = {}

        class GW:
            def json_call(self, schema, msgs, **k):
                seen["prompt"] = msgs[-1]["content"]
                q = {"text": "Какой пароль надёжнее?", "options": ["123456", "qwerty", "Gx7#pL2!vQ", "password"], "answer": "В"}
                return TopicQuestionsOut.model_validate({"questions": [dict(q, topic_id="1.2", outcome_id="РО-2"),
                                                                       dict(q, topic_id="1.2"),           # сверх нужного — не берём
                                                                       dict(q, topic_id="9.9")]})          # чужая тема
        ctx = {"gw": GW(), "outcomes": [{"id": "РО-1", "text": "a"}, {"id": "РО-2", "text": "b"}], "audience": "x", "requirements": ""}
        added, _ = refill_topics(ctx, short, ["Ключ неверный: правильный ответ Б"])
        self.assertEqual([(a["topic"], a["outcome"]) for a in added], [("1.2", "РО-2")])
        self.assertIn("не повторяй этих ошибок", seen["prompt"])


if __name__ == "__main__":
    unittest.main()
