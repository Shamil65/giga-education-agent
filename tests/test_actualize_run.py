"""Прогон 19.10, тест 7 «актуализация программы Python 2019»: что нашли и исправили по общим правилам."""
import unittest

from app.generate import trim_graph
from app.models import GraphEdge, GraphNode, KnowledgeGraph


class TestEntryLevel(unittest.TestCase):
    def test_level_from_audience_phrase(self):
        from app.request_llm import level_from_text
        self.assertEqual(level_from_text("72 часа, для специалистов с опытом программирования, итог — защита"),
                         "с опытом программирования")
        self.assertEqual(level_from_text("для выпускников без опыта работы"), "без опыта работы")
        self.assertIsNone(level_from_text("72 часа, очно, экзамен"))

    def test_rules_parse_keeps_level(self):
        from app.request_llm import parse_request
        p, _ = parse_request("Программа ПК «Веб» 72 часа для специалистов с опытом программирования", use_llm=False)
        self.assertEqual(p.entry_level, "с опытом программирования")


class TestTrimGraph(unittest.TestCase):
    def graph(self, n):
        nodes = [GraphNode(id=f"n{i}", label=f"Понятие {i}", weight=1.0 + (i % 3)) for i in range(n)]
        nodes.append(GraphNode(id="final", label="Итоговый проект", weight=1.0))
        edges = [GraphEdge(src=f"n{i}", dst=f"n{i - 1}") for i in range(1, 5)] + [GraphEdge(src="final", dst="n4")]
        return KnowledgeGraph(topic="t", nodes=nodes, edges=edges)

    def test_trim_to_limit_keeps_final_and_key(self):
        g = self.graph(30)
        g.nodes[20].label = "Docker Compose"
        iss = trim_graph(g, 18, ["Docker Compose"])
        self.assertEqual(len(g.nodes), 18)
        labels = {n.label for n in g.nodes}
        self.assertIn("Итоговый проект", labels)
        self.assertIn("Docker Compose", labels)
        self.assertEqual(iss[0].code, "graph.trimmed")
        ids = {n.id for n in g.nodes}
        self.assertTrue(all(e.src in ids and e.dst in ids for e in g.edges))

    def test_small_graph_untouched(self):
        g = self.graph(5)
        self.assertEqual(trim_graph(g, 18, []), [])


class TestStructure(unittest.TestCase):
    def test_keep_structure_detected(self):
        from app.pipeline import structure_brief
        hints = {"structure": {"modules": ["1 Основы", "2 Django 2.2"], "topics": ["1.1 HTTP"]}}
        b = structure_brief("Актуализируйте прилагаемую программу. Структуру сохраните", hints)
        self.assertTrue(b["keep_structure"])
        self.assertEqual(b["sample_topics"], ["1.1 HTTP"])
        self.assertFalse(structure_brief("На основе образца сделайте новую программу", hints)["keep_structure"])
        self.assertFalse(structure_brief("Актуализируйте", {})["keep_structure"])


class TestReferenceServices(unittest.TestCase):
    def test_blocked_services_in_sample(self):
        from app.services_check import check_reference
        msgs = " ".join(i.message for i in check_reference("Используем ChatGPT и GitHub Copilot, деплой на Heroku", "образец"))
        self.assertIn("ChatGPT", msgs)
        self.assertIn("Copilot", msgs)
        self.assertIn("Heroku", msgs)
        self.assertEqual(check_reference("Используем GigaChat", "образец"), [])

    def test_flask_1(self):
        from app.actualize import outdated_tools
        self.assertTrue(any("Flask 1.0" in i.message for i in outdated_tools("Микрофреймворк Flask 1.0 и REST API")))
        self.assertFalse(any("Flask" in i.message for i in outdated_tools("Flask 3.1")))

    def test_outdated_doc_url(self):
        from app.actualize import outdated_url
        from unittest.mock import patch
        from tests.test_actualize import EOL_FIXTURE

        with patch("app.actualize.eol_table", return_value=EOL_FIXTURE):
            self.assertTrue(outdated_url("https://docs.djangoproject.com/en/2.2/howto/legacy-databases/"))
        self.assertFalse(outdated_url("https://docs.djangoproject.com/en/5.2/topics/auth/"))
        self.assertFalse(outdated_url("https://fastapi.tiangolo.com/tutorial/"))


class TestDuplicates(unittest.TestCase):
    def q(self, i, text, ans, topic):
        return {"id": f"В-{i}", "kind": "тест", "text": text + "\nА) GET\nБ) POST", "answer": ans, "topic": topic}

    def test_same_question_other_topic_removed(self):
        from app.content import dedupe_questions
        a = [self.q(1, "Какой HTTP-метод обычно используется для получения списка ресурсов в REST API?", "А) GET", "2.4"),
             self.q(2, "Какой HTTP-метод обычно используется для получения списка ресурсов в REST API?", "А) GET", "3.7"),
             self.q(3, "Какой HTTP-метод используется для создания нового ресурса?", "Б) POST", "3.3"),
             {"id": "З-4", "kind": "задание", "text": "x"}]
        kept, iss = dedupe_questions(a)
        self.assertEqual([x["id"] for x in kept], ["В-1", "В-3", "З-4"])
        self.assertEqual(iss[0].code, "content.question_duplicate")

    def test_review_none_severity(self):
        from app.content import VerifyOut
        v = VerifyOut.model_validate({"problems": [{"id": "В-1", "problem": "x", "severity": None}]})
        self.assertEqual(v.problems[0].severity, "")


class TestAmbiguousKey(unittest.TestCase):
    def test_ambiguous_note_rejects_question(self):
        from app import content as C

        class GW:
            def resolve(self, kind):
                return None

            def json_call(self, schema, msgs, model=None, max_tokens=0, step=""):
                return C.VerifyOut.model_validate({"problems": [
                    {"id": "В-1", "severity": "замечание", "problem": "Формулировка ответа неоднозначна: выводятся только чётные"},
                    {"id": "В-2", "severity": "замечание", "problem": "лучше сказать «выводит» вместо «печатает»"}]})
        items = [{"id": f"В-{i}", "kind": "тест", "text": "q", "answer": "А) x"} for i in (1, 2)]
        bad, iss = C.verify_items({"gw": GW(), "audience": "a", "title": "t"}, items)
        self.assertEqual(bad, {"В-1"})


class TestDocsOwnSite(unittest.TestCase):
    def test_site_name_is_not_a_match(self):
        from app import docs_index
        index = {"sites": {"py": {"directions": ["python"], "title": "Документация Python"}},
                 "entries": [{"site": "py", "url": "https://docs.python.org/3/c-api/index.html", "title": "Python/C API reference manual"},
                             {"site": "py", "url": "https://docs.python.org/3/library/http.html", "title": "http — HTTP modules"}]}
        orig = docs_index.sites_for
        docs_index.sites_for = lambda text, idx: {"py"}
        try:
            got = docs_index.find("Введение в веб-разработку на Python и API", "python", index=index, glossary={}, semantic=False)
        finally:
            docs_index.sites_for = orig
        self.assertNotIn("https://docs.python.org/3/c-api/index.html", [e["url"] for e in got])


if __name__ == "__main__":
    unittest.main()
