"""Обработка ошибок API: понятный JSON {error: {code, message, hint}} и верный HTTP-статус вместо «500 без объяснения»."""
import base64
import unittest
from unittest import mock

try:
    from fastapi.testclient import TestClient
    from app.main import app
except ImportError:  # noqa: BLE001 — fastapi/httpx есть на ВМ, в облачной песочнице может не быть
    TestClient = None


@unittest.skipIf(TestClient is None, "нет fastapi/httpx")
class TestApiErrors(unittest.TestCase):
    def setUp(self):
        self.c = TestClient(app, raise_server_exceptions=False)

    def _err(self, r, status, code):
        self.assertEqual(r.status_code, status, r.text)
        self.assertEqual(r.json()["error"]["code"], code)
        self.assertTrue(r.json()["error"]["message"])

    def test_empty_request(self):
        self._err(self.c.post("/api/run", json={"mode": "batch_draft", "text": "   "}), 400, "bad_request")

    def test_bad_extension(self):
        a = [{"name": "virus.exe", "content_base64": base64.b64encode(b"x").decode()}]
        self._err(self.c.post("/api/run", json={"mode": "batch_draft", "text": "курс по SQL", "attachments": a}), 400, "bad_attachment")

    def test_bad_base64(self):
        a = [{"name": "plan.txt", "content_base64": "это не base64!!"}]
        self._err(self.c.post("/api/run", json={"mode": "batch_draft", "text": "курс по SQL", "attachments": a}), 400, "bad_attachment")

    def test_upload_bad_extension(self):
        r = self.c.post("/api/run/upload", data={"text": "курс"}, files={"files": ("a.xlsx", b"1")})
        self._err(r, 400, "bad_attachment")

    def test_llm_limit_is_429(self):
        from app.llm import LimitExceeded
        with mock.patch("app.run.run", side_effect=LimitExceeded("429 daily limit")):
            r = self.c.post("/api/run", json={"mode": "batch_draft", "text": "курс по SQL на 36 часов"})
        self._err(r, 429, "llm_limit")
        self.assertIn("После увеличения квоты", r.json()["error"]["hint"])

    def test_gateway_down_is_503(self):
        from app.llm import GatewayError
        with mock.patch("app.run.run", side_effect=GatewayError("timeout")):
            self._err(self.c.post("/api/run", json={"mode": "batch_draft", "text": "курс по SQL"}), 503, "llm_unavailable")

    def test_unexpected_is_500_with_id(self):
        with mock.patch("app.run.run", side_effect=KeyError("boom")):
            r = self.c.post("/api/run", json={"mode": "batch_draft", "text": "курс по SQL"})
        self._err(r, 500, "internal")
        self.assertTrue(r.json()["error"]["id"])

    def test_session_start_validates(self):
        self._err(self.c.post("/api/s/start", data={"text": "  "}), 400, "bad_request")

    def test_skills_catalog(self):
        names = {s["name"] for s in self.c.get("/api/skills").json()}
        self.assertTrue({"request-parse", "knowledge-graph", "program-frame", "module-content", "review"} <= names)


class TestSkills(unittest.TestCase):
    def test_every_skill_has_prompt(self):
        from app.skills import list_skills, skill_prompt
        sk = list_skills()
        self.assertGreaterEqual(len(sk), 9)
        for s in sk:
            self.assertGreater(len(skill_prompt(s["name"])), 100, s["name"])
            self.assertTrue(s["description"], s["name"])


if __name__ == "__main__":
    unittest.main()
