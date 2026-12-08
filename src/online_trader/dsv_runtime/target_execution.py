"""Pure target accounting for the explicit DSV order controller.

The module deliberately has no SDK, journal, clock, Qt or legacy Kernel
dependency.  It describes the maximum quantity that non-terminal children can
still add to, or remove from, one Runtime-proved strategy position.
"""

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from online_trader.dsv_runtime.order_risk import order_risk
from online_trader.dsv_runtime.types import CloseBucket

SPLIT_CLOSE_EXCHANGES = frozenset({'SHFE', 'INE'})


@dataclass(frozen=True)
class TargetAccounting:
    """Quantity projection for one effect against one owned target."""

    confirmed_qty: int
    target_qty: int
    pending_qty: int
    potential_qty: int
    needed_qty: int
    excess_pending_qty: int
    pending_children: tuple[str, ...]
    uncertain_children: tuple[str, ...]
    cancel_pending_children: tuple[str, ...]

    @property
    def covered(self):
        return self.needed_qty == 0

    @property
    def action_reason(self):
        if self.excess_pending_qty:
            return 'TARGET_REDUCED'
        if self.pending_qty and self.covered:
            return 'WORKING_ORDER_COVERS_TARGET'
        if self.needed_qty:
            return 'TARGET_GAP'
        return 'TARGET_ALREADY_COVERED'


def account_target(*, confirmed_qty: int, target_qty: int, orders: Iterable[Mapping[str, Any]]) -> TargetAccounting:
    """Project the additional quantity a target can reserve."""
    confirmed = int(confirmed_qty)
    target = int(target_qty)
    if confirmed < 0 or target < 0:
        raise ValueError('Target quantities must be nonnegative')
    active = tuple(risk for order in orders if (risk := order_risk(order)).reservation_qty)
    pending = sum(risk.reservation_qty for risk in active)
    potential = confirmed + pending
    uncertain = tuple(risk.child_order_id for risk in active if risk.send_uncertain or risk.fact_conflict)
    cancelling = tuple(risk.child_order_id for risk in active if risk.cancel_pending)
    return TargetAccounting(
        confirmed_qty=confirmed,
        target_qty=target,
        pending_qty=pending,
        potential_qty=potential,
        needed_qty=max(0, target - potential),
        excess_pending_qty=max(0, potential - target),
        pending_children=tuple(risk.child_order_id for risk in active),
        uncertain_children=uncertain,
        cancel_pending_children=cancelling,
    )


def effective_target_qty(position, *, orders=None) -> int:
    """Return the effective strategy desired quantity for ``position``.

    Covers normal opening (``quantity``), partial fill with stopped entry
    (``owned``/``entry_filled``), stop with preserved open orders, and active
    reduction/exit (``exit_target``).
    """
    if position is None:
        return 0
    exit_target = position.get('exit_target')
    if exit_target is not None:
        return max(0, min(int(position['owned']), int(exit_target)))
    if position.get('entry_stopped'):
        if position.get('preserve_open_on_stop') and orders is not None:
            pending_open = sum(order_risk(order).reservation_qty for order in orders if order['effect'] == 'OPEN')
            return max(0, min(int(position['quantity']), int(position['entry_filled']) + pending_open))
        return max(0, int(position['owned']))
    return max(0, int(position['quantity']))


def occupied_contracts(state: dict, markets) -> set[str]:
    occupied = {
        item['contract_id'] for item in markets
        if item['long_qty'] or item['short_qty'] or item.get('external_open_qty', 0)
    }
    occupied.update(
        order['contract_id'] for order in state['orders'].values()
        if order['effect'] == 'OPEN' and order_risk(order).reservation_qty
    )
    occupied.update(
        cid for cid, row in state['symbols'].items()
        if (pos := row['position']) and (pos['owned'] or not pos['entry_stopped'])
    )
    return occupied


def protected_manual_qty(market: Mapping[str, Any], direction: str) -> int:
    """Return protected local manual lots for one side (0 on force-close or unconfirmed)."""
    if market.get('manual_force_close'):
        return 0
    side = direction.lower()
    raw = market.get(f'manual_protected_{side}', market.get(f'manual_{side}'))
    if type(raw) is int and raw > 0:
        return raw
    return 0


