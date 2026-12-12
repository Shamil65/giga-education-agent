import tempfile
import unittest
from pathlib import Path

from app.export_kit import export_gift, question_stem


class TestGiftCode(unittest.TestCase):
    a = {"id": "В-8", "kind": "тест", "outcomes": ["РО-2"], "topic": "2.1", "answer_index": 0,
         "options": ["0, 2, 4, 6, 8", "0 1 2 3 4"],
         "text": "Что выведет следующий код?\n\nfor i in range(5):\n    print(i * 2)\nА) 0, 2, 4, 6, 8\nБ) 0 1 2 3 4"}

    def test_stem_keeps_code(self):
        s = question_stem(self.a)
        self.assertIn("print(i * 2)", s)
        self.assertNotIn("А) 0, 2", s)

    def test_gift_has_code_block(self):
        res = {"program": {"title": "T", "modules": [{"id": "2", "title": "M", "topics": [{"id": "2.1"}]}]},
               "content": {"assessments": [self.a]}}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.gift"
            export_gift(res, p)
            g = p.read_text(encoding="utf-8")
        self.assertIn("[html]", g)
        self.assertIn("<pre>for i in range(5)\\:", g)
        self.assertIn("print(i * 2)", g)

    def test_plain_question_unchanged(self):
        b = dict(self.a, text="Какой оператор?\nА) if\nБ) then", options=["if", "then"])
        self.assertEqual(question_stem(b), "Какой оператор?")


if __name__ == "__main__":
    unittest.main()
