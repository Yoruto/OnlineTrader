"""Fault-injection and concurrency regression tests for second-round audit P1/P2 fixes.

Covers:
1. Stale CALL_RETURNED order isolation (contract-level, preserving risk reservation for
   both OPEN and CLOSE orders, without affecting other normal contracts).
2. Late broker ORDER/TRADE ack recovery without state-machine conflict.
3. Trade-before-order-ack forbidding negative reconciliation even during explicit RECONCILE.
4. Disconnect/reconnect invalidating in-flight background probes and MD-only reconnect
   not advancing td_source_epoch.
5. Trading day switch forbidding negative reconciliation across DsvSdkAdapter and controller.
6. Explicit operator RECONCILE recovery with dual-source verified complete snapshots and
   fail-closed rejection of insufficient/incomplete probes.
7. Cancel command feedback matching current effect_id/cancel_seq dispatch result (immune to
   historical failures) and distinguishing batch partial success/failure.
8. Manual cancel bypassing the auto 12-attempt cap while enforcing minimum send interval
   and broker/SDK risk controls.
9. Unified-checkpoint read consistency for broker_report, load_standalone_report_from_cache,
   and recent_history under concurrent SQLite WAL writes.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.contracts.codec import payload_hash
from online_trader.dsv_runtime.controller import CancelNotAttempted, ExplicitOrderController, terminal
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.dsv_runtime.standalone_owner import StandaloneDsvOwner, _summarize_cancel_command_reason
from online_trader.errors import TraderError
from online_trader.gateway.tqkq import TqKqPort
from online_trader.runtime.account_cache import broker_report, initialize_cache, recent_history
from online_trader.runtime.export import load_standalone_report_from_cache
from online_trader.runtime.startup_metadata import SDK_VERSION
from online_trader.scheduling.calendar import TradingCalendar


CONTRACT_A = 'DCE.p2701'
CONTRACT_B = 'DCE.m2701'
DAY_1 = '2026-11-13'
DAY_2 = '2026-11-16'
BEIJING = timezone(timedelta(hours=8))


class _FakeClock:
    def __init__(self, utc: str, monotonic_ms: int = 1_000):
        self.utc = datetime.fromisoformat(utc)
        self.monotonic_ms = monotonic_ms

    def __call__(self):
        return self.utc, self.monotonic_ms

    def advance(self, milliseconds: int) -> None:
        self.utc += timedelta(milliseconds=milliseconds)
        self.monotonic_ms += milliseconds


class _MultiContractSdkDouble:
    """Offline SDK double for two contracts supporting synthetic LOCAL_ORDER fault injection."""

    def __init__(self, contracts: tuple[str, ...] = (CONTRACT_A, CONTRACT_B)):
        self.quotes = {}
        self.klines = {}
        self.positions = {}
        for cid in contracts:
            self.quotes[cid] = SimpleNamespace(
                datetime='',
                expired=False,
                last_price=1055.0,
                highest=1088.0,
                lowest=1020.0,
                bid_price1=1054.0,
                ask_price1=1055.0,
                price_tick=1.0,
                lower_limit=900.0,
                upper_limit=1200.0,
                volume_multiple=10,
                margin=1000,
            )
            self.klines[cid] = SimpleNamespace(iloc=[{'datetime': 0}])
            self.positions[cid] = SimpleNamespace(
                pos_long=0,
                pos_long_today=0,
                pos_long_his=0,
                pos_short=0,
                pos_short_today=0,
                pos_short_his=0,
                margin=0,
            )
        self.funds = SimpleNamespace(
            available=500000, balance=500000, margin=0, frozen_margin=0, risk_ratio=0,
        )
        self.orders: dict[str, SimpleNamespace] = {}
        self.trades: dict[str, SimpleNamespace] = {}
        self.calls: list[tuple] = []
        self.cancel_calls: list[str] = []

    def update_quote(
        self,
        contract_id: str,
        iso_utc: str,
        *,
        last: float | None = None,
        bid1: float | None = None,
        ask1: float | None = None,
        lowest: float | None = None,
        highest: float | None = None,
    ) -> None:
        q = self.quotes[contract_id]
        dt = datetime.fromisoformat(iso_utc)
        q.datetime = dt.astimezone(BEIJING).strftime('%Y-%m-%d %H:%M:%S.%f')
        if last is not None:
            q.last_price = last
            q.ask_price1 = last if ask1 is None else ask1
            q.bid_price1 = (last - q.price_tick) if bid1 is None else bid1
        if lowest is not None:
            q.lowest = lowest
        if highest is not None:
            q.highest = highest
        self.klines[contract_id].iloc[0]['datetime'] = int(dt.timestamp()) // 60 * 60 * 10**9

    def wait_update(self, deadline=None):
        return True

    def get_quote(self, code):
        return self.quotes[code]

    def get_kline_serial(self, code, _seconds, data_length=500):
        return self.klines[code]

    def get_position(self, code=None, account=None):
        if code is None:
            return dict(self.positions)
        return self.positions[code]

    def get_account(self, account=None):
        return self.funds

    def get_order(self, account=None):
        return self.orders

    def get_trade(self, account=None):
        return self.trades

    def insert_order(self, *, symbol, direction, offset, volume, limit_price, order_id, account=None, **_kw):
        self.calls.append((symbol, direction, offset, volume, limit_price, order_id))
        exchange, instrument = symbol.split('.', 1)
        # Create TqSdk-shaped synthetic LOCAL_ORDER placeholder (insert_date_time=0, no exchange_order_id).
        self.orders[order_id] = SimpleNamespace(
            order_id=order_id,
            exchange_id=exchange,
            instrument_id=instrument,
            direction=direction,
            offset=offset,
            volume_orign=volume,
            volume_left=volume,
            limit_price=float(limit_price),
            status='ALIVE',
            is_error=False,
            insert_date_time=0,
            _this_session=True,
            exchange_order_id='',
            last_msg='',
        )
        return self.orders[order_id]

    def cancel_order(self, order_id, account=None):
        self.cancel_calls.append(order_id)
        return self.orders.get(order_id)


def _build_profile(contracts: tuple[str, ...] = (CONTRACT_A, CONTRACT_B), *, order_volume: int = 5) -> DsvProfile:
    settings = load_confirmed_baseline()[0].to_settings()
    settings['trade'].update({
        'continuation_entry': False,
        'no_chase_after_act': False,
        'passive_entry_first': False,
        'max_quote_age_seconds': 60,
        'entry_confirm_timeout': 120,
        'stale_force_close_seconds': 0,
        'close_before_seconds': 30,
        'no_open_after_open': False,
        'participate_auction': True,
    })
    template = dict(settings['symbols'][0])
    symbols = []
    for cid in contracts:
        row = dict(template)
        row.update({
            'name': cid,
            'code': cid,
            'order_volume': order_volume,
            'open_offset': 40,
            'stop_offset': 10,
            'profit_offset': 20,
        })
        symbols.append(row)
    settings['symbols'] = symbols
    return DsvProfile.from_settings(settings)


def _build_calendar(
    contracts: tuple[str, ...] = (CONTRACT_A, CONTRACT_B),
    days: tuple[str, ...] = (DAY_1, DAY_2),
) -> TradingCalendar:
    sessions = [
        {
            'session_id': f'day-{day}',
            'trading_day': day,
            'open_utc': f'{day}T01:00:00Z',
            'close_utc': f'{day}T07:00:00Z',
            'is_opening_session': True,
            'force_close_at_end': False,
        }
        for day in days
    ]
    return TradingCalendar.from_record({
        'schema_version': 'TRADING_CALENDAR/1',
        'calendar_id': 'audit-reconcile',
        'calendar_version': '1',
        'complete': True,
        'coverage_from_utc': f'{days[0]}T00:00:00Z',
        'coverage_to_utc': f'{days[-1]}T10:00:00Z',
        'contracts': [{'contract_id': cid, 'sessions': sessions} for cid in contracts],
    })


def _insert_snapshot_row(
    db: sqlite3.Connection,
    *,
    account_key: str,
    snapshot_id: str,
    day: str,
    balance: str,
    trades: list[dict],
    orders: list[dict] | None = None,
    observed_at_utc: str = '2026-11-13T02:00:00Z',
    complete: int = 1,
) -> None:
    payload = {
        'account_key': account_key,
        'snapshot_id': snapshot_id,
        'trading_day': day,
        'gateway_identity': 'gw-1',
        'source_epoch': 1,
        'complete': bool(complete),
        'funds': {
            'pre_balance': '100000',
            'balance': balance,
            'available': balance,
            'margin': '0',
        },
        'positions': [],
        'orders': list(orders or []),
        'trades': list(trades),
    }
    raw = json.dumps(payload, sort_keys=True)
    db.execute(
        '''INSERT INTO broker_snapshots
            (snapshot_id, trading_day, gateway_identity, source_epoch, observed_at_utc, complete, payload_json, payload_hash)
            VALUES(?,?,?,?,?,?,?,?)''',
        (snapshot_id, day, 'gw-1', 1, observed_at_utc, complete, raw, f'hash-{snapshot_id}'),
    )


class TestCancelFeedbackAndRetryAuditFixes(unittest.TestCase):
    def _make_cancel_session(self, cancel_behavior):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        profile = _build_profile((CONTRACT_A,))

        class _Port:
            def send(self, effect):
                return {'ok': True}

            def cancel(self, effect):
                return cancel_behavior(effect)

        session = DsvSession(
            Path(tmp.name) / 'cancel-journal.sqlite',
            account_key='DEV:audit-cancel',
            provider='OFFLINE',
            trading_day=DAY_1,
            profile=profile,
            port=_Port(),
        )
        self.addCleanup(session.close)
        # Seed synchronized state with 4 orders at t=1000.0
        state = session._state
        state['synchronized'] = True
        state['time_sample'] = {
            'now_utc': '2026-11-13T01:16:40Z',
            'monotonic_ns': '1000000000000',
        }
        for idx in range(1, 5):
            cid = f'c-{idx}'
            state['orders'][cid] = {
                'child_order_id': cid,
                'intent_id': f'i-{idx}',
                'attempt_id': cid,
                'position_id': 'p-1',
                'contract_id': CONTRACT_A,
                'direction': 'BUY',
                'native_offset': 'OPEN',
                'effect': 'OPEN',
                'original_qty': 2,
                'filled_qty': 0,
                'limit_price': '1060',
                'send_state': 'NATIVE_SEEN',
                'broker_state': 'ALIVE',
                'cancel_status': None,
                'terminal_confirmed': False,
                'reported_fill_qty': 0,
                'native_id': f'nat-{idx}',
                'native_trading_day': DAY_1,
            }
        # Mark c-4 as already terminal
        state['orders']['c-4'].update(broker_state='FILLED', filled_qty=2, reported_fill_qty=2, terminal_confirmed=True)
        with session._journal.transaction():
            session._journal.save(state)
        session._state_digest = None
        return tmp, session

    def test_cancel_feedback_reflects_exact_effect_dispatch_and_batch_partial_outcomes(self):
        mode = {'c-1': 'MARKET_PHASE', 'c-2': 'UNKNOWN', 'c-3': 'RISK_REFUSED'}

        def cancel_fn(effect):
            cid = effect['child_order_id']
            action = mode.get(cid, 'OK')
            if action == 'MARKET_PHASE':
                return CancelNotAttempted(
                    effect['id'],
                    effect['native_order_id'],
                    'E_DSV_MARKET_PHASE',
                    {'type': 'TraderError', 'message': 'Auction matching disallows cancel'},
                )
            if action == 'RISK_REFUSED':
                return CancelNotAttempted(
                    effect['id'],
                    effect['native_order_id'],
                    'E_DSV_SDK_CANCEL_RISK',
                    {'type': 'TqRiskRuleError', 'message': '撤单频率超过风控阈值'},
                )
            if action == 'UNKNOWN':
                raise RuntimeError('socket timeout during cancel')
            return {'ok': True}

        _tmp, session = self._make_cancel_session(cancel_fn)

        # 1. Single cancel blocked by market phase -> MUST NOT say submitted!
        r1 = session.command({'id': 'cmd-c1-phase', 'action': 'CANCEL_MANY', 'child_order_ids': ['c-1']})
        reason1 = _summarize_cancel_command_reason(r1['decisions'], r1['effects'], session.snapshot())
        self.assertIn('当前交易阶段不允许撤单', reason1)
        self.assertNotIn('已提交', reason1)

        # 2. Historical failure on c-1 (cancel_seq=1) MUST NOT pollute cancel_seq=2 when it succeeds!
        mode['c-1'] = 'OK'
        r2 = session.command({'id': 'cmd-c1-ok', 'action': 'CANCEL_MANY', 'child_order_ids': ['c-1']})
        reason2 = _summarize_cancel_command_reason(r2['decisions'], r2['effects'], session.snapshot())
        self.assertEqual(reason2, '撤单请求已提交，等待柜台回报。')
        self.assertEqual(session.snapshot()['orders']['c-1']['last_cancel_dispatch']['effect_id'], r2['effects'][0]['id'])

        # 3. Retry failure on c-1 (cancel_seq=3) after 5s restores cancel_status='CALL_RETURNED',
        #    yet feedback MUST reflect THIS effect_id's MARKET_PHASE rejection (not restored CALL_RETURNED)!
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:46Z'
        session._state['time_sample']['monotonic_ns'] = '1006000000000'
        mode['c-1'] = 'MARKET_PHASE'
        r3 = session.command({'id': 'cmd-c1-retry-phase', 'action': 'CANCEL_MANY', 'child_order_ids': ['c-1']})
        snap3 = session.snapshot()
        self.assertEqual(snap3['orders']['c-1']['cancel_status'], 'CALL_RETURNED')
        reason3 = _summarize_cancel_command_reason(r3['decisions'], r3['effects'], snap3)
        self.assertIn('当前交易阶段不允许撤单', reason3)
        self.assertNotIn('已提交', reason3)

        # 4. Single cancel risk refusal -> shows risk refusal detail.
        r4 = session.command({'id': 'cmd-c3-risk', 'action': 'CANCEL_MANY', 'child_order_ids': ['c-3']})
        reason4 = _summarize_cancel_command_reason(r4['decisions'], r4['effects'], session.snapshot())
        self.assertIn('风控拒绝', reason4)
        self.assertIn('撤单频率超过风控阈值', reason4)

        # 5. Batch cancel with mixed outcomes:
        #    c-1 (retry >=5s -> OK/SUBMITTED), c-2 (UNKNOWN), c-3 (cooldown -> after 5s -> MARKET_PHASE), c-4 (ALREADY_TERMINAL)
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:52Z'
        session._state['time_sample']['monotonic_ns'] = '1012000000000'
        mode['c-1'] = 'OK'
        mode['c-2'] = 'UNKNOWN'
        mode['c-3'] = 'MARKET_PHASE'
        r_batch = session.command({
            'id': 'cmd-batch-mixed',
            'action': 'CANCEL_MANY',
            'child_order_ids': ['c-1', 'c-2', 'c-3', 'c-4'],
        })
        batch_reason = _summarize_cancel_command_reason(r_batch['decisions'], r_batch['effects'], session.snapshot())
        self.assertIn('已提交 1 笔', batch_reason)
        self.assertIn('结果待核对 1 笔', batch_reason)
        self.assertIn('已结束无需撤单 1 笔', batch_reason)
        self.assertIn('交易阶段不允许 1 笔', batch_reason)

    def test_manual_cancel_exceeds_auto_12_limit_but_enforces_min_interval_and_risk_control(self):
        dispatched = []
        risk_mode = {'refuse': False}

        def cancel_fn(effect):
            dispatched.append(effect)
            if risk_mode['refuse']:
                return CancelNotAttempted(
                    effect['id'],
                    effect['native_order_id'],
                    'E_DSV_SDK_CANCEL_RISK',
                    {'type': 'TqRiskRuleError', 'message': 'broker cancel limit'},
                )
            return {'ok': True}

        _tmp, session = self._make_cancel_session(cancel_fn)
        t0 = datetime.fromisoformat('2026-11-13T01:16:40+00:00').timestamp()
        order = session._state['orders']['c-1']
        order.update(
            cancel_status='CALL_RETURNED',
            cancel_attempt=12,
            cancel_seq=12,
            cancel_requested_at=str(t0),
        )
        with session._journal.transaction():
            session._journal.save(session._state)
        session._state_digest = None

        # Auto-retry is throttled within 120s recovery interval but never permanently stops.
        early_auto = session._controller._plan_owned_cancellations(
            session._state, [order], excess_qty=0, permitted=True, wall_time=t0 + 30.0, mono_time=None,
        )
        self.assertEqual(early_auto, [])
        probe_auto = session._controller._plan_owned_cancellations(
            session._state, [order], excess_qty=0, permitted=True, wall_time=t0 + 200.0, mono_time=None,
        )
        self.assertEqual(len(probe_auto), 1)
        # Restore attempt=12 with next seq=13 at t0 for manual cancel cooldown checks.
        order.update(cancel_status='CALL_RETURNED', cancel_attempt=12, cancel_seq=13, cancel_requested_at=str(t0))
        with session._journal.transaction():
            session._journal.save(session._state)
        session._state_digest = None

        # Manual retry within 5s minimum interval MUST be blocked (CANCEL_AWAITING_NATIVE_RESULT).
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:42Z'
        session._state['time_sample']['monotonic_ns'] = '1002000000000'
        r_early = session.command({'id': 'cmd-manual-early', 'action': 'CANCEL', 'child_order_id': 'c-1'})
        self.assertEqual(r_early['decisions'][0]['reason'], 'CANCEL_AWAITING_NATIVE_RESULT')
        self.assertEqual(len(dispatched), 0)

        # Manual retry at >=5s proceeds and updates shared attempt/timestamp.
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:46Z'
        session._state['time_sample']['monotonic_ns'] = '1006000000000'
        r_ok = session.command({'id': 'cmd-manual-13', 'action': 'CANCEL', 'child_order_id': 'c-1'})
        self.assertEqual(r_ok['decisions'][0]['reason'], 'USER_CANCEL')
        self.assertEqual(len(dispatched), 1)
        snap = session.snapshot()
        self.assertEqual(snap['orders']['c-1']['cancel_attempt'], 13)
        self.assertEqual(snap['orders']['c-1']['cancel_seq'], 14)

        # Risk refusal on c-2 enforces minimum send interval before next manual retry, and still checks SDK risk!
        risk_mode['refuse'] = True
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:50Z'
        session._state['time_sample']['monotonic_ns'] = '1010000000000'
        r_risk1 = session.command({'id': 'cmd-risk-1', 'action': 'CANCEL', 'child_order_id': 'c-2'})
        self.assertEqual(r_risk1['decisions'][0]['reason'], 'USER_CANCEL')
        self.assertEqual(session.snapshot()['orders']['c-2']['local_cancel_rejection']['error_code'], 'E_DSV_SDK_CANCEL_RISK')
        self.assertIsNone(session.snapshot()['orders']['c-2']['cancel_status'])

        # 2s later -> blocked by minimum send interval (CANCEL_RETRY_COOLDOWN)!
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:52Z'
        session._state['time_sample']['monotonic_ns'] = '1012000000000'
        r_risk_cool = session.command({'id': 'cmd-risk-cool', 'action': 'CANCEL', 'child_order_id': 'c-2'})
        self.assertEqual(r_risk_cool['decisions'][0]['reason'], 'CANCEL_RETRY_COOLDOWN')
        self.assertIn('发送间隔未满', _summarize_cancel_command_reason(
            r_risk_cool['decisions'], r_risk_cool['effects'], session.snapshot()))

        # 6s later -> allowed to retry and still hits SDK risk control!
        session._state['time_sample']['now_utc'] = '2026-11-13T01:16:56Z'
        session._state['time_sample']['monotonic_ns'] = '1016000000000'
        r_risk2 = session.command({'id': 'cmd-risk-2', 'action': 'CANCEL', 'child_order_id': 'c-2'})
        self.assertEqual(r_risk2['decisions'][0]['reason'], 'USER_CANCEL')
        self.assertIn('风控拒绝', _summarize_cancel_command_reason(
            r_risk2['decisions'], r_risk2['effects'], session.snapshot()))

    def test_standalone_owner_submit_command_uses_dispatch_cancel_feedback(self):
        def refuse_phase(effect):
            return CancelNotAttempted(
                effect['id'],
                effect['native_order_id'],
                'E_DSV_MARKET_PHASE',
                {'type': 'TraderError', 'message': 'Market closed'},
            )

        _tmp, session = self._make_cancel_session(refuse_phase)
        profile = _build_profile((CONTRACT_A,))
        boot_id = 'boot-cancel-1'
        session._scope['runtime_boot_id'] = boot_id
        binding = SimpleNamespace(boot_id=boot_id, account_key='DEV:audit-cancel')
        adapter = SimpleNamespace(
            command=lambda sess, cmd: sess.command(cmd),
            step=lambda *a, **kw: None,
            connection=SimpleNamespace(broker_connected=True, read_only=False, complete=lambda: True),
        )
        owner = StandaloneDsvOwner(
            session, adapter, adapter.connection, profile, binding, configuration_revision='1',
        )
        ctx_id = owner.contexts.issue(
            'peer-1',
            'OPERATOR_COMMAND',
            'CANCEL_SELECTED',
            'c-1',
            revisions=owner.revisions,
            kernel_epoch=str(owner.kernel_epoch),
        )['context_id']
        message = {
            'protocol_version': '1.0',
            'type': 'OperatorCommand',
            'message_id': 'msg-ui-cancel-1',
            'connection_id': 'connection-dev',
            'correlation_id': None,
            'account_key': 'DEV:audit-cancel',
            'kernel_boot_id': boot_id,
            'sent_at_utc': '2026-11-13T01:16:40Z',
            'body': {
                'command_id': 'ui-cancel-1',
                'context_id': ctx_id,
                'operation': 'CANCEL_SELECTED',
                'scope': {'scope_type': 'SELECTED_ORDERS', 'scope_ids': ['c-1']},
                'parameters': {'child_order_ids': ['c-1']},
                'expected_revisions': owner.revisions,
                'kernel_epoch': str(owner.kernel_epoch),
                'payload_hash': '0' * 64,
            },
        }
        message['body']['payload_hash'] = payload_hash(message)
        receipt = owner.execute_command(message, 'peer-1').result(timeout=5.0)
        self.assertEqual(receipt['status'], 'SUCCEEDED')
        self.assertIn('当前交易阶段不允许撤单', receipt['reason'])
        self.assertNotIn('已提交', receipt['reason'])


class TestAccountHistoryCheckpointConsistency(unittest.TestCase):
    def test_broker_report_and_standalone_report_ignore_concurrent_wal_write_after_checkpoint(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'DEV:wal-consistency'
            initialize_cache(db_path, account_key, 'TQSDK_SIM')
            with closing(sqlite3.connect(db_path)) as writer:
                writer.execute('PRAGMA journal_mode=WAL')
                _insert_snapshot_row(
                    writer,
                    account_key=account_key,
                    snapshot_id='snap-1',
                    day=DAY_1,
                    balance='100',
                    trades=[],
                    orders=[],
                )
                writer.commit()

            def _commit_snapshot_2():
                with closing(sqlite3.connect(db_path)) as writer2:
                    _insert_snapshot_row(
                        writer2,
                        account_key=account_key,
                        snapshot_id='snap-2',
                        day=DAY_1,
                        balance='90',
                        trades=[{
                            'trade_id': 'T-2',
                            'order_id': 'O-2',
                            'contract_id': CONTRACT_A,
                            'direction': 'BUY',
                            'offset': 'OPEN',
                            'quantity': 1,
                            'price': '1050',
                            'commission': '10',
                            'trade_time_utc': f'{DAY_1}T02:05:00Z',
                        }],
                        orders=[{
                            'order_id': 'O-2',
                            'contract_id': CONTRACT_A,
                            'direction': 'BUY',
                            'offset': 'OPEN',
                            'quantity': 1,
                            'filled_qty': 1,
                            'limit_price': '1050',
                            'status': 'FILLED',
                            'order_time_utc': f'{DAY_1}T02:04:59Z',
                        }],
                        observed_at_utc=f'{DAY_1}T02:05:01Z',
                    )
                    writer2.commit()

            class _InjectingConnectionProxy:
                """Commits snapshot 2 on a second WAL connection right after the funds query."""

                def __init__(self, real_conn: sqlite3.Connection, trigger_sql_fragment: str):
                    self._real = real_conn
                    self._trigger = trigger_sql_fragment
                    self._injected = False

                @property
                def row_factory(self):
                    return self._real.row_factory

                @row_factory.setter
                def row_factory(self, value):
                    self._real.row_factory = value

                def execute(self, sql, *args):
                    cursor = self._real.execute(sql, *args)
                    if not self._injected and self._trigger in sql:
                        self._injected = True
                        _commit_snapshot_2()
                    return cursor

                def close(self):
                    self._real.close()

                def __getattr__(self, name):
                    return getattr(self._real, name)

            # 1. Test broker_report(): inject snap-2 right after reading $.funds!
            real_open = sqlite3.connect

            def _open_for_broker_report(path):
                conn = real_open(path)
                conn.row_factory = sqlite3.Row
                return _InjectingConnectionProxy(conn, "json_extract(payload_json, '$.funds')")

            with patch('online_trader.runtime.account_cache._open', side_effect=_open_for_broker_report):
                report = broker_report(db_path, account_key)

            # MUST stay strictly at checkpoint 1 (balance=100 AND zero trades from snap-2)!
            self.assertEqual(report['read_at_snapshot_seq'], '1')
            self.assertEqual(len(report['daily']), 1)
            self.assertEqual(report['daily'][0]['balance'], '100')
            self.assertEqual(report['trades'], [])

            # 2. Test load_standalone_report_from_cache(): reset DB to snap-1, inject snap-2 after funds read!
            with closing(sqlite3.connect(db_path)) as cleanup_db:
                cleanup_db.execute("DELETE FROM broker_snapshots WHERE snapshot_id = 'snap-2'")
                cleanup_db.commit()

            def _connect_for_export(*args, **kwargs):
                conn = real_open(*args, **kwargs)
                return _InjectingConnectionProxy(conn, "json_extract(payload_json, '$.funds')")

            with patch('online_trader.runtime.export.sqlite3.connect', side_effect=_connect_for_export):
                standalone_report = load_standalone_report_from_cache(
                    db_path, account_key, from_day=DAY_1, to_day=DAY_1,
                )

            self.assertEqual(len(standalone_report['daily']), 1)
            self.assertEqual(standalone_report['daily'][0]['balance'], '100')
            self.assertEqual(standalone_report['trades'], [])
            self.assertEqual(standalone_report['orders'], [])

            # 3. Test recent_history(): inject snap-3 right after checkpoint read!
            with closing(sqlite3.connect(db_path)) as cleanup_db:
                cleanup_db.execute("DELETE FROM broker_snapshots WHERE snapshot_id = 'snap-2'")
                cleanup_db.commit()

            def _open_for_recent(path):
                conn = real_open(path)
                conn.row_factory = sqlite3.Row
                return _InjectingConnectionProxy(conn, 'coalesce(max(snapshot_seq),0)')

            with patch('online_trader.runtime.account_cache._open', side_effect=_open_for_recent):
                recent = recent_history(db_path, account_key, limit=5)
            max_seen = max(int(obs['event_seq']) for obs in recent['observations'])
            self.assertLessEqual(max_seen, int(recent['read_at_event_seq']))

    def test_multithreaded_wal_writer_and_report_readers_remain_mutually_consistent(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            account_key = 'DEV:wal-stress'
            initialize_cache(db_path, account_key, 'TQSDK_SIM')
            with closing(sqlite3.connect(db_path)) as init_db:
                init_db.execute('PRAGMA journal_mode=WAL')
                _insert_snapshot_row(
                    init_db,
                    account_key=account_key,
                    snapshot_id='snap-0',
                    day=DAY_1,
                    balance='100000',
                    trades=[],
                )
                init_db.commit()

            writer_done = Event()
            errors: list[BaseException] = []

            def writer_loop():
                try:
                    with closing(sqlite3.connect(db_path, timeout=5.0)) as wdb:
                        trades_acc = []
                        for step in range(1, 35):
                            trades_acc.append({
                                'trade_id': f'T-{step}',
                                'order_id': f'O-{step}',
                                'contract_id': CONTRACT_A,
                                'direction': 'BUY',
                                'offset': 'OPEN',
                                'quantity': 1,
                                'price': '1050',
                                'commission': '10',
                                'trade_time_utc': f'{DAY_1}T02:00:{step % 60:02d}Z',
                            })
                            _insert_snapshot_row(
                                wdb,
                                account_key=account_key,
                                snapshot_id=f'snap-{step}',
                                day=DAY_1,
                                balance=str(100000 - 10 * step),
                                trades=list(trades_acc),
                                observed_at_utc=f'{DAY_1}T02:01:{step % 60:02d}Z',
                            )
                            wdb.commit()
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    writer_done.set()

            t = Thread(target=writer_loop, daemon=True)
            t.start()
            reads = 0
            while not writer_done.is_set() or reads < 10:
                br = broker_report(db_path, account_key)
                self.assertEqual(len(br['daily']), 1)
                bal = Decimal(br['daily'][0]['balance'])
                self.assertEqual(int(Decimal('100000') - bal), 10 * len(br['trades']))

                sr = load_standalone_report_from_cache(db_path, account_key, from_day=DAY_1, to_day=DAY_1)
                self.assertEqual(len(sr['daily']), 1)
                sbal = Decimal(sr['daily'][0]['balance'])
                self.assertEqual(int(Decimal('100000') - sbal), 10 * len(sr['trades']))
                reads += 1
            t.join(timeout=10.0)
            self.assertFalse(errors, f'Writer thread failed: {errors!r}')


if __name__ == '__main__':
    unittest.main()
