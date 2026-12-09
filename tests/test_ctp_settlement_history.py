"""Offline unit tests for isolated SimNow CTP settlement history parsing and sync."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

from online_trader.contracts.codec import canonical_bytes
from online_trader.errors import TraderError
from online_trader.gateway.ctp_settlement import (
    fetch_simnow_settlements_subprocess,
    parse_ctp_settlement_statement,
)
from online_trader.gateway.simnow import SimNowDsvPort
from online_trader.runtime.account_cache import (
    BrokerHistoryWriter,
    broker_report,
    read_account_days,
    read_history_sync_status,
)
from online_trader.runtime.history_sync import (
    AccountHistorySyncWorker,
    SimNowCtpHistorySource,
)
from online_trader.runtime.target_owner_startup import _build_history_source


SAMPLE_CFMMC_STATEMENT = """\
                                    交易结算单(逐日盯市)
制表时间 Creation Date：20260401
客户号 Client ID：219850          客户名称 Client Name：SimNow测试
日期 Date：20260401

资金状况  币种：人民币  Account Summary  Currency：CNY
----------------------------------------------------------------------------------------------------
期初结存 Balance b/f：        1,000,000.00  基础保证金 Initial Margin：        0.00
出 入 金 Deposit/Withdrawal：    50,000.00  期末结存 Balance c/f：     1,050,250.00
平仓盈亏 Realized P/L：             300.00  质 押 金 Pledge Amount：           0.00
持仓盯市盈亏 MTM P/L：              120.00  客户权益 Client Equity：   1,050,370.00
期权执行盈亏 Exercise P/L：           0.00  货币质押保证金占用 FX Pledge Occ.：  0.00
手 续 费 Commission：                50.00  保证金占用 Margin Occupied：  15,000.00
行权手续费 Exercise Fee：             0.00  交割保证金 Delivery Margin：       0.00
交割手续费 Delivery Fee：             0.00  可用资金 Fund Avail.：      1,035,370.00
风 险 度 Risk Degree：               1.43%  应追加资金 Margin Call：          0.00

成交记录 Transaction Record
----------------------------------------------------------------------------------------------------------------
|成交日期|交易所|品种|合约|买/卖|投/保|成交价|手数|成交额|开平|手续费|平仓盈亏|成交时间|成交序号|
|Date|Exchange|Product|Instrument|B/S|S/H|Price|Lots|Turnover|O/C|Fee|Realized P/L|Time|Trans.No.|
----------------------------------------------------------------------------------------------------------------
|20260401|上期所|rb|rb2605|买|投|3,520.00|2|70,400.00|开|7.04|0.00|09:30:15|T0001|
|20260401|大商所|m|m2605|卖|投|3,100.50|1|31,005.00|平今|3.10|300.00|14:15:00|T0002|
----------------------------------------------------------------------------------------------------------------
|共 2 条|      |  |      |  |  |        |3|101,405.00|  |10.14|300.00|        |     |

持仓汇总 Positions
--------------------------------------------------------------------------------------------------------
|合约|买持|买均价|卖持|卖均价|昨结算|今结算|持仓盯市盈亏|保证金占用|投/保|
|Instrument|Long Pos.|Avg Buy Price|Short Pos.|Avg Sell Price|Prev. Sttl|Sttl Today|MTM P/L|Margin Occupied|S/H|
--------------------------------------------------------------------------------------------------------
|rb2605|2|3,520.00|0|0.00|3,500.00|3,526.00|120.00|7,052.00|投|
|ag2606|0|0.00|1|7,800.00|7,790.00|7,795.00|-75.00|7,948.00|投|
|m2605|0|0.00|0|0.00|3,100.00|3,100.00|0.00|0.00|投|
--------------------------------------------------------------------------------------------------------
|合计|2|        |1|    |        |        |45.00|15,000.00| |
"""

SAMPLE_DETAIL_ONLY_STATEMENT = """\
客户号 Client ID：219850
日期 Date：20260402

