import copy
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import attachments, session, content
from app.frame_edit import revise
from app.requirements_context import hints_from, context_text
from app.models import Program, ParsedRequest, Module, Topic, Hours, LearningOutcome


def frame():
    p = Program(request=ParsedRequest(program_type="ОРП", hours=16, form="очная"), program_type="ОРП", title="Python", goal="Изучить Python",
        outcomes=[LearningOutcome(id="РО-1", text="Писать код")],
        modules=[Module(id="1",title="Основы",topics=[Topic(id="1.1", title="Python", hours=Hours(lecture=6,practice=8), outcomes=["РО-1"])])],
        final_attestation=Hours(control=2))
    return {"program":p.model_dump(mode="json"),"profile":{"max_per_day":4},"issues":[]}


class Reliability(unittest.TestCase):
    def test_attachment_requirements_survive(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"техзадание.txt"
            p.write_text("Программа повышения квалификации Docker. Kubernetes не нужен. Итоговый тест на 10 вопросов.",encoding="utf-8")
            ref=attachments.analyze_all([(p,p.name)])
            self.assertIn("Kubernetes не нужен",context_text("Запрос",hints_from(ref)))
            p.write_text("",encoding="utf-8")
            with self.assertRaises(ValueError): hints_from(attachments.analyze_all([(p,p.name)]))

    def test_frame_edit_and_invalid_hours_rollback(self):
        original=frame(); before=copy.deepcopy(original)
        result=revise(original,{"goal":"Новая цель","outcomes":{"РО-1":"Создавать скрипты"}})
        self.assertEqual(result["program"]["goal"],"Новая цель")
        self.assertEqual(sum(x["hours"] for x in result["calendar"]),16)
        hours={"lecture":6,"practice":9,"lab":0,"srs":0,"control":0}
        with self.assertRaises(ValueError): revise(original,{"topics":{"1.1":{"hours":hours}}})
        hours["practice"]=7.5
        with self.assertRaises(ValueError): revise(original,{"topics":{"1.1":{"hours":hours}}})
        self.assertEqual(original,before)

    def test_gateway_failure_releases_busy(self):
        st={"id":"failuretest","busy":None}
        with tempfile.TemporaryDirectory() as d, patch.object(session,"OUT",Path(d)), patch.object(session,"_gw",side_effect=RuntimeError("gateway unavailable")):
            session._job(st,"graph",lambda s,g:None)
            deadline=time.monotonic()+3
            while st.get("busy") and time.monotonic()<deadline: time.sleep(.01)
            self.assertIsNone(st["busy"])
            self.assertEqual(st["error_info"]["code"], "internal")
            self.assertIn("gateway unavailable", st["trace"][-1])

    def test_edit_rolls_back_on_exception(self):
        res={"program":{"title":"before"},"content":{}}
        def failure(candidate,*args):
            candidate["program"]["title"]="broken"
            raise RuntimeError("failed")
        with patch.object(content,"_edit_topic_inplace",side_effect=failure):
            with self.assertRaises(RuntimeError): content.edit_topic(res,"1.1")
        self.assertEqual(res["program"]["title"],"before")

    def test_edit_rejects_smaller_final_test(self):
        res={"program":{},"content":{"issues":[],"final_test_requested":10,"final_test":[str(i) for i in range(10)]}}
        before=copy.deepcopy(res)
        def shrink(candidate,*args):
            candidate["content"]["final_test"]=["one"]
            return {"issues":[]}
        with patch.object(content,"_edit_topic_inplace",side_effect=shrink):
            with self.assertRaises(RuntimeError): content.edit_topic(res,"1.1")
        self.assertEqual(res,before)

    def test_search_budget_is_local_estimate(self):
        import app.search as search
        cfg=search.load_config()
        with patch.object(search,"_cache",return_value={}),patch.object(search,"_env",return_value=("test","test")),patch.object(search,"spent_today",return_value=999):
            with self.assertRaisesRegex(search.SearchUnavailable,"внутренний расчётный лимит"):
                search.search("python",["docs.python.org"],cfg=cfg,post=lambda *a:None)
