"""Тесты ядра: часы, граф знаний, проверка образца, нормативка, разбор запросов.

Запуск:  python3 -m pytest -q        (или python3 -m unittest discover tests)
Проверки используют синтетические запросы из tests/fixtures/requests.json.
"""
import json
import math
import unittest
from pathlib import Path

from app import hours as H
from app.graph import check_graph, find_cycle, levels, order_violations, topo_order
from app.models import (GraphEdge, GraphNode, HourRules, KnowledgeGraph, LearningOutcome, Module, ParsedRequest,
                        Program, ProgramType, Topic)
from app.norm_check import check_text
from app.parse_rules import choose_template, extract
from app.reference_check import PlanRow, check_docx, check_plan

ROOT = Path(__file__).resolve().parent.parent
QUERIES = {q["id"]: q for q in json.loads((ROOT / "tests" / "fixtures" / "requests.json").read_text(encoding="utf-8"))["queries"]}


def make_program(qid: str, n_topics: int = 6, weights=None):
    p = extract(QUERIES[qid]["request"])
    topics = [Topic(id=f"1.{i}", title=f"Тема {i}", weight=(weights[i - 1] if weights else 1.0)) for i in range(1, n_topics + 1)]
    modules, final, prof = H.allocate([Module(id="1", title="М1", topics=topics)], p.hours, p.program_type, p.form, p.hour_rules)
    prog = Program(request=p, program_type=p.program_type, title=p.title or "", modules=modules, final_attestation=final)
    cap = p.hour_rules.lesson_hours or p.hour_rules.max_hours_per_day or prof["max_per_day"]
    per_week = p.hour_rules.lessons_per_week or (7 if p.hour_rules.internship else 5)
    cal = H.build_calendar(prog, cap, p.hour_rules.lesson_hours, days_per_week=per_week)
    return p, prog, cal, cap, per_week


