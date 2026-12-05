import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import refresh
from longbridge_client import LongbridgeError


class OptionFailuresTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.path = self.directory / 'cache/option-permission.json'
        self.now = datetime(2026, 10, 31, 12, tzinfo=timezone.utc)
        self.expiry = (date.today() + timedelta(days=400)).isoformat()
        self.config = {'options': {'enabled': True, 'symbols': ['TEST.US'],
                                  'value_call_enabled': False, 'straddle_enabled': False,
                                  'tenbagger_enabled': False, 'short_call_days': 45, 'long_put_days': 365,
                                  'call_strike_ratio': 1.05, 'put_strike_ratio': .85,
                                  'max_bid_ask_spread_pct': 10, 'min_open_interest': 100},
                       'operations': {'option_chain_cache_minutes': 60, 'history_cache_minutes': 360}}
        self.quote_failure = None
        self.metric_failure = None
        self.empty_quotes = False
        self.client = Mock()
        self.client.run.side_effect = self.run_command
        for p in (patch.object(refresh, 'DATA_DIR', self.directory),
                  patch.object(refresh, 'now_utc', return_value=self.now),
                  patch.dict(os.environ, {'WORKBENCH_VERIFY_OPTIONS': '0'})):
            p.start()
            self.addCleanup(p.stop)

    def run_command(self, command, args):
        if command == 'option' and args[0] == 'chain':
            if '--date' not in args:
                return [{'expiry_date': self.expiry}]
            return [{'strike': 100, 'call_symbol': 'TESTCALL.US', 'put_symbol': 'TESTPUT.US'}]
        if command == 'option' and args[0] == 'quote':
            if self.quote_failure:
                raise self.quote_failure
            return [] if self.empty_quotes else [{'symbol': symbol, 'last': 2} for symbol in args[1:]]
        if command == 'calc-index':
            if self.metric_failure:
                raise self.metric_failure
            return [{'symbol': symbol, 'delta': .3, 'iv': .4, 'oi': 1000} for symbol in args if symbol.endswith('.US')]
        if command == 'depth':
            return {'bids': [{'price': 1.9}], 'asks': [{'price': 2}]}
        raise AssertionError((command, args))

    def scan(self, errors=None):
        return refresh.option_radar(self.client, self.config, [] if errors is None else errors, [], {'TEST.US': 100})

    def quote_calls(self):
        return sum(call.args[0] == 'option' and call.args[1][0] == 'quote' for call in self.client.run.call_args_list)

    def save_cache(self, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(value))

    def test_explicit_quote_permission_code_has_24_hour_cooldown(self):
        self.quote_failure = LongbridgeError(['option', 'quote'], 'Error: WebSocket error (status=7, code=301604): no quote access')
        result = self.scan()
        cache = json.loads(self.path.read_text())
        self.assertEqual(cache['status'], 'denied')
        self.assertEqual(cache['error_code'], '301604')
        self.assertEqual(cache['error_kind'], 'permission_denied')
        self.assertEqual(result['opportunities'], [])
        with patch.object(refresh, 'now_utc', return_value=self.now + timedelta(hours=23)):
            self.assertIn('24 小时', self.scan()['limitations'][0])
        self.assertEqual(self.quote_calls(), 1)
        with patch.object(refresh, 'now_utc', return_value=self.now + timedelta(hours=25)):
            self.scan()
        self.assertEqual(self.quote_calls(), 2)

    def test_timeout_rate_limit_and_network_are_short_failures(self):
        cases = [('超时（45s）', 'timeout'), ('Error: code=429002 rate limit', 'rate_limit'),
                 ('Error: WebSocket error (status=5, code=403): connections limitation is hit', 'rate_limit'),
                 ('connection reset by peer', 'network_error'), ('invalid json', 'request_error')]
        for message, kind in cases:
            with self.subTest(kind=kind):
                self.quote_failure = LongbridgeError(['option', 'quote'], message)
                with patch.dict(os.environ, {'WORKBENCH_VERIFY_OPTIONS': '1'}):
                    result = self.scan()
                cache = json.loads(self.path.read_text())
                self.assertEqual(cache['status'], 'error')
                self.assertEqual(cache['error_kind'], kind)
                self.assertEqual(datetime.fromisoformat(cache['next_attempt_at']), self.now + timedelta(minutes=5))
                self.assertEqual(result['status'], 'degraded')
                self.assertNotIn('24 小时', result['limitations'][0])
        self.assertFalse(any(call.args[0] == 'depth' for call in self.client.run.call_args_list))

    def test_short_failure_retries_and_success_clears_state(self):
        self.quote_failure = TimeoutError('network timeout')
        self.scan()
        self.quote_failure = None
        with patch.object(refresh, 'now_utc', return_value=self.now + timedelta(minutes=4)):
            self.scan()
        self.assertEqual(self.quote_calls(), 1)
        with patch.object(refresh, 'now_utc', return_value=self.now + timedelta(minutes=6)):
            result = self.scan()
        self.assertEqual(self.quote_calls(), 2)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(json.loads(self.path.read_text())['status'], 'ok')
        self.assertNotIn('error_kind', json.loads(self.path.read_text()))

    def test_empty_quotes_and_metrics_denial_do_not_imply_quote_denial(self):
        self.empty_quotes = True
        self.metric_failure = LongbridgeError(['calc-index'], 'code=301604 no quote access')
        result = self.scan()
        self.assertEqual(result['quote_status']['error_kind'], 'empty_response')
        self.assertEqual(json.loads(self.path.read_text())['status'], 'error')
        self.assertEqual(result['opportunities'], [])

    def test_metrics_failure_with_successful_quotes_keeps_permission_ok(self):
        self.metric_failure = LongbridgeError(['calc-index'], 'code=301604 no quote access')
        result = self.scan()
        self.assertEqual(json.loads(self.path.read_text())['status'], 'ok')
        self.assertEqual(result['quote_status']['status'], 'ok')
        self.assertEqual(result['status'], 'degraded')
        self.assertIn('指标或历史', result['limitations'][0])

    def test_old_shared_error_cannot_deny_a_new_empty_response(self):
        self.empty_quotes = True
        errors = [{'module': 'options:batch_quote', 'error_kind': 'permission_denied', 'error_code': '301604', 'error': 'old'}]
        result = self.scan(errors)
        self.assertEqual(result['quote_status']['error_kind'], 'empty_response')
        self.assertEqual(result['quote_status']['status'], 'error')

    def test_legacy_unclassified_denial_does_not_lock_out_for_24_hours(self):
        self.save_cache({'status': 'denied', 'checked_at': (self.now - timedelta(hours=1)).isoformat()})
        self.assertEqual(self.scan()['status'], 'ok')
        self.assertEqual(self.quote_calls(), 1)

    def test_malformed_or_future_cache_does_not_lock_out(self):
        for content in ('broken', 'null', '[]', json.dumps({'status': 'denied', 'error_code': '301604', 'checked_at': (self.now + timedelta(days=1)).isoformat()})):
            with self.subTest(content=content):
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(content)
                self.assertEqual(self.scan()['status'], 'ok')
        self.assertEqual(self.quote_calls(), 4)

    def test_manual_verification_bypasses_permission_cooldown(self):
        self.save_cache({'status': 'denied', 'error_code': '301604', 'checked_at': self.now.isoformat()})
        with patch.dict(os.environ, {'WORKBENCH_VERIFY_OPTIONS': '1'}):
            self.assertEqual(self.scan()['status'], 'ok')
        self.assertEqual(self.quote_calls(), 1)

    def test_code_extraction_does_not_use_contract_number_or_arbitrary_message(self):
        self.assertEqual(LongbridgeError([], '{"code": 301604, "message": "denied"}').kind, 'permission_denied')
        self.assertEqual(LongbridgeError([], 'code: "301604"').code, '301604')
        for message in ('no quote access', 'contract301604.US failed', 'http status 403', 'code=3016040'):
            self.assertNotEqual(LongbridgeError(['301604'], message).kind, 'permission_denied')


if __name__ == '__main__':
    unittest.main()