def account_position_target(position, market: dict, *, orders=None) -> tuple[int, int]:
    long_qty, short_qty = effective_position_target(position, orders=orders)
    return (
        long_qty + protected_manual_qty(market, 'LONG'),
        short_qty + protected_manual_qty(market, 'SHORT'),
    )


def effective_position_target(position, *, orders=None) -> tuple[int, int]:
    """Return ``(target_long, target_short)`` using unified effective-target rules."""
    qty = effective_target_qty(position, orders=orders)
    if position is None or qty <= 0:
        return 0, 0
    if position.get('direction') == 'LONG':
        return qty, 0
    if position.get('direction') == 'SHORT':
        return 0, qty
    return 0, 0


def contract_pending_summary(orders, contract_id: str) -> dict[str, int]:
    """Aggregate strategy and convergence reservations for one contract."""
    summary = {
        'open_long': 0,
        'open_short': 0,
        'close_long': 0,
        'close_short': 0,
        'strategy_close_long': 0,
        'strategy_close_short': 0,
        'convergence_close_long': 0,
        'convergence_close_short': 0,
        'close_long_today': 0,
        'close_long_hist': 0,
        'close_short_today': 0,
        'close_short_hist': 0,
        'uncertain_open_long': 0,
        'uncertain_open_short': 0,
        'uncertain_close_long': 0,
        'uncertain_close_short': 0,
        'total_pending': 0,
    }
    for order in orders:
        if order.get('contract_id') != contract_id:
            continue
        risk = order_risk(order)
        rem = risk.reservation_qty
        if rem <= 0:
            continue
        summary['total_pending'] += rem
        effect = order.get('effect')
        direction = order.get('direction')
        is_uncertain = risk.send_uncertain or risk.cancel_pending or risk.fact_conflict
        if effect == 'OPEN':
            side_key = 'long' if direction == 'BUY' else 'short'
            summary[f'open_{side_key}'] += rem
            if is_uncertain:
                summary[f'uncertain_open_{side_key}'] += rem
        elif effect == 'REDUCE':
            side_key = 'long' if direction == 'SELL' else 'short'
            summary[f'close_{side_key}'] += rem
            if order.get('convergence_order'):
                summary[f'convergence_close_{side_key}'] += rem
            else:
                summary[f'strategy_close_{side_key}'] += rem
            bucket_key = 'today' if order.get('native_offset') == 'CLOSETODAY' else 'hist'
            summary[f'close_{side_key}_{bucket_key}'] += rem
            if is_uncertain:
                summary[f'uncertain_close_{side_key}'] += rem
    return summary


@dataclass(frozen=True)
class CloseReservation:
    bucket: str
    quantity: int
    broker_overlap: int = 0
    position_id: str | None = None
    for_manual: bool = False


