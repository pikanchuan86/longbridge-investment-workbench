"""Isolated HTTP fixture: production routes, temporary data, no broker/notification calls."""
import json
import sys
import tempfile
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'app'))
import core

folder=tempfile.TemporaryDirectory(prefix='workbench-http-fixture-')
directory=Path(folder.name)
snapshot=json.loads((ROOT/'tests/sample_snapshot.json').read_text(encoding='utf-8'))
core.DATA_DIR=directory
core.DB_PATH=directory/'workbench.sqlite3'
for name in ('latest.json','ui-latest.json'):
    core.write_json_atomic(directory/name,snapshot)

import server
import research_library
from storage import record_nav
from normalize import normalize_account
sys.path.insert(0,str(ROOT/'tests'))
from test_regressions import raw_fixture

reports=directory/'reports';reports.mkdir()
research_library.REPORTS=reports
(reports/'AAPL-US-20260715-132817.md').write_text('# AAPL.US 演示研究报告\n演示正文，仅隔离测试与演示模式使用。',encoding='utf-8')
server.notification_status=lambda config:{'enabled':False,'status':'disabled','pending':0}
for at,nav in [('2026-09-01T00:00:00+00:00',1000),('2026-09-03T00:00:00+00:00',1100)]:
    a=normalize_account(raw_fixture(),'USD')
    a['net_assets']=nav;a['broker_accounts'][0]['net_assets']=nav
    record_nav({'generated_at':at,'normalized':{'account':a}})

class FixtureHandler(server.Handler):
    def do_POST(self):
        if not self.allowed_request(write=True):return
        if self.path == '/api/fixture-publish':
            payload=json.loads((directory/'ui-latest.json').read_text())
            payload['fixture_version']=payload.get('fixture_version',0)+1
            payload['publication']['published_at']=core.now_utc().isoformat()
            payload['normalized']['account']['net_assets']+=1
            core.write_json_atomic(directory/'ui-latest.json',payload)
            self.send_json(200,{'published':True})
        elif self.path == '/api/fixture-backup-failure':
            state=server.DAILY_BACKUPS._load()
            state.update(status='error',error='隔离测试：模拟磁盘写入失败')
            server.DAILY_BACKUPS._save(state)
            self.send_json(200,{'simulated':True})
        elif self.path == '/api/fixture-option-timeout':
            payload=json.loads((directory/'ui-latest.json').read_text())
            payload['options'].update(status='degraded',quote_status={'status':'error','error_kind':'timeout'},
                                     limitations=['期权报价超时；5 分钟冷却后可随刷新重试，未认定为无权限。'])
            core.write_json_atomic(directory/'ui-latest.json',payload)
            self.send_json(200,{'simulated':True})
        elif self.path in ('/api/quick-refresh','/api/refresh'):
            self.send_json(202,{'job_id':'fixture','kind':'quick','status':'complete'})
        elif self.path in ('/api/opend-recover','/api/research'):
            self.send_json(403,{'error':'隔离测试禁止调用外部服务'})
        else:super().do_POST()
    def do_GET(self):
        if not self.allowed_request():return
        if self.path.startswith('/api/refresh-job'):
            self.send_json(200,{'job_id':'fixture','kind':'quick','status':'complete'})
        else:super().do_GET()

server.DAILY_BACKUPS.run_if_due()
http=ThreadingHTTPServer(('127.0.0.1',8876),FixtureHandler)
try:http.serve_forever()
finally:http.server_close();folder.cleanup()
