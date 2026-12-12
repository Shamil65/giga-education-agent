"""Цепочка запрос → граф → каркас на подставной модели с типичными огрехами GigaChat. Нужна data/kb.sqlite."""
import json
import tempfile
import unittest
from pathlib import Path

import app.request_llm as R
from app.generate import FrameOut, GraphOut
from app.request_llm import LLMParse

ROOT = Path(__file__).resolve().parent.parent
QUERIES = {q["id"]: q for q in json.loads((ROOT / "tests" / "fixtures" / "requests.json").read_text(encoding="utf-8"))["queries"]}

GRAPH = {"nodes": [
    {"id": "linux_basics", "label": "Основы Linux", "requires": [], "weight": 2, "tf_codes": ["06.026 A/01.4"]},
    {"id": "shell", "label": "Командная строка и bash", "requires": ["linux_basics"], "weight": 2},
    {"id": "git", "label": "Git", "requires": ["shell"], "weight": 1},
    {"id": "docker", "label": "Контейнеры Docker", "requires": ["shell", "ci_cd"], "weight": 3,   # цикл docker ↔ ci_cd
     "tf_codes": ["99.999 Z/01.1"]},                                                              # выдуманный код
    {"id": "ci_cd", "label": "CI/CD", "requires": ["git", "docker"], "weight": 3},
    {"id": "monitoring", "label": "Мониторинг", "requires": ["docker", "ghost_node"], "weight": 2},  # ссылка в никуда
]}
FRAME = {"goal": "Подготовить DevOps-инженера начального уровня", "final_attestation_form": "Защита отчёта",
         "outcomes": [{"id": "РО-1", "kind": "умение", "text": "Уметь администрировать Linux", "tf_code": "06.026 A/01.4"},
                      {"id": "РО-2", "kind": "умение", "text": "Уметь настраивать CI/CD", "tf_code": None},
                      {"id": "РО-3", "kind": "знание", "text": "Знать мониторинг", "tf_code": "выдумка"}],
         "modules": [
             {"title": "Автоматизация", "topics": [
                 {"title": "CI/CD", "node_ids": ["ci_cd"], "outcome_ids": ["РО-2"], "weight": 3},
                 {"title": "Контейнеры", "node_ids": ["docker"], "outcome_ids": ["РО-2"], "weight": 3},
                 {"title": "Мониторинг", "node_ids": ["monitoring", "nonexistent"], "outcome_ids": ["РО-3"], "weight": 2}]},
             {"title": "Linux", "topics": [                        # модуль не по порядку — код переставит
                 {"title": "Основы Linux", "node_ids": ["linux_basics"], "outcome_ids": ["РО-1"], "weight": 2},
                 {"title": "Bash и Git", "node_ids": ["shell", "git"], "outcome_ids": ["РО-1"], "weight": 2}]}]}


class FakeGW:
    def __init__(self):
        self.calls = []

    def resolve(self, kind="chat"):
        return "fake"

    def embed(self, *a, **k):
        raise RuntimeError("нет шлюза эмбеддингов в тесте")

    def json_call(self, schema, messages, model=None, max_tokens=0, step=""):
        self.calls.append(step)
        if schema is LLMParse:
            return LLMParse(direction="DevOps", profession="DevOps-инженер",
                            search_query="системный администратор Linux, автоматизация развертывания",
                            key_topics=["Linux", "CI/CD"], audience="сотрудники ИТ-компаний")
        if schema is GraphOut:
            return GraphOut.model_validate(GRAPH)
        return FrameOut.model_validate(FRAME)


class TestMatchTF(unittest.TestCase):
    def test_formats(self):
        from app.generate import match_tf
        allowed = {"06.026 A/01.4", "06.026 B/02.5", "06.027 A/01.4"}
        self.assertEqual(match_tf("06.026 A/01.4", allowed), "06.026 A/01.4")
        self.assertEqual(match_tf("06.026, A/01.4 Выполнение работ", allowed), "06.026 A/01.4")
        self.assertEqual(match_tf("ТФ В/02.5", allowed), "06.026 B/02.5")          # кириллическая В, код ПС не указан
        self.assertIsNone(match_tf("A/01.4", allowed))                              # неоднозначно: два ПС
        self.assertIsNone(match_tf("06.999 Z/09.9", allowed))
        self.assertIsNone(match_tf("выдумка", allowed))


