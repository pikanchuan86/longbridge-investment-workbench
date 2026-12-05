import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import publishing
import research_library
import storage
import refresh
from core import now_utc, load_config
from normalize import normalize_account
from freshness import health_summary
from symbols import canonical_symbol
from test_regressions import raw_fixture


class WorkflowV4Test(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.root=Path(self.folder.name)
        self.patches=[patch.object(storage,'DATA_DIR',self.root),patch.object(storage,'DB_PATH',self.root/'test.sqlite'),
                      patch.object(research_library,'REPORTS',self.root/'reports')]
        for p in self.patches:p.start()
        (self.root/'reports').mkdir()
        (self.root/'reports'/'NIO-US-20260715-132817.md').write_text('# NIO.US 研究\n正文未自动核验最新财报\n')
    def tearDown(self):
        for p in reversed(self.patches):p.stop()
        self.folder.cleanup()
    def card(self):
        return {'symbol':'NIO.US','report_name':'NIO-US-20260715-132817.md','thesis':'规模改善',
                'falsification':'毛利率低于约定阈值','metrics':'季度财报核对毛利率','action':'WAIT','next_review':'2026-01-01'}
    def test_library_indexes_existing_reports_without_claiming_verification(self):
        r=research_library.library()
        self.assertEqual(r['count'],1)
        self.assertEqual(r['reports'][0]['symbol'],'NIO.US')
        self.assertIn('未自动核验',r['reports'][0]['filing_freshness'])
        self.assertEqual(research_library.library('BQ')['count'],0)
    def test_library_legacy_time_and_cross_market_order(self):
        (self.root/'reports'/'NVDA-US-20260714-1828.md').write_text('# NVDA.US 旧版底稿\n')
        (self.root/'reports'/'00700-HK-20260930-010203.md').write_text('# 00700.HK 研究\n')
        (self.root/'reports'/'BAD-US-20261399-250000.md').write_text('# 损坏日期\n')
        rows=research_library.report_index()
        self.assertEqual([r['symbol'] for r in rows],['700.HK','NIO.US','NVDA.US'])
        self.assertEqual(rows[-1]['generated_at'],'2026-07-14T18:28:00+00:00')
        self.assertEqual(research_library.report_index('00700.HK')[0]['symbol'],'700.HK')
    def test_hk_alias_links_share_one_card_without_discarding_legacy_versions(self):
        name='09866-HK-20260715-132817.md'
        (self.root/'reports'/name).write_text('# 09866.HK 研究\n')
        card={**self.card(),'symbol':'09866.HK','report_name':name}
        saved=research_library.save_card(card)
        self.assertEqual(saved['symbol'],'9866.HK')
        research_library.validate_report(name,'9866.HK')
        research_library.save_card({**card,'symbol':'9866.HK','thesis':'新理由'})
        with storage.connect() as db:
            db.execute("INSERT INTO research_cards SELECT '09866.HK',report_name,'旧理由',falsification,metrics,action,next_review,filing_verified_at,filing_source,'2020-01-01T00:00:00+00:00' FROM research_cards WHERE symbol='9866.HK'")
        rows=research_library.cards()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['thesis'],'新理由')
        self.assertTrue(rows[0]['legacy_alias_conflict'])
        self.assertEqual(set(rows[0]['legacy_alias_symbols']),{'09866.HK','9866.HK'})
        with storage.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM research_cards').fetchone()[0],2)
    def test_canonical_symbols_preserve_option_contracts_and_other_markets(self):
        self.assertEqual(canonical_symbol(' 00700.hk '),'700.HK')
        for symbol in ('NIO260102C7000.US','00700261002C7000.HK','BRK.B.US','000001.SZ','00700A.HK'):
            self.assertEqual(canonical_symbol(symbol),symbol)
        raw=raw_fixture()
        raw['portfolio']['holdings'][0]['symbol']='00700.HK'
        raw['orders']=[{'symbol':'00700.HK'}]
        raw['executions']=[{'symbol':'00700.HK'}]
        account=normalize_account(raw,'USD')
        self.assertEqual(account['positions'][0]['symbol'],'700.HK')
        self.assertEqual(account['positions'][0]['source_symbol'],'00700.HK')
        self.assertEqual(account['orders'][0]['symbol'],'700.HK')
        self.assertEqual(account['executions'][0]['symbol'],'700.HK')
    def test_card_round_trip_due_and_symbol_validation(self):
        c=research_library.save_card(self.card())
        self.assertTrue(c['review_due'])
        bad=self.card();bad['symbol']='DEMO.US'
        with self.assertRaises(ValueError):research_library.save_card(bad)
        self.assertEqual(len(research_library.cards()),1)
    def test_filing_verification_needs_source_and_valid_date(self):
        c=self.card();c['filing_verified_at']='2026-01-01'
        with self.assertRaises(ValueError):research_library.save_card(c)
        c['filing_source']='https://example.com/filing'
        self.assertEqual(research_library.save_card(c)['filing_verified_at'],'2026-01-01')
    def test_decision_links_card_and_review_due(self):
        p={'symbol':'NIO.US','thesis':'test','exit_rule':'test','hard_gate':False,'soft_score':0,'verdict':'等待','emotion':'平静',
           'side':'WAIT','report_name':self.card()['report_name'],'monitor_metrics':'毛利率','review_due':'2026-01-01'}
        storage.add_decision(p)
        row=storage.decision_review()['recent'][0]
        self.assertTrue(row['review_is_due'])
        self.assertEqual(row['monitor_metrics'],'毛利率')
        storage.update_decision(row['id'],{'followed_rules':True,'notes':'reviewed'})
        self.assertFalse(storage.decision_review()['recent'][0]['review_is_due'])
        p['symbol']='DEMO.US'
        with self.assertRaises(ValueError):storage.add_decision(p)
    def test_publication_progress_and_market_time_preserved(self):
        payload=publishing.empty_snapshot();payload['generated_at']='2026-09-01T00:00:00+00:00'
        with patch.dict(os.environ,{'WORKBENCH_JOB_ID':'fixture'}):
            publishing.publish_snapshot(payload,'account',self.root)
        saved=json.loads((self.root/'ui-latest.json').read_text())
        self.assertEqual(saved['generated_at'],'2026-09-01T00:00:00+00:00')
        self.assertEqual(saved['publication']['stage'],'account')
        self.assertTrue((self.root/'jobs'/'fixture.progress.json').exists())
    def test_health_handles_missing_broker_timestamp(self):
        result=health_summary({'normalized':{'account':{'broker_accounts':[{'broker':'富途','status':'unavailable','data_as_of':None}]}}},{})
        self.assertEqual(result['data']['status'],'degraded')
    def test_nav_does_not_splice_changed_account_identity(self):
        for i,key in enumerate(('lb-old','lb-new')):
            a=normalize_account(raw_fixture(),'USD')
            a['broker_accounts'][0]['account_key']=key
            storage.record_nav({'generated_at':(now_utc()-timedelta(days=1-i)).isoformat(),'normalized':{'account':a}})
        self.assertEqual(storage.nav_history()['days'],1)
    def test_full_publishes_account_before_slow_module_failure(self):
        raw=raw_fixture()
        previous=publishing.empty_snapshot()
        previous['raw']['account']={'executions':[{'trade_id':'old-trade','symbol':'NIO.US','quantity':2,'price':3}],
                                    'pnl_ytd':{'net':42},'positions':[{'symbol':'LEGACY.US'}]}
        (self.root/'latest.json').write_text(json.dumps(previous))
        def safe(errors,lineage,jobs,max_workers=4):
            for key in jobs:lineage.append({'module':key,'status':'ok','captured_at':now_utc().isoformat()})
            return {key:raw.get(key, [] if key in ('quotes','valuation') else {}) for key in jobs}
        stages=[]
        def publish(payload,stage,directory):
            stages.append((stage,json.loads(json.dumps(payload))))
        with patch.object(refresh,'DATA_DIR',self.root),patch.object(refresh,'configure_logging'),\
             patch.object(refresh,'LongbridgeClient'),patch.object(refresh,'start_run',return_value=1),patch.object(refresh,'finish_run'),\
             patch.object(refresh,'parallel_safe_calls',side_effect=safe),patch.object(refresh,'fetch_futu_account',return_value={'status':'ok','captured_at':now_utc().isoformat(),'accounts':[],'positions':[]}),\
             patch.object(refresh,'nav_history',return_value={}),patch.object(refresh,'publish_snapshot',side_effect=publish),\
             patch.object(refresh,'market_snapshot',side_effect=RuntimeError('slow module failed')):
            with self.assertRaisesRegex(RuntimeError,'slow module failed'):refresh.refresh()
        self.assertEqual([stage for stage,_ in stages],['account'])
        saved=stages[0][1]
        self.assertEqual(saved['normalized']['account']['executions'][0]['trade_id'],'old-trade')
        self.assertEqual(saved['raw']['account']['pnl_ytd'],{'net':42})
        self.assertEqual(saved['raw']['account']['positions'],[{'symbol':'LEGACY.US'}])
        self.assertTrue(saved['nav_record']['recorded'])
        with storage.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM nav_snapshots').fetchone()[0],1)


if __name__=='__main__':unittest.main()
