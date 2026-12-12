import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch
from pydantic import BaseModel
from app import llm as L, llm_control as C

class Result(BaseModel):
    title: str

class ModelControl(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        cfg=C.config();cfg.update(daily_limit_rub=95,demo_reserve_rub=20)
        self.patches=[patch.object(C,'config',return_value=cfg),patch.multiple(C,STATE=self.root/'state.json',AUDIT=self.root/'events.jsonl',CACHE=self.root/'cache'),
                      patch.multiple(L,USAGE_LOG=self.root/'usage.jsonl',RAW_LOG=self.root/'raw.jsonl'),
                      patch.object(L,'_env',return_value=('fake-key','https://fake.invalid')),
                      patch.object(L.Gateway,'models',return_value=['GigaChat/GigaChat-3-Pro'])]
        for p in self.patches:p.start()
        self.addCleanup(lambda:[p.stop() for p in reversed(self.patches)])
        self.addCleanup(self.tmp.cleanup)
    def response(self,text='{"title":"valid"}'):
        return {'choices':[{'message':{'content':text},'finish_reason':'stop'}], 'usage':{'prompt_tokens':100,'completion_tokens':30,'total_tokens':130}}
    def test_identical_valid_result_cached_across_gateways(self):
        with patch.object(L.Gateway,'_post',return_value=self.response()) as post:
            a=L.Gateway().json_call(Result,[{'role':'user','content':'x'}],step='graph')
            b=L.Gateway().json_call(Result,[{'role':'user','content':'x'}],step='graph')
        self.assertEqual(a,b);self.assertEqual(post.call_count,1)
    def test_changed_prompt_not_cached(self):
        with patch.object(L.Gateway,'_post',return_value=self.response()) as post:
            for text in ('x','y'):L.Gateway().json_call(Result,[{'role':'user','content':text}])
        self.assertEqual(post.call_count,2)
    def test_invalid_results_not_cached(self):
        with patch.object(L.Gateway,'_post',return_value=self.response('bad')) as post:
            for _ in range(2):
                with self.assertRaises(RuntimeError):L.Gateway().json_call(Result,[{'role':'user','content':'x'}])
        self.assertEqual(post.call_count,4)
    def test_exhausted_budget_blocks_post(self):
        L.USAGE_LOG.write_text(json.dumps({'ts':C.dt.datetime.now(C.MSK).isoformat(),'rub':99})+'\n')
        with patch.object(L.Gateway,'_post') as post:
            with self.assertRaises(C.BudgetStop):L.Gateway().chat([],model='GigaChat/GigaChat-3-Pro')
        post.assert_not_called()
    def test_reserve_available_to_production_not_tests(self):
        L.USAGE_LOG.write_text(json.dumps({'ts':C.dt.datetime.now(C.MSK).isoformat(),'rub':76})+'\n')
        with patch.object(L.Gateway,'_post',return_value=self.response()) as post:
            with self.assertRaises(C.BudgetStop):L.Gateway(purpose='test').chat([],model='GigaChat/GigaChat-3-Pro')
            L.Gateway().chat([],model='GigaChat/GigaChat-3-Pro')
        self.assertEqual(post.call_count,1)
    def test_historical_null_price_recomputed(self):
        L.USAGE_LOG.write_text(json.dumps({'ts':C.dt.datetime.now(C.MSK).isoformat(),'model':'GigaChat/GigaChat-3-Pro','rub':None,'prompt':1000000,'completion':0})+'\n')
        self.assertAlmostEqual(C.historical(L.USAGE_LOG,L.price),73.03)
    def test_timeout_retried_once_and_reservation_preserved(self):
        # обрыв/таймаут: один повтор (потеря курса дороже повторного списания), затем понятная ошибка
        with patch.object(L.Gateway,'_post',side_effect=TimeoutError()) as post, patch.object(L.time,'sleep'):
            with self.assertRaises(RuntimeError):L.Gateway().chat([],model='GigaChat/GigaChat-3-Pro')
        self.assertEqual(post.call_count,2)
    def test_unclear_429_retried_once(self):
        import io
        err=urllib.error.HTTPError('https://fake.invalid',429,'Too Many Requests',{},io.BytesIO(b''))
        with patch.object(L.Gateway,'_post',side_effect=[err,self.response()]) as post, patch.object(L.time,'sleep'):
            L.Gateway().chat([],model='GigaChat/GigaChat-3-Pro')
        self.assertEqual(post.call_count,2)
        self.assertGreater(sum(x['rub'] for x in C.read_state()[C.today()].values()),0)
    def test_daily_429_no_retry(self):
        import io
        err=urllib.error.HTTPError('https://fake.invalid',429,'Limit',{},io.BytesIO(b'daily budget exhausted'))
        with patch.object(L.Gateway,'_post',side_effect=err) as post:
            with self.assertRaises(C.BudgetStop):L.Gateway().chat([],model='GigaChat/GigaChat-3-Pro')
        self.assertEqual(post.call_count,1)
    def test_session_budget_shared_between_instances(self):
        with patch.object(L.Gateway,'_post',return_value=self.response()) as post:
            g=L.Gateway(budget_rub=.73,run_id='same');g.chat([],model='GigaChat/GigaChat-3-Pro')
            with self.assertRaises(C.BudgetStop):L.Gateway(budget_rub=.01,run_id='same').chat([],model='GigaChat/GigaChat-3-Pro')
        self.assertEqual(post.call_count,1)
    def test_unknown_model_blocked(self):
        with patch.object(L.Gateway,'_post') as post:
            with self.assertRaises(C.BudgetStop):L.Gateway().chat([],model='unknown')
        post.assert_not_called()

    def test_truncated_result_not_cached(self):
        response=self.response();response['choices'][0]['finish_reason']='length'
        with patch.object(L.Gateway,'_post',return_value=response) as post:
            for _ in range(2):
                with self.assertRaises(RuntimeError):L.Gateway().json_call(Result,[{'role':'user','content':'x'}])
        self.assertEqual(post.call_count,2)

    def test_parallel_identical_calls_are_single_paid_request(self):
        from concurrent.futures import ThreadPoolExecutor
        with patch.object(L.Gateway,'_post',return_value=self.response()) as post,ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:L.Gateway().json_call(Result,[{'role':'user','content':'same'}]),range(2)))
        self.assertEqual(results[0],results[1]);self.assertEqual(post.call_count,1)

    def test_parallel_reservations_respect_run_limit(self):
        from concurrent.futures import ThreadPoolExecutor
        body={'model':'GigaChat/GigaChat-3-Pro','messages':[],'max_tokens':2000}
        limit=C.estimate(body,L.price)*1.1
        def reserve(_):
            try:return C.reserve(body,'shared','production',limit,L.USAGE_LOG,L.price,'test',1)
            except C.BudgetStop:return None
        with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(reserve,range(2)))
        self.assertEqual(sum(r is not None for r in results),1)

    def test_schema_and_model_change_invalidate_cache(self):
        class Other(BaseModel): title:str; extra:int=1
        with patch.object(L.Gateway,'_post',return_value=self.response()) as post:
            gw=L.Gateway();msgs=[{'role':'user','content':'same'}]
            gw.json_call(Result,msgs)
            gw.json_call(Other,msgs)
            gw.json_call(Result,msgs,model='ai-sage/GigaChat3.5-432B-A28B-Reasoning')
        self.assertEqual(post.call_count,3)

    def test_budget_stop_is_not_silently_replaced_by_fallback(self):
        from app.content import program_extras
        class GW:
            def json_call(self,*a,**kw):raise C.BudgetStop('stop')
        ctx={'gw':GW(),'title':'test','type':'ПК','hours':72,'audience':'test','entry':'test','final_form':'test','outcomes':[],'modules':[]}
        with self.assertRaises(C.BudgetStop):program_extras(ctx)
