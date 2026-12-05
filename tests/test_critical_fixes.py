import io
import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import server
import storage
import research_library
from core import now_utc
from research import dcf_scenarios, valuation_models
from normalize import normalize_account
from test_regressions import raw_fixture, futu_summary, futu_position


class ValuationBoundaryTest(unittest.TestCase):
    def sources(self, fcf=100, currency='USD'):
        accounts=[{'field':'NetFreeCashFlow','values':[{'period':'FY 2025','value':fcf}]},
                  {'field':'OperatingRevenue','values':[{'period':'FY 2025','value':1000}]}]
        return {'quote':[{'last':10,'currency':currency}], 'calculated_indices':[{'mktcap':10000}],
                'financial_report':{'list':{'CF':{'indicators':[{'currency':'USD','accounts':accounts}]}}}}
    def config(self):
        spec={'basis':'同行和历史估值核验记录','applicability':'成熟盈利公司，仅敏感性',
              'currency':'USD','financial_period':'FY 2025','verified_at':now_utc().date().isoformat()}
        return {'research':{'valuation_assumptions':{'TEST.US':{
            'dcf':{**spec,'scenarios':[{'scenario':'基准','growth':.05,'discount_rate':.1,'terminal_growth':.02}]},
            'ps':{**spec,'scenarios':[{'scenario':'基准','target_ps':2}]}}}}}
    def test_no_implicit_valuation_defaults(self):
        model=valuation_models('TEST.US',self.sources(),{})
        self.assertEqual(model['dcf'],[])
        self.assertEqual(model['revenue_multiple']['scenarios'],[])
        self.assertIn('未建模',model['dcf_status'])
    def test_negative_and_zero_fcf_never_emit_continuing_growth_values(self):
        for fcf in (-100,0):
            model=valuation_models('TEST.US',self.sources(fcf),self.config())
            self.assertEqual(model['dcf'],[])
            self.assertIn('不适用',model['dcf_status'])
    def test_explicit_consistent_assumptions_can_be_calculated(self):
        model=valuation_models('TEST.US',self.sources(),self.config())
        self.assertGreater(model['dcf'][0]['value_per_share_before_net_cash'],0)
        self.assertEqual(model['revenue_multiple']['scenarios'][0]['value_per_share'],2)
    def test_missing_currency_period_or_expired_assumptions_block_model(self):
        for kind in ('currency','period','date'):
            cfg=self.config();sources=self.sources()
            if kind=='currency':sources['quote'][0]['currency']=None
            for spec in cfg['research']['valuation_assumptions']['TEST.US'].values():
                if kind=='period':spec['financial_period']='FY 2024'
                if kind=='date':spec['verified_at']='2020-01-01'
            model=valuation_models('TEST.US',sources,cfg)
            self.assertEqual(model['dcf'],[])
            self.assertEqual(model['revenue_multiple']['scenarios'],[])
    def test_invalid_terminal_math_is_not_emitted(self):
        self.assertEqual(dcf_scenarios(100,10),[])
        self.assertEqual(dcf_scenarios(100,10,[{'scenario':'bad','growth':.1,'discount_rate':.02,'terminal_growth':.03}]),[])