def _violations(mods, g):
    from app.graph import order_violations
    from app.models import ParsedRequest, Program, ProgramType
    prog = Program(request=ParsedRequest(), program_type=ProgramType.ORP, title="x", graph=g, modules=mods)
    return [i for i in order_violations(prog) if i.code == "graph.order"]


class TestOrder(unittest.TestCase):
    def test_modules_follow_graph_not_first_node(self):
        """Модуль 1 начинается с раннего узла, но содержит тему, требующую узел из модуля 2 → модули меняются местами."""
        from app.generate import frame_to_modules
        from app.models import GraphEdge, GraphNode, KnowledgeGraph, ProgramType
        g = KnowledgeGraph(topic="x", nodes=[GraphNode(id=i, label=i) for i in ("os", "net", "sec", "ids")],
                           edges=[GraphEdge(src="sec", dst="net"), GraphEdge(src="ids", dst="sec"), GraphEdge(src="net", dst="os")])
        out = FrameOut.model_validate({"modules": [
            {"title": "ОС и защита", "topics": [{"title": "ОС", "node_ids": ["os"]}, {"title": "Обнаружение атак", "node_ids": ["ids"]}]},
            {"title": "Сети", "topics": [{"title": "Сети", "node_ids": ["net"]}, {"title": "Безопасность сетей", "node_ids": ["sec"]}]}]})
        mods, outs, issues = frame_to_modules(out, g, set(), ProgramType.ORP)
        self.assertEqual([m.title for m in mods], ["ОС и защита", "Сети"])          # модульный цикл: ОС ← Сети ← Обнаружение
        # тема «Обнаружение атак» уходит после «Безопасности сетей», порядок по графу соблюдён во всей программе
        self.assertEqual([t.title for m in mods for t in m.topics], ["ОС", "Сети", "Безопасность сетей", "Обнаружение атак"])
        self.assertIn("frame.moved", {i.code for i in issues})
        self.assertEqual(_violations(mods, g), [])

    def test_simple_reorder(self):
        from app.generate import frame_to_modules
        from app.models import GraphEdge, GraphNode, KnowledgeGraph, ProgramType
        g = KnowledgeGraph(topic="x", nodes=[GraphNode(id=i, label=i) for i in ("a", "b", "c")],
                           edges=[GraphEdge(src="b", dst="a"), GraphEdge(src="c", dst="b")])
        out = FrameOut.model_validate({"modules": [
            {"title": "M2", "topics": [{"title": "C", "node_ids": ["c"]}]},
            {"title": "M1", "topics": [{"title": "B", "node_ids": ["b"]}, {"title": "A", "node_ids": ["a"]}]}]})
        mods, outs, issues = frame_to_modules(out, g, set(), ProgramType.ORP)
        self.assertEqual([m.title for m in mods], ["M1", "M2"])
        self.assertEqual([t.title for t in mods[0].topics], ["A", "B"])
        self.assertNotIn("frame.module_cycle", {i.code for i in issues})