@dataclass(frozen=True)
class CloseBudget:
    """Broker-proved quantity for one contract and one position side."""

    today: int
    historical: int
    total: int
    separated: bool
    reservations: tuple[CloseReservation, ...]
    frozen_today: int = 0
    frozen_historical: int = 0
    frozen_total: int = 0
    buckets_incomplete: bool = False
    manual_protected: int = 0
    snapshot_complete: bool = True

    @property
    def non_manual_today(self) -> int:
        if self.separated:
            return max(0, self.today - self.manual_protected)
        return max(0, self.total - self.manual_protected)

    @property
    def non_manual_historical(self) -> int:
        return self.historical if self.separated else 0

    @property
    def non_manual_total(self) -> int:
        return self.non_manual_today + self.non_manual_historical

    def _used(self, bucket: str, position_id: str | None = None) -> int:
        return sum(item.quantity for item in self.reservations
                   if (bucket == 'combined' or item.bucket in {bucket, 'unknown'})
                   and (position_id is None or item.position_id == position_id))

    def _manual_reserved(self, bucket: str) -> int:
        return sum(
            item.quantity for item in self.reservations
            if item.for_manual and (bucket == 'combined' or item.bucket in {bucket, 'unknown'})
        )

    def _unreserved_manual(self, bucket: str) -> int:
        if self.manual_protected <= 0 or (self.separated and bucket != 'today'):
            return 0
        return max(0, self.manual_protected - self._manual_reserved(bucket))

    def _unattributed_frozen(self, bucket: str, frozen_qty: int) -> int:
        overlap = sum(item.broker_overlap for item in self.reservations
                      if bucket == 'combined' or item.bucket == bucket)
        return max(0, frozen_qty - overlap)

    def available(
        self,
        offset: str,
        *,
        owned_buckets: Mapping[str, int] | None = None,
        exclude_manual: bool = False,
    ) -> int:
        """Return the free quantity, optionally excluding strategy lots and/or protected manual lots."""
        bucket = _close_bucket(offset, self.separated)
        if bucket == 'unknown':
            return 0
        capacity = {'today': self.today, 'historical': self.historical, 'combined': self.total}[bucket]
        frozen = {'today': self.frozen_today, 'historical': self.frozen_historical,
                  'combined': self.frozen_total}[bucket]
        keep = 0
        for position_id, owned_qty in (owned_buckets or {}).items():
            keep += max(0, owned_qty - self._used(bucket, position_id))
        manual_keep = self._unreserved_manual(bucket) if exclude_manual else 0
        free = capacity - self._used(bucket) - self._unattributed_frozen(bucket, frozen) - keep - manual_keep
        if self.separated:
            # An aggregate freeze with no attributable offset may consume either bucket.
            split_extra = (self._unattributed_frozen('today', self.frozen_today)
                           + self._unattributed_frozen('historical', self.frozen_historical))
            free -= max(0, self._unattributed_frozen('combined', self.frozen_total) - split_extra)
        return max(0, free)

    def owned_available(self, *, offset: str, position_id: str, owned_qty: int) -> int:
        bucket = _close_bucket(offset, self.separated)
        return min(self.available(offset), max(0, owned_qty - self._used(bucket, position_id)))

    def bucket_summary(self) -> dict[str, int | bool]:
        """Return bucket capacities, reservations, and unattributed freezes for diagnostics."""
        return {
            'separated': self.separated,
            'buckets_incomplete': self.buckets_incomplete,
            'today_capacity': self.today,
            'historical_capacity': self.historical,
            'total_capacity': self.total,
            'reserved_today': sum(item.quantity for item in self.reservations if item.bucket == 'today'),
            'reserved_historical': sum(item.quantity for item in self.reservations if item.bucket == 'historical'),
            'reserved_combined': sum(item.quantity for item in self.reservations if item.bucket == 'combined'),
            'reserved_unknown': sum(item.quantity for item in self.reservations if item.bucket == 'unknown'),
            'unattributed_frozen_today': self._unattributed_frozen('today', self.frozen_today),
            'unattributed_frozen_historical': self._unattributed_frozen('historical', self.frozen_historical),
            'unattributed_frozen_total': self._unattributed_frozen('combined', self.frozen_total),
        }


def _close_bucket(offset: str | None, separated: bool) -> str:
    if not separated:
        return CloseBucket.COMBINED.value
    if offset in {'CLOSETODAY', 'CLOSE_TODAY'}:
        return CloseBucket.TODAY.value
    if offset in {'CLOSE', 'CLOSE_YESTERDAY', 'CLOSEYESTERDAY'}:
        return CloseBucket.HISTORICAL.value
    return CloseBucket.UNKNOWN.value


def _reservation_bucket(offset: str | None, separated: bool, original_day: str | None, trading_day: str) -> str:
    bucket = _close_bucket(offset, separated)
    if bucket == CloseBucket.TODAY and original_day != trading_day:
        return CloseBucket.HISTORICAL.value if original_day and original_day < trading_day else CloseBucket.UNKNOWN.value
    return bucket


