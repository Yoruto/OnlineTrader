"""Unified single-entry order risk and cancellation-capability calculation."""

from dataclasses import dataclass
from typing import Any, Mapping

from online_trader.dsv_runtime.types import (
    BrokerOrderState,
    CancelCapability,
    CancelStatus,
    ChildOrderRecord,
    SendState,
)

UNCERTAIN_SEND = frozenset({SendState.SEND_POSSIBLE, SendState.UNKNOWN})
PENDING_CANCEL = frozenset({CancelStatus.SEND_POSSIBLE, CancelStatus.CALL_RETURNED, CancelStatus.UNKNOWN})
CANCEL_RETRY_INTERVAL_SECONDS = 5.0
CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS = 120.0
MAX_CANCEL_ATTEMPTS = 4


def native_terminal(order: Mapping[str, Any]) -> bool:
    return (
        order.get('terminal_confirmed') is True
        and order.get('reported_fill_qty') == order.get('filled_qty')
        and order.get('send_state') not in UNCERTAIN_SEND
    )


def terminal(order: Mapping[str, Any]) -> bool:
    """Require matching native completion or a local pre-send proof of no send."""
    if order.get('send_state') == 'DEFINITELY_NOT_SENT':
        proof = order.get('local_send_rejection') or {}
        return (
            proof.get('effect_id') == order['child_order_id'] + '-send'
            and order.get('native_id') is None
            and order.get('filled_qty') == 0
        )
    return native_terminal(order)


def locally_ttl_expired(order: Mapping[str, Any]) -> bool:
    """Return True when an unconfirmed order's short local TTL expired without forging broker facts."""
    expiry = order.get('local_ttl_expiry')
    return (
        isinstance(expiry, dict)
        and not expiry.get('superseded_by_native')
        and order.get('native_id') is None
        and order.get('broker_state') in {None, 'NOT_SEEN'}
        and not order.get('filled_qty')
    )


def locally_cross_day_expired(order: Mapping[str, Any]) -> bool:
    """Return True when a prior-day unconfirmed order expired locally across rollover."""
    expiry = order.get('cross_day_local_expiry')
    if not isinstance(expiry, dict):
        return False
    order_day = order.get('native_trading_day')
    expired_day = expiry.get('expired_on_day')
    return (
        not expiry.get('superseded_by_native')
        and isinstance(order_day, str)
        and expiry.get('original_trading_day') == order_day
        and isinstance(expired_day, str)
        and expired_day > order_day
    )


def execution_resolved(order: Mapping[str, Any]) -> bool:
    return terminal(order) or locally_ttl_expired(order) or locally_cross_day_expired(order)


def is_unconfirmed_local_order(order: Mapping[str, Any]) -> bool:
    """Unified predicate for orders still waiting for broker acceptance without resolution."""
    return (
        order.get('send_state') in {'SEND_POSSIBLE', 'CALL_RETURNED', 'UNKNOWN'}
        and order.get('native_id') is None
        and order.get('broker_state') in {None, 'NOT_SEEN'}
        and not order.get('filled_qty')
        and not execution_resolved(order)
    )


@dataclass(frozen=True)
class OrderRisk:
    child_order_id: str
    reservation_qty: int
    execution_resolved: bool
    fact_conflict: bool
    send_uncertain: bool
    cancel_pending: bool
    cancel_identity: str | None
    cancel_capability: CancelCapability | str
    cancel_retry_eligible: bool
    cancel_coverage_qty: int


def order_risk(order: ChildOrderRecord | Mapping[str, Any], *, sync_missing: bool = False) -> OrderRisk:
    resolved = execution_resolved(order)
    original = int(order.get('original_qty', 1))
    filled = int(order.get('filled_qty', 0))
    conflict = bool(order.get('terminal_conflict')) and not resolved
    remaining = 0 if resolved else max(0, original - filled)
    if conflict and remaining == 0:
        remaining = original
    send_state = order.get('send_state')
    cancel_state = order.get('cancel_status')
    cancel_pending = cancel_state in PENDING_CANCEL
    identity = None
    if send_state == SendState.NATIVE_SEEN:
        identity = order.get('native_id')
    elif send_state == SendState.CALL_RETURNED:
        identity = order.get('local_order_id')
    if conflict:
        capability = CancelCapability.FACT_CONFLICT
    elif not remaining or order.get('terminal_confirmed'):
        capability = CancelCapability.NO_REMAINING_ORDER
    elif cancel_pending and identity is not None:
        capability = CancelCapability.IN_FLIGHT
    elif cancel_state or identity is None:
        capability = CancelCapability.IDENTITY_UNAVAILABLE
    else:
        capability = CancelCapability.READY
    retry_eligible = (
        capability == CancelCapability.IN_FLIGHT
        and not sync_missing
        and order.get('broker_state') == BrokerOrderState.ALIVE
        and cancel_state != CancelStatus.SEND_POSSIBLE
    )
    coverage_qty = remaining if retry_eligible else 0
    return OrderRisk(
        str(order.get('child_order_id') or ''),
        remaining,
        resolved,
        conflict,
        send_state in UNCERTAIN_SEND and not resolved,
        cancel_pending,
        identity,
        capability.value,
        retry_eligible,
        coverage_qty,
    )