class TestRealShapes(unittest.TestCase):
    """Формы ответов, которые реально присылал GigaChat (зонд 18.10, 04:20)."""

    def test_graph_with_names_instead_of_ids(self):
        from app.generate import normalize_graph
        out = GraphOut.model_validate({"nodes": [
            {"name": "Основы Python", "requires": []},
            {"name": "Переменные и типы", "requires": ["Основы Python"]},
            {"name": "Циклы", "requires": ["Переменные и типы", "Основы Python"]},
            {"name": "Основы кибербезопасности"}]})
        g, issues = normalize_graph(out, "Python", set())
        self.assertEqual([n.id for n in g.nodes], ["osnovy_python", "peremennye_i_tipy", "tsikly", "osnovy_kiberbezopasnosti"])
        self.assertEqual(len(g.edges), 3)
        self.assertNotIn("graph.unknown_ref", {i.code for i in issues})

    def test_frame_with_synonyms(self):
        out = FrameOut.model_validate({"goal": "x", "outcomes": [{"description": "Уметь писать циклы"}],
                                       "modules": [{"name": "Модуль 1", "themes": [{"name": "Циклы", "nodes": ["tsikly"]}]}]})
        self.assertEqual(out.modules[0].title, "Модуль 1")
        self.assertEqual(out.modules[0].topics[0].title, "Циклы")
        self.assertEqual(out.modules[0].topics[0].node_ids, ["tsikly"])
        self.assertEqual(out.outcomes[0].text, "Уметь писать циклы")


@unittest.skipUnless((ROOT / "data" / "kb.sqlite").exists(), "нет data/kb.sqlite")
class TestPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        R.CACHE = Path(self.tmp.name) / "c.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_q5_graph_and_frame(self):
        from app.pipeline import stage_frame, stage_graph
        gw = FakeGW()
        text = QUERIES["Q5"]["request"]
        g = stage_graph(text, gateway=gw)
        self.assertEqual(g["stage"], "graph")
        codes = {i["code"] for i in g["graph_issues"]}
        self.assertIn("graph.cycle_broken", codes)
        self.assertIn("graph.unknown_ref", codes)
        self.assertIn("graph.tf_unknown", codes)
        self.assertEqual(g["order"][0], "linux_basics")
        self.assertTrue(g["tfs"])
        # 06.026 A/01.4 оставлен, только если он среди найденных ТФ
        allowed = {f"{t['ps_code']} {t['tf_code']}" for t in g["tfs"]}
        node = next(n for n in g["graph"]["nodes"] if n["id"] == "linux_basics")
        self.assertTrue(set(node["tf_codes"]) <= allowed)

        f = stage_frame(text, graph=g["graph"], tfs=g["tfs"], gateway=gw)
        self.assertEqual(f["stage"], "frame")
        prog = f["program"]
        self.assertEqual(f["hours_total"], 256)
        self.assertEqual([m["title"] for m in prog["modules"]], ["Linux", "Автоматизация"])   # переставлено по графу
        self.assertEqual([t["title"] for t in prog["modules"][1]["topics"]], ["Контейнеры", "CI/CD", "Мониторинг"]
                         if g["order"].index("docker") < g["order"].index("ci_cd") else ["CI/CD", "Контейнеры", "Мониторинг"])
        codes = {i["code"] for i in f["issues"]}
        self.assertIn("frame.reordered", codes)
        self.assertIn("frame.unknown_node", codes)
        self.assertIn("frame.tf_unknown", codes)
        self.assertNotIn("hours.total", codes)
        self.assertNotIn("hours.internship_contact", codes)
        self.assertEqual(prog["order_number"], "")
        for m in prog["modules"]:
            for t in m["topics"]:
                self.assertEqual(t["hours"]["lecture"] + t["hours"]["practice"] + t["hours"]["lab"], 0)

    def test_q4_needs_answers_then_proceeds(self):
        from app.pipeline import stage_graph
        gw = FakeGW()
        r = stage_graph(QUERIES["Q4"]["request"], gateway=gw)
        self.assertEqual(r["stage"], "questions")
        self.assertTrue(r["questions"])
        r = stage_graph(QUERIES["Q4"]["request"], answers=QUERIES["Q4"]["clarification_answers"], gateway=gw)
        self.assertEqual(r["stage"], "graph", r.get("missing"))
        self.assertEqual(r["parsed"]["hours"], 72)


