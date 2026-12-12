import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app import search as S, source_resolver as R

class LocalFirst(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.paths=patch.multiple(S,CACHE=self.root/'cache.json',USAGE=self.root/'usage.jsonl',SOURCES=self.root/'sources.csv')
        self.paths.start();R._recent_failures.clear()
        S.SOURCES.write_text('тип;название;url\nдокументация;PostgreSQL backup documentation;https://www.postgresql.org/docs/\n',encoding='utf-8')
    def tearDown(self): self.paths.stop();self.tmp.cleanup()
    def test_direct_evidence_reused_without_search_or_second_fetch(self):
        with patch.object(S,'search',side_effect=AssertionError('paid search')):
            first=R.resolve('PostgreSQL backup',['postgresql.org'],fetch=lambda u:'PostgreSQL backup recovery documentation. '*20)
            second=R.resolve('PostgreSQL recovery',['postgresql.org'],fetch=lambda u: self.fail('refetched'))
        self.assertTrue(first['results']);self.assertTrue(second['cached'])
        self.assertEqual(second['rub'],0)
    def test_whitelist_and_irrelevant_text_are_not_confirmation(self):
        with patch.object(S,'search',return_value={'results':[]}) as paid:
            R.resolve('PostgreSQL backup',['postgresql.org'],fetch=lambda u:'Welcome home contact company '*20)
        paid.assert_called_once()
    def test_relevant_search_cache_shared_across_queries(self):
        S.CACHE.write_text(json.dumps({'different-query':[{'url':'https://www.postgresql.org/docs/','domain':'postgresql.org','title':'PostgreSQL backup','passages':['PostgreSQL backup recovery']}]}))
        with patch.object(S,'search',side_effect=AssertionError('paid search')):
            result=R.resolve('PostgreSQL recovery',['postgresql.org'],fetch=lambda u:self.fail('fetched'))
        self.assertEqual(result['origin'],'search_cache')
    def test_timeout_reservation_blocks_next_request_at_cap(self):
        cfg=S.load_config();cfg['api']['daily_limit_rub']=.488
        with patch.object(S,'_env',return_value=('fake','fake')),patch.object(S.time,'sleep'):
            with self.assertRaises(S.SearchUnavailable): S.search('one',[],cfg,post=lambda *a:(_ for _ in ()).throw(TimeoutError()))
            with self.assertRaisesRegex(S.SearchUnavailable,'лимит'): S.search('two',[],cfg,post=lambda *a:self.fail('over budget'))
        self.assertEqual(S.spent_today(),.488)
    def test_reset_history_retained(self):
        S._log({'date':S.dt.datetime.now(S.MSK).strftime('%Y-%m-%d'),'rub':19.52})
        before=S.USAGE.read_text();S.reset_budget_today('test');self.assertEqual(S.spent_today(),0)
        self.assertTrue(S.USAGE.read_text().startswith(before))

    def test_corrupt_ledger_fails_closed(self):
        S.USAGE.write_text('broken json')
        with self.assertRaises(S.SearchUnavailable): S.spent_today()

    def test_wrong_author_is_not_confirmed(self):
        from tests.test_search import FakePost
        with patch.object(S,'_env',return_value=('test','test')):
            result=S.verify_book('Python и анализ данных','Иванов',post=FakePost())
        self.assertEqual(result['status'],'не подтверждено')

    def test_untrusted_url_cannot_claim_trusted_domain(self):
        import base64
        from tests.test_search import XML
        fake=XML.replace('https://pandas.pydata.org/docs/user_guide/groupby.html','https://evil.example/page')
        with patch.object(S,'_env',return_value=('test','test')):
            result=S.search('pandas',['pandas.pydata.org'],post=lambda *a:{'rawData':base64.b64encode(fake.encode()).decode()})
        self.assertFalse(result['results'])

    def test_bad_api_payload_is_controlled_error_and_keeps_reservation(self):
        with patch.object(S,'_env',return_value=('test','test')):
            with self.assertRaises(S.SearchUnavailable):
                S.search('bad payload',[],post=lambda *a:{'rawData':'not base64!'})
        self.assertEqual(S.spent_today(),.488)

    def test_parallel_requests_cannot_exceed_budget(self):
        from concurrent.futures import ThreadPoolExecutor
        from tests.test_search import FakePost
        cfg=S.load_config();cfg['api']['daily_limit_rub']=.488
        post=FakePost()
        def run(q):
            try: return S.search(q,['pandas.pydata.org'],cfg,post=post)
            except S.SearchUnavailable: return None
        with patch.object(S,'_env',return_value=('test','test')),ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(run,['one','two']))
        self.assertEqual(len(post.calls),1)
        self.assertEqual(sum(x is not None for x in results),1)
