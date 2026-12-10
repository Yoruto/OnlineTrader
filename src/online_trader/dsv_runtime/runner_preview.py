"""Account statistics and convergence preview helpers for DsvSession."""

from __future__ import annotations

from decimal import Decimal

from online_trader.contracts.codec import content_hash
from online_trader.domain.values import decimal_text
from online_trader.dsv_runtime.market_permissions import infer_offline_market_permission
from online_trader.dsv_runtime.startup_inference import (
    summarize_today_trades,
)
from online_trader.dsv_runtime.target_execution import contract_pending_summary, account_position_target


class RunnerPreviewMixin:
    """Update account statistics and preview convergence without sending orders."""

    def _update_external_statistics(self, state, frame, day):
        for code, facts in frame.get('account_trade_statistics', {}).items():
            row = state['symbols'].get(code)
            if row is None:
                continue
            evidence = facts.get('evidence') or {}
            signature = content_hash([day, facts.get('today_trades'), evidence])
            if row.get('statistics_signature') == signature:
                continue
            row['statistics_signature'] = signature
            stats = summarize_today_trades(
                contract_id=code,
                spec=self._symbols[code],
                trade_settings=self._trade,
                trading_day=day,
                today_trades=facts.get('today_trades'),
            )
            row['trade_statistics_pending'] = bool(
                evidence.get('invalid_trade_count') or stats['unconfirmed_trade_count']
            )
            if row['trade_statistics_pending']:
                self._diag().emit(
                    'ACCOUNT_TRADE_STATISTICS_INCOMPLETE',
                    contract_id=code,
                    trading_day=day,
                    invalid_trade_count=int(evidence.get('invalid_trade_count') or 0),
                    unconfirmed_trade_count=stats['unconfirmed_trade_count'],
                )
                continue
            if row.get('statistics_day') != day:
                row['statistics_day'] = day
                row['target_count'] = int(stats['target_count'])
                row['net_loss'] = stats['net_loss']
                row['stop_streak'] = int(stats['stop_streak'])
                row['external_open_count'] = int(stats['external_open_count'])
                row['external_net_loss'] = stats['external_net_loss']
            else:
                row['target_count'] += int(stats['external_open_count']) - int(row.get('external_open_count', 0))
                row['net_loss'] = decimal_text(
                    Decimal(row['net_loss'])
                    + Decimal(stats['external_net_loss'])
                    - Decimal(row.get('external_net_loss', '0'))
                )
                row['external_open_count'] = int(stats['external_open_count'])
                row['external_net_loss'] = stats['external_net_loss']
            row['night_had_open_fill'] = bool(
                row.get('night_had_open_fill') or stats['night_had_open_fill']
            )
            if stats['day_stop']:
                row.update(day_stop=True, day_stop_reason=row.get('day_stop_reason') or stats['day_stop_reason'])
            self._diag().emit(
                'ACCOUNT_TRADE_STATISTICS_UPDATED',
                contract_id=code,
                trading_day=day,
                target_count=row['target_count'],
                net_loss=row['net_loss'],
                stop_streak=row['stop_streak'],
                day_stop=row['day_stop'],
            )

    @staticmethod
    def _compute_convergence_preview(state, configured_markets, unconfigured_markets, non_strategy_orders,
                                     *, wall_iso=None, clock_unverified=False):
        ext_contracts = {o['contract_id'] for o in (non_strategy_orders or ())}
        all_orders = list((state.get('orders') or {}).values())
        preview = {}
        for cid in sorted(configured_markets):
            m = configured_markets[cid]
            perm = m.get('market_permission') or infer_offline_market_permission(
                m, wall_iso, clock_unverified=clock_unverified)
            pos = state['symbols'][cid]['position']
            pos_orders = (
                [state['orders'][oid] for oid in pos.get('children', ()) if oid in state.get('orders', {})]
                if pos is not None else ()
            )
            t_long, t_short = account_position_target(pos, m, orders=pos_orders)
            a_long = int(m.get('long_qty') or 0)
            a_short = int(m.get('short_qty') or 0)
            ex_long = max(0, a_long - t_long)
            ex_short = max(0, a_short - t_short)
            def_long = max(0, t_long - a_long)
            def_short = max(0, t_short - a_short)
            pending = contract_pending_summary(all_orders, cid)
            has_ext = cid in ext_contracts
            if m.get('position_known') is False:
                st_name = 'DEFERRED_FACTS_INCOMPLETE'
                st_wait = 'POSITION_FACTS_UNAVAILABLE'
            elif ex_long or ex_short or has_ext:
                st_name = 'PREVIEW_NEEDS_CONVERGENCE'
                st_wait = perm.get('wait_reason')
            elif def_long or def_short or pending['open_long'] or pending['open_short']:
                st_name = 'OPENING' if pending['open_long'] or pending['open_short'] else 'PREVIEW_NEEDS_CONVERGENCE'
                st_wait = perm.get('wait_reason')
            elif pending['close_long'] or pending['close_short']:
                st_name = 'CONVERGING_FILL_PENDING'
                st_wait = None
            else:
                st_name = 'ALIGNED'
                st_wait = None
            preview[cid] = {
                'configured': True,
                'status': st_name,
                'wait_reason': st_wait,
                'failure_count': 0,
                'actual_long': a_long,
                'actual_short': a_short,
                'target_long': t_long,
                'target_short': t_short,
                'excess_long': ex_long,
                'excess_short': ex_short,
                'deficit_long': def_long,
                'deficit_short': def_short,
                'pending_open_long': pending['open_long'],
                'pending_open_short': pending['open_short'],
                'pending_close_long': pending['close_long'],
                'pending_close_short': pending['close_short'],
                'market_phase': perm.get('market_phase'),
                'evidence_state': perm.get('evidence_state'),
                'status_source': perm.get('status_source'),
                'continuous_matching': bool(perm.get('continuous_matching')),
                'can_open': bool(perm.get('can_open')),
                'can_close': bool(perm.get('can_close')),
                'can_cancel': bool(perm.get('can_cancel')),
            }
        for m in sorted(unconfigured_markets, key=lambda item: item['contract_id']):
            cid = m['contract_id']
            t_long, t_short = account_position_target(None, m)
            perm = m.get('market_permission') or infer_offline_market_permission(
                m, wall_iso, clock_unverified=clock_unverified)
            a_long = int(m.get('long_qty') or 0)
            a_short = int(m.get('short_qty') or 0)
            pending = contract_pending_summary(all_orders, cid)
            has_ext = cid in ext_contracts
            if m.get('position_known') is False:
                st_name = 'DEFERRED_FACTS_INCOMPLETE'
                st_wait = 'POSITION_FACTS_UNAVAILABLE'
            elif a_long != t_long or a_short != t_short or has_ext:
                st_name = 'PREVIEW_NEEDS_CONVERGENCE'
                st_wait = perm.get('wait_reason')
            elif pending['total_pending']:
                st_name = 'CONVERGING_FILL_PENDING'
                st_wait = None
            else:
                st_name = 'ALIGNED'
                st_wait = None
            preview[cid] = {
                'configured': False,
                'status': st_name,
                'wait_reason': st_wait,
                'failure_count': 0,
                'actual_long': a_long,
                'actual_short': a_short,
                'target_long': t_long,
                'target_short': t_short,
                'excess_long': max(0, a_long - t_long),
                'excess_short': max(0, a_short - t_short),
                'deficit_long': 0,
                'deficit_short': 0,
                'pending_open_long': pending['open_long'],
                'pending_open_short': pending['open_short'],
                'pending_close_long': pending['close_long'],
                'pending_close_short': pending['close_short'],
                'market_phase': perm.get('market_phase'),
                'evidence_state': perm.get('evidence_state'),
                'status_source': perm.get('status_source'),
                'continuous_matching': bool(perm.get('continuous_matching')),
                'can_open': bool(perm.get('can_open')),
                'can_close': bool(perm.get('can_close')),
                'can_cancel': bool(perm.get('can_cancel')),
            }
        return preview

    def _emit_convergence_diagnostics(self, statuses, events):
        diag = self._diag()
        deferred_active = set()
        for ev in events:
            if ev['event'] == 'CONVERGENCE_ACTION':
                payload = {k: v for k, v in ev.items() if k != 'event'}
                diag.emit('CONVERGENCE_ACTION', **payload)
            elif ev['event'] == 'CONVERGENCE_DEFERRED':
                key = ('convergence_defer', ev['contract_id'], ev.get('side', 'ALL'))
                deferred_active.add(key)
                diag.observe_block(
                    key,
                    active=True,
                    contract_id=ev['contract_id'],
                    side=ev.get('side'),
                    reason=ev['reason'],
                    excess_long=ev.get('excess_long'),
                    excess_short=ev.get('excess_short'),
                    excess_qty=ev.get('excess_qty'),
                    needed_qty=ev.get('needed'),
                    reserved_qty=ev.get('reserved_qty'),
                )
        for cid, st in statuses.items():
            if not str(st.get('status', '')).startswith('DEFERRED_') and st.get('status') != 'CANCELLING_NON_STRATEGY_ORDERS':
                for side in ('ALL', 'LONG', 'SHORT'):
                    key = ('convergence_defer', cid, side)
                    if key not in deferred_active:
                        diag.observe_block(key, active=False, contract_id=cid)