class TestTfBinding(unittest.TestCase):
    """Прогон 18.10: GigaChat оставлял tf_code = null у половины РО (frame.outcome_no_tf) и путал коды."""
    TFS = [{"ps_code": "06.042", "tf_code": "A/01.5", "tf_name": "Сбор и подготовка данных для анализа", "chunk_id": "c1",
            "action": ["Выгрузка данных из баз данных с помощью SQL"], "skill": [], "knowledge": []},
           {"ps_code": "06.042", "tf_code": "B/02.6", "tf_name": "Визуализация результатов анализа данных", "chunk_id": "c2"}]

    def test_resolve_by_number(self):
        from app.generate import resolve_tf
        allowed = {"06.042 A/01.5", "06.042 B/02.6"}
        self.assertEqual(resolve_tf("ТФ-2", self.TFS, allowed), "06.042 B/02.6")
        self.assertEqual(resolve_tf("2", self.TFS, allowed), "06.042 B/02.6")
        self.assertEqual(resolve_tf("06.042 A/01.5", self.TFS, allowed), "06.042 A/01.5")
        self.assertIsNone(resolve_tf("ТФ-9", self.TFS, allowed))

    def test_every_pk_outcome_gets_tf(self):
        from app.generate import frame_to_modules
        from app.models import GraphNode, KnowledgeGraph, ProgramType
        g = KnowledgeGraph(topic="x", nodes=[GraphNode(id="sql", label="SQL"), GraphNode(id="viz", label="Графики")])
        out = FrameOut.model_validate({
            "outcomes": [{"id": "РО-1", "text": "Уметь выгружать данные с помощью SQL", "tf_code": None},
                         {"id": "РО-2", "text": "Уметь строить графики", "tf_code": "ТФ-2"}],
            "modules": [{"title": "М", "topics": [{"title": "SQL для выгрузки", "node_ids": ["sql"], "outcome_ids": ["РО-1"]},
                                                  {"title": "Визуализация", "node_ids": ["viz"], "outcome_ids": ["РО-2"]}]}]})
        allowed = {"06.042 A/01.5", "06.042 B/02.6"}
        mods, outs, issues = frame_to_modules(out, g, allowed, ProgramType.PK, tfs=self.TFS)
        self.assertEqual([o.tf_codes for o in outs], [["06.042 A/01.5"], ["06.042 B/02.6"]])
        codes = [i.code for i in issues]
        self.assertIn("frame.tf_auto", codes)
        self.assertNotIn("frame.outcome_no_tf", codes)
        self.assertEqual({n.id: n.tf_codes for n in g.nodes}, {"sql": ["06.042 A/01.5"], "viz": ["06.042 B/02.6"]})

    def test_orp_has_no_tf(self):
        from app.generate import frame_to_modules
        from app.models import GraphNode, KnowledgeGraph, ProgramType
        g = KnowledgeGraph(topic="x", nodes=[GraphNode(id="a", label="a")])
        out = FrameOut.model_validate({"outcomes": [{"id": "РО-1", "text": "Знать a", "tf_code": "ТФ-1"}],
                                       "modules": [{"title": "М", "topics": [{"title": "A", "node_ids": ["a"], "outcome_ids": ["РО-1"]}]}]})
        mods, outs, issues = frame_to_modules(out, g, set(), ProgramType.ORP, tfs=[])
        self.assertEqual(outs[0].tf_codes, [])

    def test_graph_prompt_has_no_tf_list(self):
        from app.generate import build_graph

        class GW:
            def json_call(self, schema, messages, **kw):
                self.user = messages[-1]["content"]
                return GraphOut.model_validate({"nodes": [{"id": "a", "label": "a"}]})
        gw = GW()
        build_graph("Анализ данных", {"key_topics": ["pandas"]}, self.TFS, gw, 72)
        self.assertNotIn("06.042", gw.user)


