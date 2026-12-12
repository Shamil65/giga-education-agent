"""Сессия методиста (интерфейс «Сценарий»): вопросы → граф ✋ → каркас ✋ → комплект → правка темы — на подставной модели."""
import time
import unittest
from pathlib import Path

import app.run as RUN
import app.session as SS
import tests.test_content as TC
from tests.test_content import ContentGW
from tests.test_pipeline import QUERIES


def wait(sid, sec=60):
    t = time.time()
    while time.time() - t < sec:
        st = SS.get(sid)
        if not st.get("busy"):
            return st
        time.sleep(0.05)
    raise TimeoutError(sid)


class TestSession(TC.TestContent):
    def setUp(self):
        super().setUp()
        self._out, self._gw = SS.OUT, SS.GW
        SS.OUT = RUN.OUT = Path(self.tmp.name) / "s"
        SS.GW = ContentGW

    def tearDown(self):
        SS.OUT, SS.GW = self._out, self._gw
        RUN.OUT = self._out
        super().tearDown()

    test_q5_full_kit = test_no_search_still_works = None        # унаследованы от TestContent — уже проверены там

    def test_full_scenario_q4(self):
        from app.export_docx import docx_text
        st = SS.start(QUERIES["Q4"]["request"])
        st = wait(st["id"])
        self.assertIsNone(st["error"], st.get("trace"))
        self.assertEqual(st["step"], "ask")                                       # Q4: сначала вопросы
        self.assertTrue(st["questions"] and all(q["label"] for q in st["questions"]))
        with self.assertRaises(ValueError):
            SS.answer(st["id"], {})
        SS.answer(st["id"], QUERIES["Q4"]["clarification_answers"])
        st = wait(st["id"])
        self.assertIsNone(st["error"], st.get("trace"))
        self.assertEqual(st["step"], "graph")
        pub = SS.public(st)
        self.assertNotIn("hints", pub)
        g = pub["graph_stage"]["graph"]
        self.assertTrue(g["nodes"])
        with self.assertRaises(ValueError):
            SS.approve_frame(st["id"])                                            # каркас ещё не построен
        g2 = {**g, "nodes": g["nodes"][:-1] if len(g["nodes"]) > 3 else g["nodes"]}  # методист убрал понятие
        SS.confirm_graph(st["id"], g2)
        st = wait(st["id"])
        self.assertIsNone(st["error"], st.get("trace"))
        self.assertEqual(st["step"], "frame")
        self.assertNotIn("content", st["res"])                                    # содержания до ✋ каркаса нет
        d = SS.OUT / st["id"]
        self.assertTrue((d / "program.docx").exists())
        self.assertFalse((d / "kit.docx").exists())
        t0 = st["res"]["program"]["modules"][0]["topics"][0]["id"]
        SS.approve_frame(st["id"], {t0: "Переименованная тема"})
        st = wait(st["id"])
        self.assertIsNone(st["error"], st.get("trace"))
        self.assertEqual(st["step"], "check")
        log = [x["who"] for x in st["logs"]["kit"]]
        self.assertTrue({"поиск", "модель", "код"} <= set(log))
        for f in ("program.docx", "kit.docx", "tests.gift", "program.json"):
            self.assertTrue((d / f).exists(), f)
        self.assertIn("Переименованная тема", docx_text(d / "program.docx"))
        self.assertTrue(any("утверждён методистом" in c for c in st["res"]["confirmed"]))
        # точечная правка: только эта тема
        c = st["res"]["content"]
        other = [a["id"] for a in c["assessments"] if a.get("topic") not in (t0, None)]
        before = [a["id"] for a in c["assessments"] if a.get("topic") == t0]
        SS.edit(st["id"], t0, title="Защита от SQL-инъекций", note="усложни вопросы")
        st = wait(st["id"])
        self.assertIsNone(st["error"], st.get("trace"))
        c = st["res"]["content"]
        self.assertEqual([a["id"] for a in c["assessments"] if a.get("topic") not in (t0, None)], other)  # остальные не тронуты
        after = [a["id"] for a in c["assessments"] if a.get("topic") == t0]
        self.assertTrue(after and not set(after) & set(before))
        self.assertEqual(st["edits"][-1]["removed"], before)
        self.assertIn("Защита от SQL-инъекций", docx_text(d / "program.docx"))
        self.assertIn("Защита от SQL-инъекций", docx_text(d / "kit.docx"))
        # состояние переживает перезапуск
        SS._mem.clear()
        self.assertEqual(SS.get(st["id"])["step"], "edit")

    def test_validation(self):
        with self.assertRaises(ValueError):
            SS.start("коротко")
        with self.assertRaises(ValueError):
            SS.start(QUERIES["Q1"]["request"], [(b"x", "вирус.exe")])
        with self.assertRaises(KeyError):
            SS.answer("nope", {"a": "b"})
        self.assertIsNone(SS.get("../etc"))


if __name__ == "__main__":
    unittest.main()


class TestPracticeShare(unittest.TestCase):
    def test_practice_half_keeps_lectures(self):
        """«Практика не меньше половины» при очно-заочной форме добирается за счёт СРС, лекции остаются (прогон 18.10)."""
        from app import hours as H
        from app.models import HourRules, Module, ProgramType, Topic
        mods = [Module(id="1", title="м", topics=[Topic(id=f"1.{i}", title="т") for i in range(1, 12)])]
        r = HourRules(total=48, practice_min_share=0.5, max_hours_per_day=4, split_online_offline=True)
        m, f, _ = H.allocate(mods, 48, ProgramType.PK, "очно-заочная", r)
        ts = m[0].topics
        self.assertGreaterEqual(sum(t.hours.practice for t in ts), 24)
        self.assertGreater(sum(t.hours.lecture for t in ts), 5)
        self.assertTrue(all(t.hours.lecture >= 1 for t in ts))                  # лекция у каждой темы
        self.assertEqual(sum(t.hours.total for t in ts) + f.total, 48)