class HistoricalScopeTest(unittest.TestCase):
    def test_disabled_broker_selects_current_scope_without_splicing_or_deleting(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(storage,'DATA_DIR',Path(folder)), patch.object(storage,'DB_PATH',Path(folder)/'db.sqlite'):
            raw=raw_fixture()
            raw['futu']={'status':'ok','captured_at':raw['captured_at'],'accounts':[futu_summary()], 'positions':[futu_position()]}
            combined=normalize_account(raw,'USD')
            current=normalize_account(raw_fixture(),'USD')
            for account,days in ((combined,2),(current,0)):
                storage.record_nav({'generated_at':(now_utc()-timedelta(days=days)).isoformat(),'normalized':{'account':account}})
            history=storage.nav_history(current_account=current)
            self.assertEqual(history['series_scope'],'长桥')
            self.assertEqual(history['observed_end'],now_utc().date().isoformat())
            self.assertEqual(history['days'],1)
            self.assertEqual(len(history['historical_scopes']),1)
            self.assertEqual(storage.nav_history(current_account=combined)['days'],1)
            missing={**current,'broker_accounts':[{**current['broker_accounts'][0],'account_key':'new-account'}]}
            self.assertEqual(storage.nav_history(current_account=missing)['points'],[])
            with storage.connect() as db:self.assertEqual(db.execute('select count(*) from nav_snapshots').fetchone()[0],2)


class ResearchStatusTest(unittest.TestCase):
    def test_generated_drafts_cannot_claim_completed_body(self):
        for text in ('估值判断：待完成\n证伪条件：待完成','我的判断：待基于下列事实完成','[请填写]'):
            self.assertEqual(research_library.report_status(text)['stage_code'],'draft')
        self.assertFalse(research_library.report_status('完整研究正文')['completion_verified'])
        self.assertEqual(research_library.report_status('该消息只列为待核验催化剂，不进入基准估值')['stage_code'],'review_required')
    def test_legacy_warning_is_added_without_overwriting_report(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'TEST-US-20261030-010101.md';original='# TEST.US\n估值判断：待完成'
            path.write_text(original)
            self.assertIn('历史估值待复核',research_library.report_preview(path))
            self.assertEqual(path.read_text(),original)


class FakeSocket:
    def __init__(self, request):self.request=request;self.output=io.BytesIO()
    def makefile(self,*args,**kwargs):return io.BytesIO(self.request)
    def sendall(self, value):self.output.write(value)


class HTTPBoundaryTest(unittest.TestCase):
    def request(self,path='/',method='GET',headers=None):
        values={'Host':'127.0.0.1:8876',**(headers or {})}
        raw=(method+' '+path+' HTTP/1.0\r\n'+''.join(k+': '+v+'\r\n' for k,v in values.items())+'\r\n').encode()
        socket=FakeSocket(raw)
        server.Handler(socket,('127.0.0.1',12345),type('FixtureServer',(),{'server_port':8876})())
        return socket.output.getvalue().decode()
    def test_local_html_allowed_and_embedded_private_script_removed(self):
        page=self.request()
        self.assertIn('200 OK',page)
        self.assertIn('Cross-Origin-Resource-Policy: same-origin',page)
        self.assertIn('dashboard-bootstrap.js',page)
        self.assertNotIn('<script src="data/embedded.js">',page)
        self.assertIn('404 Not Found',self.request('/data/embedded.js'))
    def test_untrusted_hosts_origins_and_cross_site_reads_rejected(self):
        for headers in ({'Host':'evil.test:8876'},{'Host':'127.0.0.1:9999'},
                        {'Origin':'null'},{'Origin':'https://evil.test'},{'Sec-Fetch-Site':'cross-site'},
                        {'Sec-Fetch-Site':'same-site'}):
            self.assertIn('403 Forbidden',self.request(headers=headers))
    def test_write_requires_exact_local_origin_without_executing_mutation(self):
        for headers in ({},{'Origin':'http://localhost:8876'},{'Origin':'null'}):
            self.assertIn('403 Forbidden',self.request('/not-a-route','POST',headers))
        self.assertIn('404 Not Found',self.request('/not-a-route','POST',{'Origin':'http://127.0.0.1:8876'}))
    def test_version_and_data_match_and_change_on_publication(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(server,'DATA_DIR',Path(folder)), patch.object(server,'notification_status',return_value={'status':'disabled'}):
            p=Path(folder)/'ui-latest.json';p.write_text('{"value":1}')
            version=json.loads(self.request('/api/snapshot-version').split('\r\n\r\n',1)[1])['version']
            body=json.loads(self.request('/api/latest').split('\r\n\r\n',1)[1])
            self.assertEqual(body['snapshot_version'],version)
            p.write_text('{"value":222}')
            self.assertNotEqual(json.loads(self.request('/api/snapshot-version').split('\r\n\r\n',1)[1])['version'],version)


if __name__=='__main__':unittest.main()