class TestRun2(unittest.TestCase):
    """Прогон 18.10, 04:44: «ТФ-3: …» не распознавалось; тема «Управление тарификацией» пришла из названия ТФ."""
    TFS = TestTfBinding.TFS

    def test_resolve_variants(self):
        from app.generate import resolve_tf
        allowed = {"06.042 A/01.5", "06.042 B/02.6"}
        for v in ("ТФ-2: Визуализация результатов", "ТФ 2", "ТФ2", "TF-2", "№2", "2.", "ТФ-1 (06.042 B/02.6)"):
            self.assertEqual(resolve_tf(v, self.TFS, allowed), "06.042 B/02.6", v)
        self.assertIsNone(resolve_tf("Сбор данных", self.TFS, allowed))
        self.assertIsNone(resolve_tf("ТФ-14", self.TFS, allowed))      # прогон 04:49: модель путала номера ТФ и РО

    def test_off_graph_topic_removed(self):
        from app.generate import frame_to_modules
        from app.models import GraphNode, KnowledgeGraph, ProgramType
        g = KnowledgeGraph(topic="x", nodes=[GraphNode(id=i, label=i) for i in ("a", "b", "c")])
        out = FrameOut.model_validate({
            "outcomes": [{"id": "РО-1", "text": "Уметь a"}, {"id": "РО-2", "text": "Знать тарификацию"}],
            "modules": [{"title": "М", "topics": [
                {"title": "A", "node_ids": ["a"], "outcome_ids": ["РО-1"]},
                {"title": "B", "node_ids": ["b", "c"], "outcome_ids": ["РО-1"]},
                {"title": "Управление тарификацией", "node_ids": [], "outcome_ids": ["РО-2"]}]}]})
        mods, outs, issues = frame_to_modules(out, g, set(), ProgramType.ORP)
        self.assertEqual([t.title for m in mods for t in m.topics], ["A", "B"])
        self.assertEqual([o.id for o in outs], ["РО-1"])
        self.assertIn("frame.topic_off_graph", {i.code for i in issues})

    def test_key_topic_missing(self):
        from app.generate import missing_topics
        from app.models import GraphNode, KnowledgeGraph
        g = KnowledgeGraph(topic="x", nodes=[GraphNode(id="pd", label="Библиотека pandas"), GraphNode(id="sql", label="Запросы SQL")])
        miss = [i.message for i in missing_topics(g, ["pandas", "SQL", "основы статистики"])]
        self.assertEqual(len(miss), 1)
        self.assertIn("статистики", miss[0])

    def test_known_skills_removed(self):
        """Прогон 18.10, B9: «Основы Python для работы с Docker» у разработчиков, которые пишут на Python."""
        from app.generate import drop_known_nodes, known_skills
        from app.models import GraphEdge, GraphNode, KnowledgeGraph
        self.assertEqual(known_skills("пишут на Python, с контейнерами не работали"), {"python"})
        self.assertEqual(known_skills("с Docker не работали"), set())
        self.assertEqual(known_skills("с нуля"), set())
        g = KnowledgeGraph(topic="Docker", nodes=[GraphNode(id="sh", label="Командная строка Linux"),
                                                  GraphNode(id="py", label="Основы Python для работы с Docker"),
                                                  GraphNode(id="dk", label="Введение в Docker"),
                                                  GraphNode(id="pyapp", label="Контейнеризация Python-приложения")],
                           edges=[GraphEdge(src="py", dst="sh"), GraphEdge(src="dk", dst="py"),
                                  GraphEdge(src="pyapp", dst="dk")])
        issues = drop_known_nodes(g, "пишут на Python, с контейнерами не работали")
        self.assertEqual([n.id for n in g.nodes], ["sh", "dk", "pyapp"])     # «Введение в Docker» и не-основы остаются
        self.assertIn(("dk", "sh"), {(e.src, e.dst) for e in g.edges})       # связь перешла к пререквизиту
        self.assertEqual([i.code for i in issues], ["graph.known_removed"])
        self.assertEqual(drop_known_nodes(g, "с нуля"), [])

