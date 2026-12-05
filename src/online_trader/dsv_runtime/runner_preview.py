"""Startup target inference and DISARMED convergence preview mixin (M03).

Mixed into ``DsvSession``; computes read-only startup target restoration and
convergence previews without dispatching any orders or cancels.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

from online_trader.contracts.codec import content_hash
from online_trader.domain.values import decimal_text
from online_trader.dsv_core.transition import price_value, protect
from online_trader.dsv_runtime.controller_convergence import (
    active_startup_disposals,
    sync_startup_disposal_state,
)
from online_trader.dsv_runtime.market_permissions import infer_offline_market_permission
from online_trader.dsv_runtime.order_risk import execution_resolved
from online_trader.dsv_runtime.startup_inference import (
    STARTUP_VERDICT_EVIDENCE_PENDING,
    STARTUP_VERDICT_PROVED,
    STARTUP_VERDICT_UNPROVED,
    infer_startup_symbol_state,
)
from online_trader.dsv_runtime.target_execution import contract_pending_summary, account_position_target


class RunnerPreviewMixin:
    """Startup target inference and convergence preview methods for DsvSession."""

    def _update_external_statistics(self, state, frame, day):
        for code, facts in frame.get('account_trade_statistics', {}).items():
            row = state['symbols'][code]
            active = (state['startup_recovery'].get(code) or {}).get('locked_by_boot')
            if not active:
                continue
            signature = content_hash([day, facts['today_trades'], facts['evidence'], frame.get('account_positions_complete')])
            if row.get('statistics_signature') == signature:
                continue
            row['statistics_signature'] = signature
            incomplete = facts['evidence']['invalid_trade_count'] or not frame.get('account_positions_complete')
            stats = infer_startup_symbol_state(
                contract_id=code, spec=self._symbols[code], trade_settings=self._trade, trading_day=day,
                market={}, today_trades=facts['today_trades'], session_windows=facts['session_windows'],
            )
            row['trade_statistics_pending'] = bool(incomplete or stats['unconfirmed_trade_count'])
            if row['trade_statistics_pending']:
                continue
            previous_count = row.get('external_open_count', 0)
            previous_loss = Decimal(row.get('external_net_loss', '0'))
            row['target_count'] += stats['external_open_count'] - previous_count
            row['net_loss'] = decimal_text(Decimal(row['net_loss']) + Decimal(stats['external_net_loss']) - previous_loss)
            row['external_open_count'] = stats['external_open_count']
            row['external_net_loss'] = stats['external_net_loss']
            if stats['day_stop'] and not row['day_stop']:
                row.update(day_stop=True, day_stop_reason=stats['day_stop_reason'])

    def _infer_startup_targets(self, state, frame, day):
        market_rows = {m['contract_id']: m for m in frame['market']}
        all_facts = frame.get('startup_account_facts') or {}
        inferred = state.setdefault('startup_inference', {})
        recovery = state.setdefault('startup_recovery', {})
        refresh_seq = int(state.get('startup_recovery_refresh_seq') or 0)
        calendar = getattr(getattr(self, '_sdk_port', None), 'calendar', None)
        for contract, spec in sorted(self._symbols.items()):
            row = state['symbols'][contract]
            market = market_rows[contract]
            prev_rec = recovery.get(contract) or {}
            pos = row.get('position')
            has_boot_orders = any(
                o.get('contract_id') == contract
                and not o.get('convergence_order')
                and o.get('order_source') != 'MANUAL_OPEN'
                and (o.get('native_trading_day') == day or not execution_resolved(o))
                for o in (state.get('orders') or {}).values()
            )
            locked = bool(
                prev_rec.get('locked_by_boot')
                or prev_rec.get('lifecycle_state') == 'ACTIVE_IN_BOOT'
                or has_boot_orders
                or (
                    pos is not None
                    and (
                        pos.get('activated_in_boot')
                        or not pos.get('inferred_from_startup')
                        or bool(pos.get('children'))
                    )
                )
            )
            if locked:
                if prev_rec:
                    prev_rec['locked_by_boot'] = True
                    prev_rec['lifecycle_state'] = 'ACTIVE_IN_BOOT'
                    prev_rec['trading_day'] = day
                else:
                    recovery[contract] = {
                        'contract_id': contract,
                        'trading_day': day,
                        'status': STARTUP_VERDICT_EVIDENCE_PENDING,
                        'lifecycle_state': 'ACTIVE_IN_BOOT',
                        'reason': 'BOOT_LIFECYCLE_CARRYOVER',
                        'pending_reasons': [],
                        'unconfirmed_trade_count': 0,
                        'unconfirmed_trades': [],
                        'evidence_complete': False,
                        'fact_signature': None,
                        'locked_by_boot': True,
                        'last_refresh_seq': refresh_seq,
                        'authorized_convergence_requests': {},
                        'manual_close_requests': {},
                        'recovery_deferred_by_disposal': False,
                    }
                continue
            if prev_rec:
                sync_startup_disposal_state(state, contract, market)
            has_unresolved_orders = any(
                o.get('contract_id') == contract and not execution_resolved(o)
                for o in (state.get('orders') or {}).values()
            )
            active_manual = active_startup_disposals(prev_rec, 'MANUAL_CLOSE', trading_day=day)
            active_auth = active_startup_disposals(prev_rec, 'AUTHORIZE_CONVERGENCE', trading_day=day)
            disposal_in_progress = bool(
                has_unresolved_orders
                or any(
                    isinstance(entry, dict) and entry.get('status') in {'PENDING', 'ACTIVE'}
                    for entry in active_manual.values()
                )
                or any(
                    isinstance(entry, dict)
                    and (
                        entry.get('status') == 'ACTIVE'
                        or (state.get('running') and entry.get('status') == 'PENDING')
                    )
                    for entry in active_auth.values()
                )
            )
            if disposal_in_progress and prev_rec:
                prev_rec['recovery_deferred_by_disposal'] = True
                continue
            if (
                prev_rec.get('recovery_deferred_by_disposal')
                and contract not in all_facts
                and self._sdk_port is not None
            ):
                continue
            needs_eval = (
                contract in all_facts
                or contract not in recovery
                or prev_rec.get('trading_day') != day
                or bool(prev_rec.get('recovery_deferred_by_disposal'))
                or (not state.get('running') and refresh_seq > int(prev_rec.get('last_refresh_seq') or 0))
            )
            if not needs_eval:
                continue
            facts = all_facts.get(contract) or {}
            if pos is not None and pos.get('inferred_from_startup') and not pos.get('activated_in_boot') and not pos.get('children'):
                row['position'] = None
            strategy_market = dict(market)
            for side in ('long', 'short'):
                manual_qty = market.get('manual_' + side, 0)
                if manual_qty:
                    for suffix in ('_qty', '_today'):
                        strategy_market[side + suffix] -= manual_qty
            res = infer_startup_symbol_state(
                contract_id=contract,
                spec=spec,
                trade_settings=self._trade,
                trading_day=day,
                market=strategy_market,
                today_trades=facts.get('today_trades'),
                minute_bars=facts.get('minute_bars'),
                has_prior_day_force_close=bool(facts.get('has_prior_day_force_close', True)),
                session_windows=facts.get('session_windows'),
                calendar=calendar,
                evidence=facts.get('evidence'),
            )
            if row['day_stop']:
                res['day_stop'] = True
                res['day_stop_reason'] = row.get('day_stop_reason') or res['day_stop_reason']
            wait_deadline_ms = None
            wait_session_id = frame['session_id']
            evidence = facts.get('evidence') or {}
            if (
                res['verdict'] == STARTUP_VERDICT_EVIDENCE_PENDING
                and res['pending_reasons'] and all(reason.startswith('KLINE_') for reason in res['pending_reasons'])
                and evidence.get('snapshot_complete') is True and evidence.get('calendar_complete') is True
                and market.get('position_known') is True and not state.get('clock_recovery_required')
                and not (frame.get('clock_health') or {}).get('reason')
                and frame.get('account_positions_complete') is not False
            ):
                now_ms = int(frame['monotonic_ms'])
                if prev_rec.get('trading_day') == day and prev_rec.get('wait_session_id') == wait_session_id:
                    wait_deadline_ms = prev_rec.get('market_evidence_deadline_ms')
                if wait_deadline_ms is None:
                    wait_deadline_ms = now_ms + 30_000
                if now_ms >= wait_deadline_ms:
                    res.update(verdict=STARTUP_VERDICT_UNPROVED, reason='MARKET_EVIDENCE_TIMEOUT')
            inferred[contract] = {k: v for k, v in res.items() if k != 'proved_position'} | {
                'has_proved_position': res['proved_position'] is not None,
            }
            verdict = res['verdict']
            auth_conv_map = (
                dict(active_startup_disposals(prev_rec, 'AUTHORIZE_CONVERGENCE', trading_day=day))
                if verdict == STARTUP_VERDICT_EVIDENCE_PENDING else {}
            )
            manual_close_map = (
                dict(active_startup_disposals(prev_rec, 'MANUAL_CLOSE', trading_day=day))
                if verdict == STARTUP_VERDICT_EVIDENCE_PENDING else {}
            )
            fact_sig = facts.get('fact_signature')
            changed = (
                prev_rec.get('status') != verdict
                or prev_rec.get('reason') != res['reason']
                or prev_rec.get('fact_signature') != fact_sig
                or prev_rec.get('trading_day') != day
            )
            accepted = bool(state.get('running') and verdict != STARTUP_VERDICT_EVIDENCE_PENDING)
            recovery[contract] = {
                'contract_id': contract,
                'trading_day': day,
                'status': verdict,
                'lifecycle_state': (
                    'ACTIVE_IN_BOOT' if accepted else
                    'PENDING_RECOVERY' if verdict == STARTUP_VERDICT_EVIDENCE_PENDING else 'RECOVERED'
                ),
                'reason': res['reason'],
                'pending_reasons': list(res.get('pending_reasons') or ()),
                'unconfirmed_trade_count': int(res.get('unconfirmed_trade_count') or 0),
                'unconfirmed_trades': list(res.get('unconfirmed_trades') or ()),
                'evidence_complete': bool(res.get('evidence_complete', True)),
                'fact_signature': fact_sig,
                'locked_by_boot': accepted,
                'wait_session_id': wait_session_id,
                'market_evidence_deadline_ms': wait_deadline_ms,
                'last_refresh_seq': refresh_seq,
                'authorized_convergence_requests': auth_conv_map,
                'manual_close_requests': manual_close_map,
                'recovery_deferred_by_disposal': False,
                'last_disposal': prev_rec.get('last_disposal'),
                'last_disposals': prev_rec.get('last_disposals'),
            }
            row['external_open_count'] = res['external_open_count']
            row['external_net_loss'] = res['external_net_loss']
            row['target_count'] = int(res['target_count'])
            row['net_loss'] = res['net_loss']
            row['stop_streak'] = int(res['stop_streak'])
            row['day_stop'] = bool(res['day_stop'])
            row['day_stop_reason'] = res['day_stop_reason']
            row['last_signal_bar'] = res['last_signal_bar']
            row['night_had_open_fill'] = bool(res.get('night_had_open_fill'))
            proved = res.get('proved_position')
            if proved is not None and row['position'] is None:
                qty = int(proved['quantity'])
                pos_id = f'planb-{uuid4().hex[:12]}'
                position = {
                    'id': pos_id,
                    'target_id': f'target-{uuid4().hex[:12]}',
                    'target_revision': 1,
                    'target_reason': 'STARTUP_PLAN_B_PROVED',
                    'target_fact_sequence': frame['sequence'],
                    'contract_id': contract,
                    'direction': proved['direction'],
                    'quantity': qty,
                    'owned': qty,
                    'entry_filled': qty,
                    'legacy_owned': qty,
                    'entry_notional': decimal_text(Decimal(proved['entry_avg']) * qty),
                    'theory': proved['theory'],
                    'cap': proved['theory'],
                    'stop': proved['stop'],
                    'profit': proved['profit'],
                    'mode': 'ACTIVE',
                    'order_ms': proved['entry_ms'],
                    'submitted_at': proved['entry_at'],
                    'context_at': proved['entry_at'],
                    'children': [],
                    'entry_stopped': True,
                    'preserve_open_on_stop': False,
                    'entry_slip_checked': True,
                    'inferred_from_startup': True,
                    'awaiting_start_arm': not accepted,
                    'activated_in_boot': accepted,
                    'peak': proved['peak'],
                    'protected': bool(proved['protected']),
                    'half_stage': int(proved['half_stage']),
                    'exit_target': None,
                    'open_day': day,
                    'fills': [],
                    'entry_kind': 'STARTUP_PLAN_B_PROVED',
                    'multiplier': market.get('multiplier'),
                }
                if self._sdk_port is not None and market.get('multiplier') is not None:
                    position['sdk_multiplier'] = market['multiplier']
                row['position'] = position
            if changed:
                self._diag().emit(
                    'STARTUP_TARGET_INFERENCE',
                    contract_id=contract,
                    trading_day=day,
                    verdict=verdict,
                    actual_long=res['actual_long'],
                    actual_short=res['actual_short'],
                    target_long=res['target_long'],
                    target_short=res['target_short'],
                    target_count=res['target_count'],
                    day_stop=res['day_stop'],
                    unconfirmed_trade_count=res.get('unconfirmed_trade_count', 0),
                    reason=res['reason'],
                    missing_evidence=list(res.get('pending_reasons') or ()),
                    market_evidence_deadline_ms=wait_deadline_ms,
                )
        state['startup_inferred'] = bool(self._symbols) and all(
            (recovery.get(c) or {}).get('status') in {STARTUP_VERDICT_PROVED, STARTUP_VERDICT_UNPROVED}
            for c in self._symbols
        )

    def _sync_disarmed_inferred_positions(self, state, frame):
        market_rows = {m['contract_id']: m for m in frame['market']}
        inferred = state.setdefault('startup_inference', {})
        for contract, row in state['symbols'].items():
            pos = row.get('position')
            if pos is None or not pos.get('awaiting_start_arm') or pos.get('children'):
                continue
            market = market_rows.get(contract) or {}
            own_key = 'long_qty' if pos['direction'] == 'LONG' else 'short_qty'
            if not market or market.get('position_known') is False or market.get(own_key) is None:
                continue
            actual_own = int(market.get(own_key))
            if actual_own <= 0:
                row['position'] = None
                row.pop('ownership_conflict', None)
                if contract in inferred:
                    inferred[contract] = dict(inferred[contract], target_long=0, target_short=0, has_proved_position=False)
                continue
            if actual_own < pos['owned']:
                avg_px = Decimal(pos['entry_notional']) / Decimal(pos['entry_filled']) if pos.get('entry_filled') else Decimal(pos['theory'])
                pos.update(
                    owned=actual_own,
                    legacy_owned=actual_own,
                    quantity=actual_own,
                    entry_filled=actual_own,
                    entry_notional=decimal_text(avg_px * actual_own),
                )
                row.pop('ownership_conflict', None)
            # Read-only incremental protection review during DISARMED wait so that
            # price moves before ARM update peak/protected/half_stage/exit status
            # without emitting any order or cancel effects.
            ticks = market.get('ticks') or ()
            tick = market.get('tick') or (ticks[-1] if ticks else None)
            spec = self._symbols.get(contract)
            if tick is not None and spec is not None and price_value(tick.get('last')) is not None:
                sim_pos = {
                    'direction': pos['direction'],
                    'theory': pos['theory'],
                    'stop': pos['stop'],
                    'profit': pos['profit'],
                    'owned': pos['owned'],
                    'peak': pos.get('peak', '0'),
                    'protected': bool(pos.get('protected', False)),
                    'half_stage': int(pos.get('half_stage', 0)),
                    'exit_target': None,
                }
                sim_pos, events = protect(sim_pos, tick, self._trade, spec)
                pos['peak'] = sim_pos['peak']
                pos['protected'] = bool(sim_pos['protected'])
                pos['half_stage'] = int(sim_pos['half_stage'])
                exited = False
                for ev in events:
                    if ev.get('remaining') == 0:
                        row['position'] = None
                        row.pop('ownership_conflict', None)
                        reason = ev.get('reason')
                        if (
                            (reason == 'TAKE_PROFIT' and bool(self._trade.get('stop_day_on_profit', True)))
                            or (reason == 'TRAILING_STOP' and bool(self._trade.get('stop_day_on_trailing')))
                            or (reason == 'PROTECTED_FLOOR' and bool(self._trade.get('protect_stop_day')))
                        ):
                            row['day_stop'] = True
                            row['day_stop_reason'] = reason
                        if contract in inferred:
                            inferred[contract] = dict(
                                inferred[contract],
                                target_long=0,
                                target_short=0,
                                has_proved_position=False,
                                verdict=STARTUP_VERDICT_UNPROVED,
                                reason='PROVED_SHOULD_HAVE_EXITED',
                            )
                        recovery = state.setdefault('startup_recovery', {})
                        if contract in recovery and not recovery[contract].get('locked_by_boot'):
                            recovery[contract] = dict(
                                recovery[contract],
                                status=STARTUP_VERDICT_UNPROVED,
                                reason='PROVED_SHOULD_HAVE_EXITED',
                            )
                        exited = True
                        break
                    if 'remaining' in ev and int(ev['remaining']) < pos['owned']:
                        new_qty = max(0, int(ev['remaining']))
                        if new_qty == 0:
                            row['position'] = None
                            exited = True
                            break
                        avg_px = Decimal(pos['entry_notional']) / Decimal(pos['entry_filled']) if pos.get('entry_filled') else Decimal(pos['theory'])
                        pos.update(
                            owned=new_qty,
                            legacy_owned=new_qty,
                            quantity=new_qty,
                            entry_filled=new_qty,
                            entry_notional=decimal_text(avg_px * new_qty),
                        )
                if not exited and contract in inferred:
                    t_long = pos['owned'] if pos['direction'] == 'LONG' else 0
                    t_short = pos['owned'] if pos['direction'] == 'SHORT' else 0
                    inferred[contract] = dict(
                        inferred[contract],
                        target_long=t_long,
                        target_short=t_short,
                        has_proved_position=True,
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
            elif (
                (rec := (state.get('startup_recovery') or {}).get(cid) or {}).get('status')
                == STARTUP_VERDICT_EVIDENCE_PENDING
                and not active_startup_disposals(rec, 'AUTHORIZE_CONVERGENCE', trading_day=state.get('trading_day'))
            ):
                if (
                    active_startup_disposals(rec, 'MANUAL_CLOSE', trading_day=state.get('trading_day'))
                    and (pending['close_long'] or pending['close_short'])
                ):
                    st_name = 'CONVERGING_FILL_PENDING'
                    st_wait = None
                else:
                    pend_reasons = rec.get('pending_reasons') or ()
                    st_name = 'DEFERRED_STARTUP_EVIDENCE_PENDING'
                    st_wait = pend_reasons[0] if pend_reasons else (rec.get('reason') or 'STARTUP_EVIDENCE_PENDING')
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
