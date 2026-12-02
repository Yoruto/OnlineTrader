"""Public Owner scenarios for shared close capacity and cancellation liveness."""

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest

from online_trader.transport.status_client import StatusClient
from qa.target_owner.offline_runtime import OfflineTargetRuntime
from test_account_convergence import CONTRACT, _offline_frame, _order_fact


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
        # still claim two historical lots. Unknown day claims either bucket.
        variations = (
            ('2026-11-13', [('CLOSE', 3)]),
            ('2026-11-12', [('CLOSE', 1), ('CLOSETODAY', 1)]),
            (None, [('CLOSE', 1)]),
        )
        for trading_day, expected in variations:
            with self.subTest(trading_day=trading_day), TemporaryDirectory() as root:
                order = external | {'trading_day': trading_day} if trading_day else external
                with self._started_owner(root) as (runtime, client):
                    frame = _offline_frame(2, last='1050', non_strategy_orders=[order])
                    frame['unconfigured_markets'] = [frame['market'][0] | {
                        'contract_id': contract, 'long_qty': 4, 'long_today': 1, 'long_historical': 3,
                        'external_active_orders': True,
                    }]
                    runtime.submit(frame)
                    self._view(client, lambda view: bool(runtime.adapter.cancellations))
                    sends = [(r['native_offset'], r['quantity']) for r in runtime.adapter.orders
                             if r['contract_id'] == contract]
                    self.assertCountEqual(sends, expected)


if __name__ == '__main__':
    unittest.main()
