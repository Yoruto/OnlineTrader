"""Public Owner scenarios for shared close capacity and cancellation liveness."""

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest

from online_trader.dsv_runtime.controller import ExplicitOrderController
from online_trader.dsv_runtime.execution_planner import plan_excess_cancellations
from online_trader.dsv_runtime.order_risk import order_risk
from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
from online_trader.dsv_runtime.standalone_projection import _exit_wait_reason
from online_trader.dsv_storage.journal import Journal
from online_trader.scheduling.calendar import TradingCalendar
from online_trader.transport.status_client import StatusClient
from qa.target_owner.offline_runtime import OfflineTargetRuntime
from test_account_convergence import CONTRACT, DAY, _offline_frame, _order_fact


def _epoch_ns(iso_utc: str) -> int:
    return int(datetime.fromisoformat(iso_utc.replace('Z', '+00:00')).timestamp()) * 1_000_000_000


def _shfe_calendar_record(contract_id: str) -> dict:
    return {
        'schema_version': 'TRADING_CALENDAR/1',
        'calendar_id': 'test-shfe-calendar',
        'calendar_version': '1',
        'coverage_from_utc': '2026-11-12T00:00:00Z',
        'coverage_to_utc': '2026-11-16T08:00:00Z',
        'complete': True,
        'contracts': [{
            'contract_id': contract_id,
            'sessions': [
                {
                    'session_id': 'thu-day',
                    'trading_day': '2026-11-12',
                    'open_utc': '2026-11-12T01:00:00Z',
                    'close_utc': '2026-11-12T07:00:00Z',
                    'is_opening_session': True,
                    'force_close_at_end': True,
                },
                {
                    'session_id': 'thu-night',
                    'trading_day': '2026-11-13',
                    'open_utc': '2026-11-12T13:00:00Z',
                    'close_utc': '2026-11-12T18:30:00Z',
                    'is_opening_session': True,
                    'force_close_at_end': False,
                },
                {
                    'session_id': 'fri-day',
                    'trading_day': '2026-11-13',
                    'open_utc': '2026-11-13T01:00:00Z',
                    'close_utc': '2026-11-13T07:00:00Z',
                    'is_opening_session': False,
                    'force_close_at_end': True,
                },
                {
                    'session_id': 'fri-night',
                    'trading_day': '2026-11-16',
                    'open_utc': '2026-11-13T13:00:00Z',
                    'close_utc': '2026-11-13T18:30:00Z',
                    'is_opening_session': True,
                    'force_close_at_end': False,
                },
                {
                    'session_id': 'mon-day',
                    'trading_day': '2026-11-16',
                    'open_utc': '2026-11-16T01:00:00Z',
                    'close_utc': '2026-11-16T07:00:00Z',
                    'is_opening_session': False,
                    'force_close_at_end': True,
                },
            ],
        }],
    }