class TestRun3(unittest.TestCase):
    """Прогон 18.10, 04:49: РО без тем (coverage.topic) и узлы графа без тем (graph.uncovered) в Q1/Q3/Q5."""

    def test_outcome_ids_any_form(self):
        from app.generate import frame_to_modules
        from app.models import GraphNode, KnowledgeGraph, ProgramType
        g = KnowledgeGraph(topic="x", nodes=[GraphNode(id="a", label="Циклы"), GraphNode(id="b", label="Функции")])
        out = FrameOut.model_validate({
            "outcomes": [{"id": "РО1", "text": "Уметь писать циклы"}, {"id": "RO-2", "text": "Уметь писать функции"},
                         {"id": "РО-3", "text": "Знать функции и их параметры"}],
            "modules": [{"title": "М", "topics": [{"title": "Циклы", "node_ids": ["a"], "outcome_ids": ["РО-1"]},
                                                  {"title": "Функции", "node_ids": ["b"], "outcome_ids": ["2"]}]}]})
        mods, outs, issues = frame_to_modules(out, g, set(), ProgramType.ORP)
        self.assertEqual([o.id for o in outs], ["РО-1", "РО-2", "РО-3"])
        self.assertEqual([t.outcomes for t in mods[0].topics], [["РО-1"], ["РО-2", "РО-3"]])   # РО-3 — по словам
        self.assertIn("frame.outcome_auto", {i.code for i in issues})

    def test_uncovered_node_becomes_topic(self):
        from app.generate import frame_to_modules
        from app.models import GraphEdge, GraphNode, KnowledgeGraph, ProgramType
        g = KnowledgeGraph(topic="x", nodes=[GraphNode(id=i, label=l) for i, l in
                                            (("linux", "Linux"), ("docker", "Docker"), ("iac", "Инфраструктура как код"), ("mon", "Мониторинг"))],
                           edges=[GraphEdge(src="docker", dst="linux"), GraphEdge(src="iac", dst="docker"),
                                  GraphEdge(src="mon", dst="docker")])
        out = FrameOut.model_validate({"outcomes": [{"id": "РО-1", "text": "Уметь"}], "modules": [
            {"title": "Основы", "topics": [{"title": "Linux", "node_ids": ["linux"], "outcome_ids": ["РО-1"]}]},
            {"title": "Контейнеры", "topics": [{"title": "Docker", "node_ids": ["docker"], "outcome_ids": ["РО-1"]}]},
            {"title": "Эксплуатация", "topics": [{"title": "Мониторинг", "node_ids": ["mon"], "outcome_ids": ["РО-1"]}]}]})
        mods, outs, issues = frame_to_modules(out, g, set(), ProgramType.ORP)
        titles = [t.title for m in mods for t in m.topics]
        self.assertIn("Инфраструктура как код", titles)
        self.assertLess(titles.index("Docker"), titles.index("Инфраструктура как код"))
        self.assertNotIn("frame.node_uncovered", {i.code for i in issues})
        self.assertIn("frame.node_added", {i.code for i in issues})


class TestBlind(unittest.TestCase):
    """Слепая проверка 18.10 (app.blind_check): формулировки не из открытых запросов."""

    def test_final_attestation_in_other_words(self):
        import re
        from app.request_llm import EVIDENCE
        for text in ("В конце каждый ученик показывает свою страничку о хобби.", "По итогам курса — презентация проекта.",
                     "Итоговая аттестация — экзамен."):
            self.assertTrue(re.search(EVIDENCE["final_attestation"], text, re.I), text)

    def test_form_ochnoe(self):
        from app.parse_rules import extract
        self.assertEqual(extract("Обучение очное, 48 часов.").form, "очная")

    def test_no_tf_without_common_words(self):
        from app.generate import auto_tf
        tfs = [{"ps_code": "06.019", "tf_code": "A/01.5", "tf_name": "Разработка технической документации"}]
        self.assertIsNone(auto_tf("Уметь строить сводные таблицы в Excel", tfs, []))
        self.assertEqual(auto_tf("Уметь разрабатывать техническую документацию", tfs, []), "06.019 A/01.5")


if __name__ == "__main__":
    unittest.main()