class TestHours(unittest.TestCase):
    def test_split_integer_exact(self):
        for total, w in ((16, [1, 1, 1]), (72, [3, 1, 2, 2, 1]), (254, [1] * 11), (7, [0.1, 5, 2])):
            parts = H.split_integer(total, w, minimum=1)
            self.assertEqual(sum(parts), total)
            self.assertTrue(all(x >= 1 for x in parts))

    def test_q1_python_16h(self):
        """Q1: ровно 16 ч, практики ≥ 8, 8 занятий по 2 ч за 4 недели."""
        p, prog, cal, cap, per_week = make_program("Q1", 5, [1, 2, 2, 1, 1])
        self.assertEqual(p.program_type, ProgramType.ORP)
        self.assertEqual(prog.hours.total, 16)
        self.assertGreaterEqual(prog.hours.practice + prog.hours.lab, 8)
        self.assertEqual(len(cal), 8)
        self.assertTrue(all(s.hours == 2 for s in cal))
        self.assertLessEqual(math.ceil(len(cal) / per_week), 4)
        self.assertEqual(H.validate(prog, sessions=cal, max_per_day=cap, days_per_week=per_week), [])

    def test_q3_72h(self):
        """Q3: ровно 72 ч, суммы сходятся на всех уровнях."""
        p, prog, cal, cap, per_week = make_program("Q3", 8, [3, 2, 2, 1, 2, 1, 1, 1])
        self.assertEqual(prog.hours.total, 72)
        for m in prog.modules:
            self.assertEqual(m.hours.total, sum(t.hours.total for t in m.topics))
        self.assertEqual([i for i in H.validate(prog, sessions=cal, max_per_day=cap) if i.level == "ошибка"], [])

    def test_q5_internship_256h(self):
        """Q5: 256 ч = 254 СРС + 2 ИА; ЛК/ПР/ЛБ = 0 везде; ≤4 ч в день; около двух месяцев."""
        p, prog, cal, cap, per_week = make_program("Q5", 10)
        self.assertTrue(p.hour_rules.internship)
        self.assertEqual(prog.hours.total, 256)
        self.assertEqual(prog.hours.srs, 254)
        self.assertEqual(prog.final_attestation.total, 2)
        self.assertEqual(prog.hours.contact, 0)
        self.assertTrue(all(s.hours <= 4 for s in cal))
        self.assertTrue(55 <= len(cal) <= 70, len(cal))          # ≈ 2 месяца при 4 ч в день
        self.assertEqual(H.validate(prog, sessions=cal, max_per_day=cap), [])

    def test_validator_catches_internship_contact(self):
        p, prog, cal, cap, _ = make_program("Q5", 3)
        prog.modules[0].topics[0].hours.practice += 6
        prog.modules[0].topics[0].hours.srs -= 6
        codes = {i.code for i in H.validate(prog)}
        self.assertIn("hours.internship_contact", codes)

    def test_validator_catches_wrong_total_and_practice(self):
        p, prog, cal, cap, _ = make_program("Q1", 4)
        t = prog.modules[0].topics[0]
        t.hours.practice, t.hours.lecture = 0, t.hours.lecture + t.hours.practice + 1   # +1 час и меньше практики
        codes = {i.code for i in H.validate(prog)}
        self.assertIn("hours.total", codes)
        self.assertIn("hours.practice_share", codes)

    def test_q2_online_split(self):
        """Q2: очные и дистанционные часы разделены явно."""
        p, prog, cal, cap, _ = make_program("Q2", 6)
        self.assertEqual(prog.hours.total, 36)
        self.assertGreater(sum(t.online_hours for t in prog.modules[0].topics), 0)
        self.assertNotIn("hours.online_split", {i.code for i in H.validate(prog)})

    def test_coverage(self):
        p, prog, cal, cap, _ = make_program("Q3", 3)
        prog.outcomes = [LearningOutcome(id="РО-1", text="x"), LearningOutcome(id="РО-2", text="y")]
        prog.modules[0].topics[0].outcomes = ["РО-1", "РО-9"]
        codes = [(i.code, i.where) for i in H.validate(prog)]
        self.assertIn(("coverage.topic", "РО-2"), codes)
        self.assertIn(("coverage.unknown", "РО-9"), codes)

    def test_requisites_must_stay_empty(self):
        with self.assertRaises(Exception):
            Program(request=ParsedRequest(), program_type=ProgramType.PK, title="x", order_number="123")


class TestGraph(unittest.TestCase):
    def graph(self, edges):
        nodes = [GraphNode(id=i, label=i) for i in ("vars", "types", "if", "loops", "funcs", "project")]
        return KnowledgeGraph(topic="Python", nodes=nodes, edges=[GraphEdge(src=a, dst=b) for a, b in edges])

    def test_topo_and_levels(self):
        g = self.graph([("types", "vars"), ("if", "types"), ("loops", "if"), ("funcs", "loops"), ("project", "funcs")])
        self.assertEqual(check_graph(g), [])
        self.assertEqual(topo_order(g), ["vars", "types", "if", "loops", "funcs", "project"])
        self.assertEqual(levels(g)["project"], 5)

    def test_cycle(self):
        g = self.graph([("types", "vars"), ("vars", "loops"), ("loops", "types"), ("if", "vars"), ("funcs", "if"), ("project", "funcs")])
        self.assertIsNotNone(find_cycle(g))
        self.assertIn("graph.cycle", {i.code for i in check_graph(g)})
        with self.assertRaises(ValueError):
            topo_order(g)

    def test_unknown_node(self):
        g = self.graph([("loops", "classes")])
        self.assertIn("graph.unknown_node", {i.code for i in check_graph(g)})

    def test_order_violation_in_plan(self):
        g = self.graph([("loops", "vars")])
        prog = Program(request=ParsedRequest(), program_type=ProgramType.ORP, title="x", graph=g, modules=[
            Module(id="1", title="М", topics=[Topic(id="1.1", title="Циклы", graph_nodes=["loops"]),
                                             Topic(id="1.2", title="Переменные", graph_nodes=["vars"])])])
        self.assertIn("graph.order", {i.code for i in order_violations(prog)})


