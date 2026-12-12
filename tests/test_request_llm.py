"""Шаг 2: модель предлагает — код проверяет. Подставная модель, шлюз не нужен."""
import json
import tempfile
import unittest
from pathlib import Path

import app.request_llm as R
from app.models import ProgramType

ROOT = Path(__file__).resolve().parent.parent
QUERIES = {q["id"]: q for q in json.loads((ROOT / "tests" / "fixtures" / "requests.json").read_text(encoding="utf-8"))["queries"]}


class FakeGW:
    def __init__(self, answer: dict):
        self.answer, self.calls = answer, 0

    def resolve(self, kind="chat"):
        return "fake-model"

    def json_call(self, schema, messages, model=None, max_tokens=0, step=""):
        self.calls += 1
        return schema.model_validate(self.answer)


class TestUnwrap(unittest.TestCase):
    """Формы ответов, которые реально присылал GigaChat (зонд 18.10)."""

    def test_schema_echo_with_properties(self):
        from app.llm import unwrap_json
        raw = ('{"description": "Запрос на образовательную программу по кибербезопасности", "properties": '
               '{"program_type": "ПК", "title": null, "hours": null, "audience": "студенты колледжа", '
               '"direction": "кибербезопасность", "search_query": "специалист по защите информации", "key_topics": ["сети"]}}')
        m = R.LLMParse.model_validate(unwrap_json(raw, R.LLMParse))
        self.assertEqual(m.direction, "кибербезопасность")
        self.assertEqual(m.audience, "студенты колледжа")

    def test_fenced_and_text_around(self):
        from app.llm import unwrap_json
        raw = 'Вот ответ:\n```json\n  {   "direction": "DevOps", "search_query": "DevOps-инженер", "outputs": null }\n```'
        m = R.LLMParse.model_validate(unwrap_json(raw, R.LLMParse))
        self.assertEqual(m.search_query, "DevOps-инженер")

    def test_no_fields_is_error(self):
        from app.llm import unwrap_json
        with self.assertRaises(ValueError):
            unwrap_json('{"description": "только описание"}', R.LLMParse)


class TestLLMParse(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        R.CACHE = Path(self.tmp.name) / "parse_cache.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_q4_invented_values_are_rejected(self):
        """Q4 неполный: модель «придумала» 72 часа, очную форму и экзамен — код всё отбрасывает и задаёт вопросы."""
        gw = FakeGW({"program_type": "ПК", "hours": 72, "audience": "студенты колледжа", "entry_level": "начальный",
                     "form": "очная", "final_attestation": "экзамен", "direction": "кибербезопасность",
                     "search_query": "специалист по защите информации", "key_topics": ["сети", "атаки"],
                     "unrealistic_goal": "за месяц не подготовить специалиста"})
        p, extra = R.parse_request(QUERIES["Q4"]["request"], gateway=gw)
        self.assertIsNone(p.hours)
        self.assertIsNone(p.form)
        self.assertIsNone(p.final_attestation)
        self.assertIsNone(p.entry_level)
        self.assertIsNone(p.program_type)                       # шаблон решают правила, модель — только подсказка
        self.assertTrue(any("ПК" in c for c in extra["to_confirm"]))
        self.assertTrue({"program_type", "hours", "form", "final_attestation", "entry_level"} <= set(p.missing()))
        self.assertEqual(len([c for c in extra["checks"] if "отброшено" in c]), 4)
        self.assertTrue(extra["unrealistic_goal"])

    def test_rules_win_over_model_numbers(self):
        gw = FakeGW({"program_type": "ПК", "hours": 200, "direction": "DevOps", "search_query": "DevOps-инженер"})
        p, extra = R.parse_request(QUERIES["Q5"]["request"], gateway=gw)
        self.assertEqual(p.hours, 256)
        self.assertEqual(p.program_type, ProgramType.PK)
        self.assertTrue(any("оставлено значение из правил" in c for c in extra["checks"]))

    def test_search_text_and_cache(self):
        ans = {"direction": "DevOps", "search_query": "DevOps-инженер: администрирование Linux, CI/CD",
               "key_topics": ["Linux", "Docker"], "audience": "сотрудники ИТ-компаний региона"}
        gw = FakeGW(ans)
        text = QUERIES["Q5"]["request"]
        p, extra = R.parse_request(text, gateway=gw)
        p2, extra2 = R.parse_request(text, gateway=gw)
        self.assertEqual(gw.calls, 1)                           # второй раз — из кэша
        self.assertEqual(R.search_text(text, extra), "DevOps-инженер: администрирование Linux, CI/CD. Темы: Linux, Docker")
        self.assertEqual(p.audience, "сотрудники ИТ-компаний региона")

    def test_null_lists_from_model_are_accepted(self):
        """Реальный ответ GigaChat на Q4: outputs = null — не должно ломать разбор."""
        gw = FakeGW({"direction": "кибербезопасность", "search_query": "специалист по защите информации",
                     "key_topics": None, "outputs": None, "program_type": None})
        p, extra = R.parse_request(QUERIES["Q4"]["request"], gateway=gw)
        self.assertTrue(extra["llm"])
        self.assertEqual(extra["key_topics"], [])
        self.assertEqual(R.search_text("x", extra), "специалист по защите информации")

    def test_empty_search_query_is_built_from_direction(self):
        gw = FakeGW({"direction": "кибербезопасность", "profession": "специалист по защите информации",
                     "search_query": None, "key_topics": ["защита сетей", "анализ уязвимостей"]})
        p, extra = R.parse_request(QUERIES["Q4"]["request"], gateway=gw)
        self.assertEqual(R.search_text(QUERIES["Q4"]["request"], extra),
                         "специалист по защите информации: кибербезопасность. Темы: защита сетей, анализ уязвимостей")

    def test_empty_answer_is_refusal_and_not_cached(self):
        """Реальный ответ GigaChat на Q4: всё пустое. Это отказ: повтор второй моделью, без кэша, откат на правила."""
        class TwoModels(FakeGW):
            def resolve(self, kind="chat"):
                return "chat-model" if kind == "chat" else "reason-model"
        gw = TwoModels({"direction": None, "search_query": None, "key_topics": None, "outputs": None})
        p, extra = R.parse_request(QUERIES["Q4"]["request"], gateway=gw)
        self.assertEqual(gw.calls, 2)                           # основная + рассуждающая
        self.assertTrue(extra.get("refused"))
        self.assertFalse(R.CACHE.exists())
        p, extra = R.parse_request(QUERIES["Q4"]["request"], gateway=gw)
        self.assertEqual(gw.calls, 4)                           # пустое не закэшировано — спрашиваем снова

    def test_gateway_down_falls_back_to_rules(self):
        class Down(FakeGW):
            def json_call(self, *a, **k):
                raise RuntimeError("шлюз недоступен")
        p, extra = R.parse_request(QUERIES["Q1"]["request"], gateway=Down({}))
        self.assertFalse(extra["llm"])
        self.assertEqual(p.hours, 16)
        self.assertEqual(R.search_text("исходный текст", extra), "исходный текст")


if __name__ == "__main__":
    unittest.main()
