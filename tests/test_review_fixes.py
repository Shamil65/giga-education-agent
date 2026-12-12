"""Regression checks for grader findings. All collaborators are fake, no paid requests."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import llm, model_policy as policy, session, docs_index
from app.llm_control import BudgetStop


class PolicyTests(unittest.TestCase):
    def test_only_https_urls_without_credentials_are_accepted(self):
        for url in ("http://gateway.example/v1", "https://gateway.example/v1?redirect=x",
                    "https://user:pass@gateway.example/v1", "https://gateway.example/v1#fragment",
                    "https:///v1", "https://gateway.example:99999/v1"):
            with self.subTest(url=url), self.assertRaises(policy.ModelPolicyError):
                policy.check_gateway(url)
        self.assertEqual(policy.check_gateway("https://gateway.example/v1/"), "https://gateway.example/v1")

    def test_model_override_cannot_bypass_catalog_with_price(self):
        with patch.object(llm, "_env", return_value=("fake", "https://gateway.example/v1")), \
                patch.object(llm, "price", return_value=(1, 1)), patch.object(llm.Gateway, "_post") as post:
            gw = llm.Gateway()
            for model in ("other-provider/model", "ai-sage/Giga-Embeddings-instruct-3B"):
                with self.assertRaises(policy.ModelPolicyError):
                    gw.chat([], model=model)
            with self.assertRaises(policy.ModelPolicyError):
                gw.embed(["x"], model="GigaChat/GigaChat-3-Pro")
        post.assert_not_called()

    def test_gateway_redirect_is_not_followed(self):
        import urllib.request
        req = urllib.request.Request("https://gateway.example/v1", headers={"Authorization": "Bearer fake"})
        with self.assertRaises(llm.GatewayError):
            llm._NoRedirect().redirect_request(req, None, 302, "", {}, "https://elsewhere.test")

    def test_document_redirect_blocked_before_fetch(self):
        import urllib.request
        req = urllib.request.Request("https://docs.python.org/3/")
        with self.assertRaises(ValueError):
            docs_index._Redirect308().redirect_request(req, None, 308, "", {}, "https://elsewhere.test")

    def test_retrieval_shares_gateway_and_preserves_budget_stop(self):
        from app import content
        gw = object()
        with patch.object(docs_index, "materials", side_effect=BudgetStop("stop")) as fetch:
            with self.assertRaises(BudgetStop):
                content._gather({"title": "Docker", "topics": []}, "Docker", {}, gateway=gw)
        self.assertIs(fetch.call_args.kwargs["gateway"], gw)


class SessionFailures(unittest.TestCase):
    def test_background_failure_is_structured_and_recoverable(self):
        st = {"id": "offlinefailure", "step": "graph", "busy": None, "g": {"graph": {"nodes": []}}}
        with tempfile.TemporaryDirectory() as d, patch.object(session, "OUT", Path(d)), \
                patch.object(session, "_gw", side_effect=BudgetStop("daily")):
            session._job(st, "frame", lambda *_: None)
            deadline = time.monotonic() + 3
            while st.get("busy") and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertIsNone(st["busy"])
            self.assertEqual(st["step"], "graph")
            self.assertEqual(st["error_info"]["code"], "llm_limit")
            self.assertEqual(st["error_info"]["retry_step"], "frame")
            self.assertIn("g", st)

    def test_completed_session_cannot_repeat_approval(self):
        for fn in (session.confirm_graph, session.approve_frame):
            with patch.object(session, "_need", return_value={"step": "check", "res": {"content": {}}, "g": {}}), \
                    patch.object(session, "_job") as job:
                with self.assertRaises(ValueError):
                    fn("id")
                job.assert_not_called()

    def test_retry_preserves_session_and_selects_only_failed_step(self):
        st = {"id": "a", "error": "failed", "error_info": {"retry_step": "graph"}, "step": "req"}
        with patch.object(session, "_need", return_value=st), patch.object(session, "_job") as job:
            self.assertIs(session.retry("a"), st)
            self.assertEqual(job.call_args.args[1], "graph")
            self.assertIs(job.call_args.args[2], session._do_graph)

    def test_retry_cannot_skip_frame_approval(self):
        st = {"id": "a", "error": "failed", "error_info": {"retry_step": "kit"}, "res": {}}
        with patch.object(session, "_need", return_value=st), patch.object(session, "_job") as job:
            with self.assertRaises(ValueError):
                session.retry("a")
            job.assert_not_called()


try:
    from fastapi.testclient import TestClient
    from app.main import app
except ImportError:
    TestClient = None


@unittest.skipIf(TestClient is None, "FastAPI/httpx not installed locally")
class ApiContracts(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app, raise_server_exceptions=False)

    def test_default_is_batch_for_query_set(self):
        # кейс: единый эндпоинт проверяют набором запросов — запрос без mode получает результат, а не сессию
        with patch("app.run.run", return_value={"approval_status": "draft_unapproved"}) as batch, \
                patch.object(session, "start") as start:
            r = self.client.post("/api/run", json={"text": "ПК администрирование Docker 36 часов"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["approval_status"], "draft_unapproved")
        batch.assert_called_once()
        start.assert_not_called()

    def test_methodist_mode_starts_interactive_session(self):
        with patch.object(session, "start", return_value={"id": "test", "step": "req"}) as start, \
                patch("app.run.run") as batch:
            r = self.client.post("/api/run", json={"mode": "methodist", "text": "ПК администрирование Docker 36 часов", "auto": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["id"], "test")
        start.assert_called_once()
        batch.assert_not_called()

    def test_explicit_batch_draft(self):
        with patch("app.run.run", return_value={"approval_status": "draft_unapproved"}) as batch, \
                patch.object(session, "start") as start:
            r = self.client.post("/api/run", json={"mode": "batch_draft", "text": "ПК Docker 36 часов"})
        self.assertEqual(r.status_code, 200, r.text)
        batch.assert_called_once()
        start.assert_not_called()

    def test_single_endpoint_confirmations_route_to_same_session(self):
        for action, name in (("confirm_graph", "confirm_graph"), ("approve_frame", "approve_frame")):
            with patch.object(session, name, return_value={"id": "test"}) as call:
                r = self.client.post("/api/run", json={"action": action, "session_id": "test"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(call.call_args.args[0], "test")

    def test_validation_and_not_found_are_structured(self):
        for r, status in ((self.client.post("/api/run", json={"mode": "unknown"}), 422),
                          (self.client.get("/api/s/missingtestsession"), 404)):
            self.assertEqual(r.status_code, status)
            self.assertTrue(r.json()["error"]["code"])
            self.assertTrue(r.json()["error"]["hint"])

    def test_session_limit_not_misclassified_as_conflict(self):
        with patch.object(session, "confirm_graph", side_effect=BudgetStop("daily")):
            r = self.client.post("/api/s/abc/graph", json={})
        self.assertEqual(r.status_code, 429, r.text)

    def test_policy_error_has_actionable_code(self):
        with patch("app.run.run", side_effect=policy.ModelPolicyError("invalid configuration")):
            r = self.client.post("/api/run", json={"mode": "batch_draft", "text": "ПК Docker"})
        self.assertEqual(r.status_code, 503, r.text)
        self.assertEqual(r.json()["error"]["code"], "model_policy")

    def test_internal_error_does_not_expose_exception_content(self):
        with patch("app.run.run", side_effect=RuntimeError("private-test-value")):
            r = self.client.post("/api/run", json={"mode": "batch_draft", "text": "ПК Docker"})
        self.assertEqual(r.status_code, 500, r.text)
        self.assertNotIn("private-test-value", r.text)
