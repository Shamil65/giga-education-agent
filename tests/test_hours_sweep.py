"""Перебор сочетаний (форма × объём × число тем × правила запроса): раскладка часов должна укладываться в рамки
NORMS и правила запроса для ЛЮБОГО сочетания, а не только для 5 открытых запросов. Так перекосы ловятся до прогона."""
import itertools
import random
import unittest

from app import hours as H
from app.models import HourRules, Module, Program, ParsedRequest, ProgramType, Topic

FORMS = [("ПК", "очная"), ("ПК", "очно-заочная"), ("ПК", "заочная"), ("ПК", "с применением дистанционных технологий"),
         ("ОРП", "очная")]
TOTALS = [16, 24, 36, 48, 72, 144]
NTOPICS = [3, 5, 8, 12, 18]
SHARES = [None, 0.5, 0.7]
PER_DAY = [None, 2, 4]


def make(n: int, seed: int) -> list[Module]:
    rnd = random.Random(seed)
    ts = [Topic(id=f"{i // 4 + 1}.{i % 4 + 1}", title=f"Тема {i}", weight=rnd.choice([1, 1, 2, 3])) for i in range(n)]
    return [Module(id=str(k + 1), title=f"М{k}", topics=ts[k * 4:(k + 1) * 4]) for k in range((n + 3) // 4)]


class TestSweep(unittest.TestCase):
    def test_all_combinations(self):
        bad = []
        for (pt, form), total, n, share, per_day in itertools.product(FORMS, TOTALS, NTOPICS, SHARES, PER_DAY):
            if n * 2 > total - 2:
                continue
            ptype = ProgramType.PK if pt == "ПК" else ProgramType.ORP
            rules = HourRules(total=total, practice_min_share=share, max_hours_per_day=per_day)
            mods, final, prof = H.allocate(make(n, total + n), total, ptype, form, rules)
            req = ParsedRequest(program_type=ptype, hours=total, form=form, hour_rules=rules)
            prog = Program(request=req, program_type=ptype, title="t", modules=mods, final_attestation=final)
            cap = per_day or prof["max_per_day"]
            cal = H.build_calendar(prog, cap)
            iss = [i for i in H.validate(prog, rules, max_per_day=cap, sessions=cal)
                   if i.code.startswith(("hours.", "calendar."))]
            if sum(s.hours for s in cal) != total:
                bad.append(f"{pt} {form} {total}: в календаре {sum(s.hours for s in cal)} ч")
            if iss:
                bad.append(f"{pt} {form} {total} ч, {n} тем, практика≥{share}, ≤{per_day} ч/день: " + "; ".join(i.message for i in iss))
        self.assertEqual(bad, [], "\n" + "\n".join(bad[:30]) + f"\n… всего {len(bad)}")


if __name__ == "__main__":
    unittest.main()