class OrderExecutionInvariants(unittest.TestCase):
    @contextmanager
    def _started_owner(self, root):
        with OfflineTargetRuntime(Path(root) / 'runtime') as runtime:
            client = StatusClient(runtime.pipe, timeout=5)
            runtime.submit(_offline_frame(1, last='1050'))
            self._view(client, lambda view: view['connection']['synchronized'])
            result = client.command(
                'ARM_ENTRIES', {'scope_type': 'ACCOUNT', 'scope_ids': []},
                {'authority_policy_id': 'target-authority-current-boot',
                 'rule_set_id': 'DSV_TARGET_EXECUTION', 'config_revision': '1'},
                expected_config_revision='1',
            )
            self.assertEqual(result['status'], 'SUCCEEDED')
            yield runtime, client

    def _view(self, client, condition):
        deadline = monotonic() + 5
        view = client.workbench()
        while monotonic() < deadline:
            if condition(view):
                return view
            view = client.workbench()
        self.fail(f'Workbench did not observe the expected state: {view}')

    def test_non_crossing_external_close_and_frozen_quantity_share_one_budget(self):
        # A working external close of two with flat target cannot be duplicated.
        # A synchronized frozen count of two reflects that same active order.
        # A third frozen lot without an identified order takes one more lot of capacity.
        external = {
            'native_order_id': 'external-2', 'contract_id': CONTRACT,
            'direction': 'SELL', 'native_offset': 'CLOSE', 'volume_left': 2, 'limit_price': '1050',
        }
        for frozen, expected in ((0, 3), (2, 3), (3, 2), (5, 0)):
            with self.subTest(frozen=frozen), TemporaryDirectory() as root:
                with self._started_owner(root) as (runtime, client):
                    frame = _offline_frame(2, long_qty=5, last='1050', non_strategy_orders=[external])
                    frame['market'][0]['long_frozen_qty'] = frozen
                    runtime.submit(frame)
                    self._view(client, lambda view: bool(runtime.adapter.cancellations))
                    self.assertEqual(runtime.adapter.cancellations[0]['native_order_id'], 'external-2')
                    orders = runtime.adapter.orders
                    self.assertEqual([(r['direction'], r['native_offset'], r['quantity']) for r in orders],
                                     [('SELL', 'CLOSE', expected)] if expected else [])

    def test_unidentified_newer_convergence_close_does_not_hide_older_cancellable_close(self):
        with TemporaryDirectory() as root:
            with self._started_owner(root) as (runtime, client):
                runtime.submit(_offline_frame(2, long_qty=2, last='1050'))
                first = self._view(client, lambda view: len(view['orders']) == 1)['orders'][0]
                first_id = first['child_order_id']

                # An independent account event adds 2 lots while the first close is still working.
                # The second close enters the SDK but its response is unknown.
                runtime.adapter.fail_send = True
                acknowledged = _order_fact(first_id, 'broker-first', CONTRACT, 'SELL', 'CLOSE', 2,
                                           status='ALIVE', filled=0)
                grown = _offline_frame(3, long_qty=4, last='1050', facts=[acknowledged])
                grown['sync_orders'] = [first_id]
                runtime.submit(grown)
                view = self._view(client, lambda v: any(o['send_state'] == 'UNKNOWN' for o in v['orders']))
                self.assertEqual(len(view['orders']), 2)

                # The account then decreases to 2 while both orders potentially remain.
                # The newer order cannot be cancelled without identity. Cancel the older one.
                runtime.adapter.fail_send = False
                reduced = _offline_frame(4, long_qty=2, last='1050')
                reduced['sync_orders'] = [first_id]
                runtime.submit(reduced)
                self._view(client, lambda view: bool(runtime.adapter.cancellations))
                self.assertEqual([req['child_order_id'] for req in runtime.adapter.cancellations], [first_id])
                self.assertEqual(len(runtime.adapter.orders), 2)

    def test_external_close_today_reserves_new_and_old_position_buckets_by_proved_order_day(self):
        contract = 'SHFE.ag2702'
        external = {
            'native_order_id': 'unclassified-day-close', 'contract_id': contract,
            'direction': 'SELL', 'native_offset': 'CLOSETODAY', 'volume_left': 2, 'limit_price': '1050',
        }
        # A current order claims only the today bucket. A prior-day order could
        # still claim two historical lots, so convergence emits CLOSE 1 on round 1
        # and CLOSETODAY 1 on round 2 after the first order is acknowledged.
        # Unknown day claims either bucket.
        variations = (
            ('2026-11-13', [('CLOSE', 3)], None),
            ('2026-11-12', [('CLOSE', 1)], [('CLOSE', 1), ('CLOSETODAY', 1)]),
            (None, [('CLOSE', 1)], None),
        )
        for trading_day, round1_expected, round2_expected in variations:
            with self.subTest(trading_day=trading_day), TemporaryDirectory() as root:
                order = external | {'trading_day': trading_day} if trading_day else external
                with self._started_owner(root) as (runtime, client):
                    frame = _offline_frame(2, last='1050', non_strategy_orders=[order])
                    unconfigured = frame['market'][0] | {
                        'contract_id': contract, 'long_qty': 4, 'long_today': 1, 'long_historical': 3,
                        'external_active_orders': True,
                    }
                    frame['unconfigured_markets'] = [unconfigured]
                    runtime.submit(frame)
                    self._view(client, lambda view: bool(runtime.adapter.cancellations))
                    sends = [(r['native_offset'], r['quantity']) for r in runtime.adapter.orders
                             if r['contract_id'] == contract]
                    self.assertEqual(sends, round1_expected)

                    if round2_expected is not None:
                        first_id = runtime.adapter.orders[0]['child_order_id']
                        acknowledged = _order_fact(
                            first_id, 'broker-shfe-hist', contract, 'SELL', 'CLOSE', 1,
                            status='ALIVE', filled=0,
                        )
                        frame2 = _offline_frame(3, last='1050', facts=[acknowledged], non_strategy_orders=[order])
                        frame2['sync_orders'] = [first_id]
                        frame2['unconfigured_markets'] = [unconfigured]
                        runtime.submit(frame2)
                        self._view(
                            client,
                            lambda view: len([r for r in runtime.adapter.orders if r['contract_id'] == contract]) == 2,
                        )
                        sends2 = [(r['native_offset'], r['quantity']) for r in runtime.adapter.orders
                                  if r['contract_id'] == contract]
                        self.assertEqual(sends2, round2_expected)

    def test_sync_missing_in_flight_cancel_does_not_mask_ready_order_in_owner(self):
        with TemporaryDirectory() as root:
            with self._started_owner(root) as (runtime, client):
                # Round 2: 2 lots long -> first convergence close A (2 lots).
                runtime.submit(_offline_frame(2, long_qty=2, last='1050'))
                first = self._view(client, lambda view: len(view['orders']) == 1)['orders'][0]
                first_id = first['child_order_id']

                # Round 3: A acknowledged ALIVE, long grows to 4 -> second close B (2 lots).
                ack_a = _order_fact(first_id, 'broker-a', CONTRACT, 'SELL', 'CLOSE', 2, status='ALIVE', filled=0)
                f3 = _offline_frame(3, long_qty=4, last='1050', facts=[ack_a])
                f3['sync_orders'] = [first_id]
                runtime.submit(f3)
                view3 = self._view(client, lambda view: len(view['orders']) == 2)
                second_id = next(o['child_order_id'] for o in view3['orders'] if o['child_order_id'] != first_id)

                # Round 4: both A and B are ALIVE, long drops to 2 -> B is selected to cancel (in-flight).
                ack_b = _order_fact(second_id, 'broker-b', CONTRACT, 'SELL', 'CLOSE', 2, status='ALIVE', filled=0)
                f4 = _offline_frame(4, long_qty=2, last='1050', facts=[ack_b])
                f4['sync_orders'] = [first_id, second_id]
                runtime.submit(f4)
                self._view(
                    client,
                    lambda view: any(
                        o['child_order_id'] == second_id and o['cancel_status'] in {'CALL_RETURNED', 'UNKNOWN'}
                        for o in view['orders']
                    ),
                )
                self.assertEqual([req['child_order_id'] for req in runtime.adapter.cancellations], [second_id])

                # Round 5: disconnect -> Round 6: reconnect where A is synced ALIVE but B is missing
                # from broker order sync (so B enters sync_pending_by_contract).
                # B must keep its reservation and not be retried, and MUST NOT mask cancelling A.
                f5 = _offline_frame(5, long_qty=2, last='1050')
                f5['synchronized'] = False
                runtime.submit(f5)
                self._view(client, lambda view: not view['connection']['synchronized'])

                f6 = _offline_frame(6, long_qty=2, last='1050', facts=[ack_a])
                f6['sync_orders'] = [first_id]
                runtime.submit(f6)
                self._view(
                    client,
                    lambda view: any(req['child_order_id'] == first_id for req in runtime.adapter.cancellations),
                )
                self.assertEqual(
                    [req['child_order_id'] for req in runtime.adapter.cancellations],
                    [second_id, first_id],
                )

    def test_cancel_coverage_requires_synced_alive_retryable_in_flight_order(self):
        ready_a = {
            'child_order_id': 'order-a', 'contract_id': CONTRACT, 'original_qty': 5, 'filled_qty': 0,
            'send_state': 'NATIVE_SEEN', 'native_id': 'nat-a', 'broker_state': 'ALIVE',
            'cancel_status': None, 'terminal_confirmed': False,
        }
        in_flight_b = {
            'child_order_id': 'order-b', 'contract_id': CONTRACT, 'original_qty': 5, 'filled_qty': 0,
            'send_state': 'NATIVE_SEEN', 'native_id': 'nat-b', 'broker_state': 'ALIVE',
            'cancel_status': 'UNKNOWN', 'cancel_attempt': 1, 'terminal_confirmed': False,
        }
        unconfirmed_b = {
            'child_order_id': 'order-b-unconfirmed', 'contract_id': CONTRACT, 'original_qty': 5, 'filled_qty': 0,
            'send_state': 'CALL_RETURNED', 'local_order_id': 'loc-b', 'native_id': None, 'broker_state': None,
            'cancel_status': 'UNKNOWN', 'cancel_attempt': 1, 'terminal_confirmed': False,
        }

        # Synced + ALIVE IN_FLIGHT covers excess (5) -> A is not cancelled.
        synced_risk = order_risk(in_flight_b, sync_missing=False)
        self.assertTrue(synced_risk.cancel_retry_eligible)
        self.assertEqual(synced_risk.cancel_coverage_qty, 5)
        self.assertEqual(
            plan_excess_cancellations(
                [ready_a, in_flight_b], excess_qty=5, allow_cancel=True,
                request=lambda o: {'kind': 'CANCEL', 'child_order_id': o['child_order_id']},
            ),
            [],
        )

        # Sync-missing IN_FLIGHT keeps reservation_qty=5, loses retry eligibility and coverage -> A is cancelled.
        missing_risk = order_risk(in_flight_b, sync_missing=True)
        self.assertEqual(missing_risk.reservation_qty, 5)
        self.assertFalse(missing_risk.cancel_retry_eligible)
        self.assertEqual(missing_risk.cancel_coverage_qty, 0)
        self.assertEqual(
            plan_excess_cancellations(
                [ready_a, in_flight_b], excess_qty=5, allow_cancel=True,
                sync_missing_ids={'order-b'},
                request=lambda o: {'kind': 'CANCEL', 'child_order_id': o['child_order_id']},
            ),
            [{'kind': 'CANCEL', 'child_order_id': 'order-a'}],
        )

        # CALL_RETURNED without broker ALIVE keeps reservation_qty=5, cannot be retried or cover excess -> A cancelled.
        unconfirmed_risk = order_risk(unconfirmed_b, sync_missing=False)
        self.assertEqual(unconfirmed_risk.reservation_qty, 5)
        self.assertFalse(unconfirmed_risk.cancel_retry_eligible)
        self.assertEqual(unconfirmed_risk.cancel_coverage_qty, 0)
        self.assertEqual(
            plan_excess_cancellations(
                [ready_a, unconfirmed_b], excess_qty=5, allow_cancel=True,
                request=lambda o: {'kind': 'CANCEL', 'child_order_id': o['child_order_id']},
            ),
            [{'kind': 'CANCEL', 'child_order_id': 'order-a'}],
        )

        # Freshly retried order (transitioned to SEND_POSSIBLE in this round) still covers excess this round.
        freshly_retried_b = in_flight_b | {'cancel_status': 'SEND_POSSIBLE', 'cancel_attempt': 2}
        self.assertEqual(order_risk(freshly_retried_b).cancel_coverage_qty, 0)
        self.assertEqual(
            plan_excess_cancellations(
                [ready_a, freshly_retried_b], excess_qty=5, allow_cancel=True,
                prepared_cancel_ids={'order-b'},
                request=lambda o: {'kind': 'CANCEL', 'child_order_id': o['child_order_id']},
            ),
            [],
        )

    def test_stopped_protective_exit_surfaces_external_order_price_conflict_without_auto_cancel(self):
        with TemporaryDirectory() as root:
            scope = {'account_key': 'acct', 'provider': 'sim', 'trading_day': DAY}
            position = {
                'id': 'pos-1', 'contract_id': CONTRACT, 'direction': 'LONG',
                'quantity': 2, 'owned': 2, 'entry_filled': 2, 'exit_target': 0,
                'exit_revision': 1, 'entry_stopped': True, 'preserve_open_on_stop': False,
                'rollback_exit': {'reason': 'STOP_LOSS'}, 'children': [], 'lots': [],
                'fills': [{
                    'trade_key': ['t-1'], 'contract_id': CONTRACT, 'direction': 'LONG',
                    'effect': 'OPEN', 'native_offset': 'OPEN', 'trading_day': DAY, 'fill_day': DAY,
                    'event_seq': 1, 'quantity': 2, 'price': '1040',
                }],
            }
            row = {'position': position, 'detached_positions': [], 'native_conflicts': []}
            state = {
                'running': False,
                'trading_day': DAY,
                'orders': {},
                'retired_positions': {},
                'symbols': {CONTRACT: row},
            }
            journal = Journal(Path(root) / 'journal.sqlite', scope, state)
            try:
                controller = ExplicitOrderController(scope, journal, None)
                crossing_external = {
                    'native_order_id': 'ext-buy-1', 'contract_id': CONTRACT,
                    'direction': 'BUY', 'native_offset': 'OPEN', 'volume_left': 1, 'limit_price': '1050',
                }
                market = {
                    'contract_id': CONTRACT,
                    'allow_protective_exit': True,
                    'allow_cancel': True,
                    'market_permission': {'can_close': True, 'can_cancel': True, 'continuous_matching': True},
                    'long_qty': 2, 'short_qty': 0, 'long_today': 2, 'long_historical': 0,
                    'position_known': True,
                    'tick': {
                        'native_time': f'{DAY}T01:10:02Z', 'last': '1050', 'bid1': '1050', 'ask1': '1051',
                        'tick_size': '1', 'lower_limit': '900', 'upper_limit': '1200',
                    },
                    'external_order_reservations': [crossing_external],
                }
                effects = controller.plan_priced_effects(state, row, market, wall_time=100.0, only='REDUCE')
                self.assertEqual(effects, [])
                self.assertEqual(position['execution_reason'], 'EXTERNAL_ORDER_PRICE_CONFLICT')
                projection = controller.target_projection(state, row)
                self.assertEqual(projection['status'], 'BLOCKED')
                self.assertEqual(projection['reason'], 'EXTERNAL_ORDER_PRICE_CONFLICT')
                self.assertEqual(_exit_wait_reason(row, position, projection), 'EXTERNAL_ORDER_PRICE_CONFLICT')
            finally:
                journal.close()


