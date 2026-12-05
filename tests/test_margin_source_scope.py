"""Offline regression: stale/disabled accounts must not set current margin alerts."""
import copy
import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import alerts
import quick_refresh as quick
import refresh
from core import load_config, now_utc
from normalize import normalize_account
from risk import portfolio_risk
from test_regressions import raw_fixture, futu_summary, futu_position


def fixture():
    raw = raw_fixture()
    raw['portfolio']['overview'].update(total_asset=255227.89, total_cash=-218844.15, market_cap=474072.04)
    raw['assets'][0].update(init_margin=284443.22, maintenance_margin=237036.02)
    raw['futu'] = dict(status='fallback', captured_at=(now_utc()-timedelta(days=6)).isoformat(),
                       accounts=[dict(futu_summary(), total_assets=25713.289692, maintenance_margin=25710.284115)],
                       positions=[futu_position()])
    return raw


def config(enabled=False):
    cfg = load_config()
    cfg['brokers'] = {'futu': {'enabled': enabled}}
    cfg['options'].pop('opra_openapi_expires', None)
    return cfg


class MarginSourceScopeTests(unittest.TestCase):
    def test_cached_futu_does_not_override_fresh_longbridge_margin(self):
        account = normalize_account(fixture(), 'USD')
        risk = portfolio_risk(account, {}, config(True))
        self.assertEqual(risk['margin_buffer_pct'], 7.13)
        self.assertEqual(risk['margin_buffer_account']['account_key'], 'longbridge')
        self.assertFalse(any(w.get('account_key') == 'futu-0' for w in risk['warnings']))

    def test_disabled_account_removed_from_merge_not_hidden_only(self):
        raw = fixture()
        payload = {'raw': {'account': {}}, 'normalized': {}, 'risk': {}, 'quality': {'checks': []}}
        result = quick.merge_account_payload(payload, raw, [], [], config(), now_utc().isoformat())
        account = result['normalized']['account']
        self.assertEqual([b['account_key'] for b in account['broker_accounts']], ['longbridge'])
        self.assertEqual(account['net_assets'], 255227.89)
        self.assertNotIn('futu', result['raw']['account'])
        self.assertIn('futu', raw)  # Do not mutate the historical source object.

    def test_quick_refresh_skips_network_and_old_futu_fallback(self):
        raw = fixture()
        payload = {'raw': {'account': raw}, 'normalized': {}, 'risk': {}, 'quality': {'checks': []}, 'generated_at': now_utc().isoformat()}
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            (directory/'latest.json').write_text(json.dumps(payload))
            with patch.object(quick, 'DATA_DIR', directory), patch.object(quick, 'load_config', return_value=config()), \
                 patch.object(quick.LongbridgeClient, 'run', side_effect=lambda module: raw.get({'order':'orders', 'exchange-rate':'exchange_rates'}.get(module,module), [])), \
                 patch.object(quick, 'fetch_futu_account', side_effect=AssertionError('disabled broker fetched')) as fetch, \
                 patch.object(quick, 'record_nav', return_value={'recorded':False}), patch.object(quick, 'nav_history', return_value={}):
                quick.quick_refresh()
                fetch.assert_not_called()
            result = json.loads((directory/'latest.json').read_text())
            self.assertNotIn('futu', result['raw']['account'])
            self.assertEqual(result['risk']['margin_buffer_pct'], 7.13)

    def test_full_refresh_futu_collector_skips_cache_and_network(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(refresh, 'DATA_DIR', Path(folder)), \
             patch.object(refresh, 'fetch_futu_account', side_effect=AssertionError('disabled broker fetched')) as fetch:
            raw, errors, lineage = {}, [], []
            refresh.collect_futu_account(raw, config(), errors, lineage)
            fetch.assert_not_called()
            self.assertNotIn('futu', raw)
            self.assertEqual(errors, [])

    def test_alert_recomputes_source_and_labels_it_instead_of_trusting_old_minimum(self):
        risk = portfolio_risk(normalize_account(fixture(), 'USD'), {}, config(True))
        risk['margin_buffer_pct'] = 0.01  # Legacy mixed-payload aggregate.
        messages, state = alerts.evaluate_alerts({'risk':risk}, config(), {'margin_buffer_pct':0.01})
        message = state['active_events']['margin_buffer']['message']
        self.assertIn('长桥', message)
        self.assertIn('7.13%', message)
        self.assertNotIn('0.01%', message)
        self.assertIn('数据时间', message)
        self.assertIn('非券商强平线', message)

    def test_all_stale_means_unknown_not_current_zero_or_critical(self):
        raw = fixture()
        raw['captured_at'] = (now_utc()-timedelta(days=6)).isoformat()
        account = normalize_account(raw,'USD')
        risk = portfolio_risk(account,{},config(True))
        self.assertIsNone(risk['margin_buffer_pct'])
        _, state = alerts.evaluate_alerts({'risk':risk},config(True),{})
        self.assertNotIn('margin_buffer',state['active_events'])

    def test_fresh_real_risk_is_not_silenced(self):
        risk = portfolio_risk(normalize_account(fixture(),'USD'),{},config(True))
        messages,_ = alerts.evaluate_alerts({'risk':risk},config(),{})
        self.assertTrue(any('7.13%' in m for m in messages))


if __name__ == '__main__':
    unittest.main()