def close_budget(
    *, market: Mapping[str, Any], orders: Iterable[Mapping[str, Any]], direction: str, trading_day: str,
) -> CloseBudget:
    """Union open close-order claims and broker freezes for the round's snapshot."""
    contract_id = market['contract_id']
    close_direction = 'SELL' if direction == 'LONG' else 'BUY'
    side = direction.lower()
    separated = contract_id.split('.')[0] in SPLIT_CLOSE_EXCHANGES
    known = market.get('position_known') is not False
    total_raw = market.get(f'{side}_qty')
    has_valid_total = type(total_raw) is int and total_raw >= 0
    total = (total_raw if has_valid_total else max(0, int(total_raw or 0))) if known else 0
    today_raw = market.get(f'{side}_today')
    hist_raw = market.get(f'{side}_historical')
    has_valid_buckets = (
        type(today_raw) is int and today_raw >= 0
        and type(hist_raw) is int and hist_raw >= 0
    )
    today = today_raw
    historical = hist_raw
    buckets_incomplete = False
    if separated and market.get('position_buckets_inconsistent'):
        buckets_incomplete = bool(known and total > 0)
        today, historical = 0, 0
    elif not has_valid_buckets or today + historical != total:
        if market.get('standalone_external_model'):
            today = min(total, max(0, int(today or 0)))
            historical = max(0, total - today)
        else:
            buckets_incomplete = bool(separated and known and total > 0)
            today, historical = (0, 0) if separated else (total, 0)
    snapshot_complete = (
        known
        and has_valid_total
        and (
            not separated
            or (not market.get('position_buckets_inconsistent') and (total == 0 or has_valid_buckets))
        )
    )
    manual_protected = protected_manual_qty(market, direction)
    snapshot = market.get('active_close_order_qty', {})
    external = {}
    unknown_direction_external = []
    for order in market.get('external_order_reservations', ()):
        if order.get('native_offset') == 'OPEN':
            continue
        ext_direction = order.get('direction')
        if ext_direction == close_direction:
            external[str(order['native_order_id'])] = order
        elif ext_direction not in {'BUY', 'SELL'}:
            unknown_direction_external.append(order)
    reservations = []
    for order in orders:
        if (order.get('contract_id') != contract_id or order.get('effect') != 'REDUCE'
                or order.get('direction') != close_direction):
            continue
        risk = order_risk(order)
        if not risk.reservation_qty:
            continue
        original_day = order.get('native_trading_day')
        bucket = _reservation_bucket(order.get('native_offset'), separated, original_day, trading_day)
        identity = risk.cancel_identity
        duplicate = external.get(identity)
        if duplicate is not None and duplicate.get('native_offset') == order.get('native_offset'):
            external.pop(identity)
        else:
            duplicate = None
        reserved = max(risk.reservation_qty, duplicate['volume_left']) if duplicate else risk.reservation_qty
        overlap = 0
        if original_day == trading_day and not risk.fact_conflict:
            if duplicate is not None:
                overlap = duplicate['volume_left']
            elif order.get('native_id') is not None:
                overlap = min(reserved, snapshot.get(order['native_id'], 0))
        position_id = None if order.get('convergence_order') else order.get('position_id')
        for_manual = (
            order.get('order_source') == 'MANUAL_PENDING_CLOSE'
            and order.get('inventory_source') in {'MANUAL', 'ALL'}
        )
        reservations.append(CloseReservation(bucket, reserved, overlap, position_id, for_manual))

    for order in external.values():
        bucket = _reservation_bucket(
            order.get('native_offset'), separated, order.get('trading_day'), trading_day,
        )
        overlap = order['volume_left'] if bucket != 'unknown' and order.get('trading_day') in {
            None, trading_day,
        } else 0
        reservations.append(CloseReservation(bucket, order['volume_left'], overlap))
    for order in unknown_direction_external:
        reservations.append(CloseReservation('unknown', int(order['volume_left']), 0))
    frozen_today = market.get(f'{side}_frozen_today', 0)
    frozen_historical = market.get(f'{side}_frozen_historical', 0)
    frozen_total = max(market.get(f'{side}_frozen_qty', 0), frozen_today + frozen_historical)
    return CloseBudget(
        today, historical, total, separated, tuple(reservations),
        frozen_today, frozen_historical, frozen_total, buckets_incomplete,
        manual_protected, snapshot_complete,
    )