class SdkExternalOrderTradingDayTests(unittest.TestCase):
    def _adapter(self, *, configured_contracts=(), calendar=None, unconfigured_calendars=None):
        adapter = object.__new__(DsvSdkAdapter)
        adapter.owner_mode = 'STANDALONE'
        adapter._legacy_native_orders = set()
        adapter.contracts = tuple(configured_contracts)
        adapter.calendar = calendar
        adapter._unconfigured_calendars = dict(unconfigured_calendars or {})
        return adapter

    @staticmethod
    def _native_order(exchange_id, instrument_id, *, offset='CLOSETODAY', insert_date_time=None):
        return SimpleNamespace(
            exchange_id=exchange_id,
            instrument_id=instrument_id,
            status='ALIVE',
            volume_left=2,
            direction='SELL',
            offset=offset,
            limit_price=1050.0,
            insert_date_time=insert_date_time,
        )

    def test_collect_non_strategy_orders_derives_trading_day_from_calendar_and_handles_missing_evidence(self):
        contract = 'SHFE.ag2702'
        calendar = TradingCalendar.from_record(_shfe_calendar_record(contract))
        adapter = self._adapter(configured_contracts=(contract,), calendar=calendar)

        orders = {
            # Night session on Thursday 21:05 Beijing -> Friday trading day 2026-11-13 (not calendar date 11-12).
            'ext-night': self._native_order('SHFE', 'ag2702', insert_date_time=_epoch_ns('2026-11-12T13:05:00Z')),
            # Friday night session 21:05 Beijing -> Monday trading day 2026-11-16.
            'ext-fri-night': self._native_order('SHFE', 'ag2702', insert_date_time=_epoch_ns('2026-11-13T13:05:00Z')),
            # Prior trading day CLOSETODAY -> 2026-11-12 (historical bucket on 2026-11-13).
            'ext-prior-day': self._native_order('SHFE', 'ag2702', insert_date_time=_epoch_ns('2026-11-12T02:00:00Z')),
            # Missing insert_date_time -> no trading_day key (conservatively reserves both buckets).
            'ext-no-time': self._native_order('SHFE', 'ag2702', insert_date_time=None),
        }
        collected = {item['native_order_id']: item for item in adapter._collect_non_strategy_orders(orders, {})}
        self.assertEqual(collected['ext-night']['trading_day'], '2026-11-13')
        self.assertEqual(collected['ext-fri-night']['trading_day'], '2026-11-16')
        self.assertEqual(collected['ext-prior-day']['trading_day'], '2026-11-12')
        self.assertNotIn('trading_day', collected['ext-no-time'])

    def test_unconfigured_contract_calendar_missing_then_populated_recovers_trading_day(self):
        unconf_contract = 'SHFE.au2702'
        other_calendar = TradingCalendar.from_record(_shfe_calendar_record('SHFE.ag2702'))
        adapter = self._adapter(configured_contracts=('SHFE.ag2702',), calendar=other_calendar)
        orders = {
            'ext-unconf': self._native_order('SHFE', 'au2702', insert_date_time=_epoch_ns('2026-11-12T13:05:00Z')),
        }

        # Before calendar is built for unconfigured contract: must NOT mis-infer trading day.
        before = adapter._collect_non_strategy_orders(orders, {})
        self.assertEqual(len(before), 1)
        self.assertIsNone(before[0]['trading_day'])

        # Once full calendar is established for unconfigured contract: accurate trading day is recovered.
        adapter._unconfigured_calendars[unconf_contract] = TradingCalendar.from_record(
            _shfe_calendar_record(unconf_contract)
        )
        after = adapter._collect_non_strategy_orders(orders, {})
        self.assertEqual(len(after), 1)
        self.assertEqual(after[0]['trading_day'], '2026-11-13')


if __name__ == '__main__':
    unittest.main()