持仓明细 Positions Detail
-------------------------------------------------------------------------------
|开仓日期|交易所|合约|买/卖|手数|开仓价|昨结算|今结算|
-------------------------------------------------------------------------------
|20260402|郑商所|FG605|买|2|1,200.00|1,195.00|1,210.00|
|20260402|郑商所|FG605|买|1|1,205.00|1,195.00|1,210.00|
|20260402|能源中心|sc2605|卖|1|550.00|548.00|549.00|
-------------------------------------------------------------------------------
|合计|      |     |    |4|        |        |        |
"""


class CtpSettlementParserTests(unittest.TestCase):
    def test_parses_bilingual_cfmmc_statement_and_canonical_json_types(self) -> None:
        parsed = parse_ctp_settlement_statement(
            SAMPLE_CFMMC_STATEMENT,
            expected_day='2026-04-01',
            expected_user_id='219850',
            known_contracts=('SHFE.ag2606',),
        )
        self.assertEqual(parsed['trading_day'], '2026-04-01')
        self.assertEqual(parsed['client_id'], '219850')

        funds = parsed['funds']
        self.assertIsNotNone(funds)
        self.assertEqual(funds['pre_balance'], '1000000')
        self.assertEqual(funds['balance'], '1050370')
        self.assertEqual(funds['available'], '1035370')
        self.assertEqual(funds['margin'], '15000')
        self.assertEqual(funds['close_profit'], '300')
        self.assertEqual(funds['position_profit'], '120')
        self.assertEqual(funds['commission'], '50')
        self.assertEqual(funds['risk_ratio'], '0.0143')
        self.assertEqual(funds['deposit'], '50000')
        self.assertEqual(funds['withdraw'], '0')

        trades = parsed['trades']
        self.assertEqual(len(trades), 2)
        self.assertEqual(trades[0]['trade_id'], 'T0001')
        self.assertEqual(trades[0]['contract_id'], 'SHFE.rb2605')
        self.assertEqual(trades[0]['direction'], 'BUY')
        self.assertEqual(trades[0]['offset'], 'OPEN')
        self.assertEqual(trades[0]['quantity'], 2)
        self.assertEqual(trades[0]['price'], '3520')
        self.assertIsNotNone(trades[0]['source_time_ns'])
        self.assertEqual(trades[1]['trade_id'], 'T0002')
        self.assertEqual(trades[1]['contract_id'], 'DCE.m2605')
        self.assertEqual(trades[1]['direction'], 'SELL')
        self.assertEqual(trades[1]['offset'], 'CLOSETODAY')
        self.assertEqual(trades[1]['quantity'], 1)
        self.assertEqual(trades[1]['price'], '3100.5')

        positions = parsed['positions']
        self.assertEqual(
            positions,
            [
                {'trading_day': '2026-04-01', 'contract_id': 'SHFE.ag2606', 'long': 0, 'short': 1},
                {'trading_day': '2026-04-01', 'contract_id': 'SHFE.rb2605', 'long': 2, 'short': 0},
            ],
        )

        # Single-trade commission is a float; other parser fields remain canonical.
        canonical_bytes(funds)
        for item in trades:
            canonical_bytes({key: value for key, value in item.items() if key != 'commission'})
        for item in positions:
            canonical_bytes(item)

    def test_funds_section_header_with_numeric_account_id_is_parsed(self) -> None:
        statement = SAMPLE_CFMMC_STATEMENT.replace(
            '资金状况  币种：人民币  Account Summary  Currency：CNY',
            '        资金状况   资金账号：219850  币种：人民币  Account Summary AccountID：219850 Currency：CNY',
        )
        parsed = parse_ctp_settlement_statement(
            statement,
            expected_day='2026-04-01',
            expected_user_id='219850',
        )
        funds = parsed['funds']
        self.assertIsNotNone(funds)
        assert funds is not None
        self.assertEqual(funds['pre_balance'], '1000000')
        self.assertEqual(funds['balance'], '1050370')
        self.assertEqual(funds['available'], '1035370')
        self.assertEqual(funds['close_profit'], '300')
        self.assertEqual(funds['commission'], '50')

    def test_aggregates_positions_detail_when_summary_absent(self) -> None:
        parsed = parse_ctp_settlement_statement(
            SAMPLE_DETAIL_ONLY_STATEMENT,
            expected_day='2026-04-02',
            expected_user_id='219850',
        )
        self.assertIsNone(parsed['funds'])
        self.assertEqual(parsed['trades'], [])
        self.assertEqual(
            parsed['positions'],
            [
                {'trading_day': '2026-04-02', 'contract_id': 'CZCE.FG605', 'long': 3, 'short': 0},
                {'trading_day': '2026-04-02', 'contract_id': 'INE.sc2605', 'long': 0, 'short': 1},
            ],
        )

    def test_settlement_date_and_commission_follow_statement_contract(self) -> None:
        statement = SAMPLE_CFMMC_STATEMENT.replace('Creation Date：20260401', 'Creation Date：20261209')
        statement = statement.replace('20260401', '20261208')
        for fee, expected in [('7.04', 7.04), (' 1,234.50 ', 1234.5), ('', None), ('-', None)]:
            with self.subTest(fee=fee):
                parsed = parse_ctp_settlement_statement(
                    statement.replace('|7.04|', f'|{fee}|'), expected_day='2026-12-08',
                    expected_user_id='219850',
                )
                self.assertEqual(parsed['statement_day'], '2026-12-08')
                commission = parsed['trades'][0]['commission']
                self.assertEqual(commission, expected)
                self.assertIs(type(commission), type(expected))

    def test_wrong_or_missing_settlement_date_rejects_all_rows(self) -> None:
        for date_header, expected in [('Settlement Date：20261204', '2026-12-04'), ('', None)]:
            with self.subTest(date_header=date_header):
                statement = SAMPLE_CFMMC_STATEMENT.replace('日期 Date：20260401', date_header)
                parsed = parse_ctp_settlement_statement(
                    statement, expected_day='2026-12-08', expected_user_id='219850',
                )
                self.assertEqual(parsed['statement_day'], expected)
                self.assertIsNone(parsed['funds'])
                self.assertEqual(parsed['trades'], [])
                self.assertEqual(parsed['positions'], [])

    def test_rejects_mismatched_client_id_fail_closed(self) -> None:
        with self.assertRaises(TraderError) as ctx:
            parse_ctp_settlement_statement(
                SAMPLE_CFMMC_STATEMENT,
                expected_day='2026-04-01',
                expected_user_id='999999',
            )
        self.assertEqual(ctx.exception.code, 'E_SCOPE')

    def test_empty_statement_returns_empty_sections(self) -> None:
        parsed = parse_ctp_settlement_statement('', expected_day='2026-04-03', expected_user_id='219850')
        self.assertEqual(parsed['trading_day'], '2026-04-03')
        self.assertIsNone(parsed['funds'])
        self.assertEqual(parsed['positions'], [])
        self.assertEqual(parsed['trades'], [])


class SimNowCtpHistorySyncIntegrationTests(unittest.TestCase):
    def test_wrong_statement_date_marks_complete_empty_and_keeps_cached_day(self) -> None:
        day = '2026-12-08'
        account_key = 'SIMNOW:offline'
        calls = []

        def fetcher(**kwargs):
            calls.append(kwargs['trading_days'])
            statement = SAMPLE_CFMMC_STATEMENT.replace('20260401', '20261204')
            return {'ok': True, 'days': {day: parse_ctp_settlement_statement(
                statement, expected_day=day, expected_user_id='219850',
            )}, 'day_errors': {}}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'account-history.db'
            calendar = ('2026-12-04', day, '2026-12-09')
            writer = BrokerHistoryWriter(db_path, account_key, 'TQ_SIMNOW')
            source = SimNowCtpHistorySource(
                credential_source=self._write_simnow_creds(root), trading_days_calendar=calendar,
                fetcher=fetcher,
            )
            worker = AccountHistorySyncWorker(writer, account_key=account_key, provider='TQ_SIMNOW', source=source)
            try:
                trade = {'trading_day': day, 'trade_id': 'cached', 'contract_id': 'SHFE.rb2701',
                         'direction': 'BUY', 'offset': 'OPEN', 'price': '3500', 'quantity': 1}
                writer.submit_day_results(day, source_name='SIMNOW_CTP_SETTLEMENT',
                                          results={'TRADES': ('COMPLETE', [trade], None)})
                started, reason = worker.request_range_sync(
                    day, '2026-12-09', current_trading_day='2026-12-09', trading_days_calendar=calendar,
                )
                self.assertTrue(started, reason)
                deadline = time.monotonic() + 5
                while worker.running and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertFalse(worker.running)
            finally:
                worker.close()
                writer.close()
            self.assertEqual(calls, [[day]])
            status = read_history_sync_status(db_path, account_key)
            for category in ('TRADES', 'POSITIONS', 'FUNDS'):
                self.assertEqual(status[category]['status'], 'COMPLETE_EMPTY')
                self.assertIn(day, status[category]['reason'])
                self.assertIn('2026-12-04', status[category]['reason'])
            page = read_account_days(db_path, account_key, from_day=day, to_day=day, section='trades')
            self.assertEqual(len(page['records']), 1)
            record = page['records'][0]
            self.assertEqual(record['trading_day'], day)
            fact = record['fact']
            for key, value in trade.items():
                if key != 'trading_day':
                    self.assertEqual(fact[key], value)

    def _write_simnow_creds(self, directory: Path) -> Path:
        cred_path = directory / 'simnow-creds.json'
        cred_path.write_text(
            json.dumps({
                'simnow_username': '219850',
                'simnow_password': 'super-secret-password',
                'kq_username': 'kq_user',
                'kq_password': 'kq_password',
            }),
            encoding='utf-8',
        )
        return cred_path

    def test_single_batch_fetch_shared_across_three_categories_and_persisted(self) -> None:
        parsed_day = parse_ctp_settlement_statement(
            SAMPLE_CFMMC_STATEMENT,
            expected_day='2026-04-01',
            expected_user_id='219850',
            known_contracts=('SHFE.ag2606',),
        )
        calls: list[dict[str, object]] = []

        def fake_fetcher(**kwargs):
            calls.append(dict(kwargs))
            return {
                'ok': True,
                'front_url': 'tcp://mock-simnow:30001',
                'days': {
                    day: parsed_day if day == '2026-04-01' else {
                        'statement_day': day, 'funds': None, 'positions': [], 'trades': [],
                    }
                    for day in kwargs['trading_days']
                },
                'day_errors': {},
                'error': None,
                'error_code': None,
            }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cred_path = self._write_simnow_creds(root)
            db_path = root / 'account-history.db'
            writer = BrokerHistoryWriter(db_path, 'simnow_219850', 'TQ_SIMNOW')
            try:
                source = SimNowCtpHistorySource(
                    credential_source=cred_path,
                    trading_days_calendar=('2026-03-30', '2026-03-31', '2026-04-01', '2026-04-02'),
                    known_contracts=('SHFE.ag2606',),
                    fetcher=fake_fetcher,
                )
                worker = AccountHistorySyncWorker(
                    writer,
                    account_key='simnow_219850',
                    provider='TQ_SIMNOW',
                    source=source,
                )
                try:
                    started, reason = worker.request_startup_sync(
                        '2026-04-02',
                        ('2026-03-30', '2026-03-31', '2026-04-01', '2026-04-02'),
                        count=5,
                    )
                    self.assertTrue(started, reason)
                    deadline = time.monotonic() + 5.0
                    while worker.running and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertFalse(worker.running)
                    # Second run must invoke fetcher again because no cross-batch cache is kept.
                    started2, reason2 = worker.request_range_sync('2026-04-01', '2026-04-01')
                    self.assertTrue(started2, reason2)
                    deadline = time.monotonic() + 5.0
                    while worker.running and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertFalse(worker.running)
                finally:
                    worker.close()
            finally:
                writer.close()

            # Exactly 1 fetch per sync run (not 3 per sync run), and current trading day 2026-04-02 is excluded.
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]['user_id'], '219850')
            self.assertEqual(calls[0]['trading_days'], ['2026-03-30', '2026-03-31', '2026-04-01'])

            status = read_history_sync_status(db_path, 'simnow_219850')
            self.assertEqual(status['TRADES']['status'], 'COMPLETE')
            self.assertEqual(status['TRADES']['record_count'], 2)
            self.assertEqual(status['POSITIONS']['status'], 'COMPLETE')
            self.assertEqual(status['POSITIONS']['record_count'], 2)
            self.assertEqual(status['FUNDS']['status'], 'COMPLETE')
            self.assertEqual(status['FUNDS']['record_count'], 1)

            # Re-sync must remain idempotent with zero duplicate records.
            trades_page = read_account_days(
                db_path, 'simnow_219850', from_day='2026-04-01', to_day='2026-04-01', section='trades'
            )
            self.assertEqual(len(trades_page['records']), 2)
            positions_page = read_account_days(
                db_path, 'simnow_219850', from_day='2026-04-01', to_day='2026-04-01', section='positions'
            )
            self.assertEqual(len(positions_page['records']), 2)
            funds_page = read_account_days(
                db_path, 'simnow_219850', from_day='2026-04-01', to_day='2026-04-01', section='funds'
            )
            self.assertEqual(len(funds_page['records']), 1)
            self.assertEqual(funds_page['records'][0]['fact']['balance'], '1050370')

            report = broker_report(db_path, 'simnow_219850')
            self.assertEqual(len(report['daily']), 1)
            self.assertEqual(len(report['trades']), 2)

    def test_distinguishes_empty_failed_and_unavailable_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cred_path = self._write_simnow_creds(root)

            empty_source = SimNowCtpHistorySource(
                credential_source=cred_path,
                trading_days_calendar=('2026-04-01',),
                fetcher=lambda **_: {
                    'ok': True,
                    'days': {'2026-04-01': {
                        'statement_day': '2026-04-01', 'funds': None, 'positions': [], 'trades': [],
                    }},
                    'day_errors': {},
                    'error': None,
                    'error_code': None,
                },
            )
            empty_res = empty_source.fetch_days(
                ['2026-04-01'], account_key='acc', provider='TQ_SIMNOW',
            )
            st, rows, _ = empty_res['2026-04-01']['TRADES']
            self.assertEqual(st, 'COMPLETE_EMPTY')
            self.assertEqual(rows, [])

            failed_source = SimNowCtpHistorySource(
                credential_source=cred_path,
                trading_days_calendar=('2026-04-01',),
                fetcher=lambda **_: {
                    'ok': False,
                    'days': {},
                    'day_errors': {},
                    'error': 'CTP_LOGIN_ERROR(3): invalid login',
                    'error_code': 'E_CREDENTIALS',
                },
            )
            failed_res = failed_source.fetch_days(
                ['2026-04-01'], account_key='acc', provider='TQ_SIMNOW',
            )
            st, rows, reason = failed_res['2026-04-01']['FUNDS']
            self.assertEqual(st, 'FAILED')
            self.assertEqual(rows, [])
            self.assertNotIn('super-secret-password', reason or '')

            dep_source = SimNowCtpHistorySource(
                credential_source=cred_path,
                trading_days_calendar=('2026-04-01',),
                fetcher=lambda **_: {
                    'ok': False,
                    'days': {},
                    'day_errors': {},
                    'error': 'missing openctp_ctp.tdapi',
                    'error_code': 'E_DEPENDENCY',
                },
            )
            dep_res = dep_source.fetch_days(
                ['2026-04-01'], account_key='acc', provider='TQ_SIMNOW',
            )
            st, _, _ = dep_res['2026-04-01']['FUNDS']
            self.assertEqual(st, 'UNAVAILABLE')

            kq_res = empty_source.fetch_days(
                ['2026-04-01'], account_key='acc', provider='TQKQ',
            )
            st_kq, _, _ = kq_res['2026-04-01']['TRADES']
            self.assertEqual(st_kq, 'UNAVAILABLE')

    def test_subprocess_worker_handles_empty_days_without_network(self) -> None:
        outcome = fetch_simnow_settlements_subprocess(
            user_id='219850',
            password='never-echoed-password',
            trading_days=(),
            python_executable=sys.executable,
            timeout_seconds=15.0,
        )
        self.assertTrue(outcome.get('ok'), outcome)
        self.assertEqual(outcome.get('days'), {})
        self.assertNotIn('never-echoed-password', json.dumps(outcome))

    def test_startup_history_source_builder_only_enables_for_real_simnow_port(self) -> None:
        class _Binding:
            def __init__(self, provider: str) -> None:
                self.provider = provider

        fake_port = object()
        self.assertIsNone(
            _build_history_source(
                _Binding('TQ_SIMNOW'),
                connection=fake_port,
                credentials='dummy',
                trading_days=('2026-04-01',),
                contracts=('SHFE.rb2605',),
            )
        )
        self.assertIsNone(
            _build_history_source(
                _Binding('TQKQ'),
                connection=fake_port,
                credentials='dummy',
                trading_days=('2026-04-01',),
                contracts=('SHFE.rb2605',),
            )
        )
        real_port_stub = SimNowDsvPort.__new__(SimNowDsvPort)
        source = _build_history_source(
            _Binding('TQ_SIMNOW'),
            connection=real_port_stub,
            credentials='dummy',
            trading_days=('2026-04-01',),
            contracts=('SHFE.rb2605',),
        )
        self.assertIsInstance(source, SimNowCtpHistorySource)

    def test_ctp_settlement_module_is_strictly_read_only(self) -> None:
        source_path = Path(__file__).resolve().parents[1] / 'src/online_trader/gateway/ctp_settlement.py'
        text = source_path.read_text(encoding='utf-8')
        tree = ast.parse(text)
        forbidden_identifiers = {
            'ReqOrderInsert',
            'ReqOrderAction',
            'ReqSettlementInfoConfirm',
            'ControlServer',
        }
        referenced_identifiers: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                referenced_identifiers.add(node.id)
            elif isinstance(node, ast.Attribute):
                referenced_identifiers.add(node.attr)
        self.assertTrue(
            referenced_identifiers.isdisjoint(forbidden_identifiers),
            f'Forbidden identifiers found in ctp_settlement.py: {referenced_identifiers & forbidden_identifiers}',
        )
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module)
        for forbidden_prefix in ('tqsdk', 'online_trader.dsv_runtime', 'online_trader.dsv_storage', 'online_trader.kernel'):
            self.assertFalse(
                any(mod == forbidden_prefix or mod.startswith(forbidden_prefix + '.') for mod in imported_modules),
                f'Forbidden import {forbidden_prefix} found in ctp_settlement.py',
            )


if __name__ == '__main__':
    unittest.main()