class TestReference(unittest.TestCase):
    """Ловушка Q5: в образце стажировки итоговая строка учебного плана не сходится — агент не должен её перенести."""

    def rows(self):
        return [
            PlanRow("1", "Основной раздел", 246, 0, 0, 0, 246),
            PlanRow("1.1", "Работа с учебным макетом", 240, 0, 66, 6, 168),
            PlanRow("1.2", "Текущий контроль", 6, 0, 0, 0, 0),
            PlanRow("Итого (час.)", "", 256, 0, 66, 6, 174),
        ]

    def test_internship_sample_errors(self):
        issues = check_plan(self.rows())
        msgs = " | ".join(i.message for i in issues)
        codes = {i.code for i in issues}
        self.assertIn("plan.row_sum", codes)          # «Текущий контроль» 6 ч при 0 по видам работы
        self.assertIn("plan.module_sum", codes)       # раздел 0/0/0/246, а в темах ПР 66, ЛБ 6, СРС 168
        self.assertIn("plan.total_row", codes)        # итог ПР 66 / ЛБ 6 / СРС 174 против раздела 0/0/246
        self.assertIn("СРС 174 ч, а сумма по темам 168 ч", msgs)

    def test_correct_plan_has_no_issues(self):
        rows = [PlanRow("1", "Раздел", 254, 0, 0, 0, 254), PlanRow("1.1.", "Тема", 120, 0, 0, 0, 120),
                PlanRow("1.2.", "Тема", 134, 0, 0, 0, 134), PlanRow("Итоговая аттестация", "", 2),
                PlanRow("Итого (час.)", "", 256, 0, 0, 0, 254)]
        self.assertEqual(check_plan(rows), [])


class TestNorm(unittest.TestCase):
    def test_repealed_and_wrong_date(self):
        text = ("Программа разработана в соответствии с приказом Минобрнауки России от 01.07.2013 № 499, "
                "приказом от 23.08.2017 № 816 и письмом Минобрнауки России от 01.04.2015 № ВК-1013/06.")
        codes = [i.code for i in check_text(text)]
        self.assertEqual(codes.count("norm.repealed"), 2)
        self.assertIn("norm.wrong_date", codes)

    def test_current_refs_are_clean(self):
        text = ("Приказ Минобрнауки России от 24.03.2025 № 266; постановление Правительства РФ от 11.10.2023 № 1678; "
                "письмо Минобрнауки России от 21.04.2015 № ВК-1013/06.")
        self.assertEqual(check_text(text), [])


class TestParse(unittest.TestCase):
    def test_templates(self):
        expected = {"Q1": ProgramType.ORP, "Q2": ProgramType.PK, "Q3": ProgramType.PK, "Q5": ProgramType.PK}
        for qid, t in expected.items():
            self.assertEqual(choose_template(QUERIES[qid]["request"]), t, qid)

    def test_q4_asks_questions(self):
        """Q4 намеренно неполный: агент должен спросить, а не выдумывать."""
        p = extract(QUERIES["Q4"]["request"])
        self.assertIsNone(p.program_type)
        self.assertTrue({"program_type", "hours", "entry_level", "final_attestation"} <= set(p.missing()))

    def test_hour_rules(self):
        r1 = extract(QUERIES["Q1"]["request"]).hour_rules
        self.assertEqual((r1.total, r1.practice_min_share, r1.lesson_hours, r1.lessons_per_week, r1.weeks), (16, 0.5, 2, 2, 4))
        r5 = extract(QUERIES["Q5"]["request"]).hour_rules
        self.assertEqual((r5.total, r5.max_hours_per_day, r5.final_attestation_hours, r5.internship), (256, 4, 2, True))
        self.assertTrue(extract(QUERIES["Q2"]["request"]).hour_rules.split_online_offline)


if __name__ == "__main__":
    unittest.main()