class TestVerifyChunks(unittest.TestCase):
    def test_chunks_and_fallback(self):
        """Рецензия частями; пустой ответ рассуждающей модели → повтор основной; не вышло — замечание, а не «0 отклонено»."""
        from app import content as C
        calls = []

        class GW:
            def resolve(self, kind):
                return "reason-model"

            def json_call(self, schema, msgs, model=None, max_tokens=0, step=""):
                calls.append(model)
                if model == "reason-model":
                    raise RuntimeError("пустой ответ модели")
                if "В-20" in msgs[-1]["content"]:
                    raise RuntimeError("сбой")
                return C.VerifyOut.model_validate({"problems": [{"id": "В-1", "problem": "два верных"}]})
        items = [{"id": f"В-{i}", "kind": "тест", "text": "q", "answer": "А) x"} for i in range(1, 21)]
        bad, iss = C.verify_items({"gw": GW(), "audience": "a", "title": "t"}, items)
        self.assertEqual(bad, {"В-1"})
        self.assertEqual(len(calls), 8)                                       # 4 части по 6 × (reason → основная)
        calls.clear()
        tasks = [{"id": f"З-{i}", "kind": "задание", "text": "t"} for i in range(1, 4)]
        C.verify_items({"gw": GW(), "audience": "a", "title": "t"}, tasks)
        self.assertEqual(calls, [None])                                       # задания — сразу основной моделью
        self.assertTrue(any(i.code == "content.verify_failed" and "В-20" in i.message for i in iss))


class TestCapstone(unittest.TestCase):
    def test_capstone_moves_to_end(self):
        from app.generate import capstone_last
        from app.models import Module, Topic
        ms = [Module(id="1", title="а", topics=[Topic(id="1", title="Основы")]),
              Module(id="2", title="б", topics=[Topic(id="2", title="Итоговый проект: администрирование стенда"),
                                                Topic(id="3", title="Диагностика")]),
              Module(id="3", title="в", topics=[Topic(id="4", title="Резервное копирование")])]
        iss = capstone_last(ms)
        self.assertEqual(ms[-1].topics[-1].title, "Итоговый проект: администрирование стенда")
        self.assertEqual(len(iss), 1)
        self.assertEqual(capstone_last(ms), [])                                    # уже в конце — без изменений


class TestDotAndPs(unittest.TestCase):
    def test_dot_profile(self):
        """«С применением ДОТ» без «заочной» — занятия онлайн: практика не тонет в СРС, ≤ 4 ч в день."""
        from app import hours as H
        from app.models import HourRules, ProgramType
        self.assertEqual(H.profile_name(ProgramType.PK, "с применением дистанционных образовательных технологий", HourRules()), "ПК_ДОТ")
        self.assertEqual(H.profile_name(ProgramType.PK, "заочная с применением ДОТ", HourRules()), "ПК_заочная")
        self.assertEqual(H.profile_name(ProgramType.PK, "очно-заочная с применением ДОТ", HourRules()), "ПК_очно-заочная")
        self.assertGreater(H.DEFAULT_PROFILES["ПК_ДОТ"]["practice"], H.DEFAULT_PROFILES["ПК_ДОТ"]["srs"])

    def test_prefer_ps_limits_others(self):
        """ПС из приложенного файла — основной; из поиска добавляется не больше одного стандарта."""
        import app.pipeline as P

        class KB:
            def search(self, q, gateway=None, k=40):
                return [{"ps_code": c, "tf_code": f"A/0{i}.5", "tf_name": "x", "chunk_id": f"{c}{i}", "score": 1}
                        for c in ("06.019", "06.035", "06.001") for i in range(1, 3)]

            def tfs_of(self, c):
                return [{"ps_code": c, "tf_code": "B/01.4", "tf_name": "y", "chunk_id": c}]
            ps_ranking = staticmethod(P.KB.ps_ranking)
        out = P.select_tfs(KB(), "q", None, prefer=["06.001"])
        self.assertEqual(len({t["ps_code"] for t in out}), 2)
        self.assertIn("06.001", {t["ps_code"] for t in out})


class TestPsRelevance(unittest.TestCase):
    def test_foreign_ps_dropped(self):
        """Модель отметила только 06.001 → «Технический писатель» 06.019 в кандидаты не попадает (B9, 18.10)."""
        import app.pipeline as P

        class KB:
            def search(self, q, gateway=None, k=40):
                return [{"ps_code": c, "ps_name": n, "tf_code": f"A/0{i}.5", "tf_name": "x", "chunk_id": f"{c}{i}", "score": 1}
                        for c, n in (("06.019", "Технический писатель"), ("06.001", "Программист"), ("06.015", "Специалист по ИС"))
                        for i in range(1, 3)]
            ps_ranking = staticmethod(P.KB.ps_ranking)

        class GW:
            def json_call(self, schema, msgs, **kw):
                return schema.model_validate({"relevant": ["06.001", "06.015", "99.999"]})
        out = P.select_tfs(KB(), "Docker для разработчиков", GW())
        self.assertNotIn("06.019", {t["ps_code"] for t in out})
        self.assertIn("06.001", {t["ps_code"] for t in out})
