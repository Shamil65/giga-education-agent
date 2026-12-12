import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app import llm_control as C
from app import session as S

class DailyCapTests(unittest.TestCase):
    def test_disabled_daily_cap_preserves_run_limit_and_history(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg={"daily_limit_rub":None,"demo_reserve_rub":0,"run_limit_rub":20,"test_run_limit_rub":15,"cache_ttl_hours":168}
            (root/'config').write_text(json.dumps(cfg))
            records={"old":{"rub":98.42,"run_id":"old"}}
            (root/'state').write_text(json.dumps({C.today():records}))
            with patch.object(C,'CONFIG',root/'config'),patch.object(C,'STATE',root/'state'):
                body={"model":"fake","messages":[],"max_tokens":1}
                price=lambda m:(1,1)
                C.reserve(body,'new','production',20,root/'usage',price,'graph',1)
                C.reserve(body,'test','test',15,root/'usage',price,'graph',1)
                self.assertEqual(C.read_state()[C.today()]['old']['rub'],98.42)
                with self.assertRaisesRegex(C.BudgetStop,'Бюджет запуска'):
                    C.reserve(body,'new','production',0,root/'usage',price,'graph',1)
                cfg['daily_limit_rub']=95;(root/'config').write_text(json.dumps(cfg))
                with self.assertRaisesRegex(C.BudgetStop,'Суточный бюджет'):
                    C.reserve(body,'new','production',20,root/'usage',price,'graph',1)

    def test_unlimited_run_accepts_existing_high_spend(self):
        from app.llm import Gateway
        self.assertIsNone(C.config()['run_limit_rub'])
        self.assertIsNone(C.config()['test_run_limit_rub'])
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/'state').write_text(json.dumps({C.today():{'old':{'rub':200,'run_id':'course'}}}))
            with patch.object(C,'STATE',root/'state'):
                C.reserve({'model':'fake','messages':[]},'course','production',None,root/'usage',lambda m:(1,1),'kit',1)
                self.assertEqual(C.read_state()[C.today()]['old']['rub'],200)
        with patch('app.llm._env',return_value=('fake','https://gateway.example/v1')):
            self.assertIsNone(Gateway().budget_rub)
            self.assertIsNone(Gateway(purpose='test').budget_rub)

    def test_old_run_error_becomes_notice(self):
        message='Бюджет запуска: учтено/зарезервировано 20 ₽; предел 20 ₽.'
        st={'error':message,'error_info':{'code':'llm_limit','message':message,'retry_step':'kit'}}
        self.assertEqual(S.public(st)['error_info']['code'],'budget_unblocked')
        self.assertEqual(st['error'],message)

    def test_old_daily_error_becomes_notice_without_mutation_or_call(self):
        message='Бюджет моделей: учтено/зарезервировано 98.42 ₽, доступный дневной предел 95.00 ₽'
        st={'id':'test','error':message,'error_info':{'message':message,'code':'llm_limit','retry_step':'graph'}}
        with patch.object(C,'config',return_value={'daily_limit_rub':None}):
            out=S.public(st)
            self.assertEqual(out['error_info']['code'],'budget_unblocked')
            self.assertEqual(out['error_info']['retry_step'],'graph')
            self.assertEqual(st['error'],message)
            st['error_info']['message']='Шлюз моделей отклонил запрос (429)'
            self.assertEqual(S.public(st)['error_info']['code'],'llm_limit')
