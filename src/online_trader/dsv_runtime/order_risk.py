"""Read-only interpretations of native order evidence and local responsibility."""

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
MAX_CANCEL_TOTAL_ATTEMPTS = 12


def native_terminal(order: Mapping[str, Any]) -> bool:
    return (order.get('terminal_confirmed') is True
            and order.get('reported_fill_qty') == order.get('filled_qty')
            and order.get('send_state') not in UNCERTAIN_SEND)


def terminal(order: Mapping[str, Any]) -> bool:
    """Require matching native completion or an identified proof of no send."""
    if order.get('send_state') == 'DEFINITELY_NOT_SENT':
        proof = order.get('local_send_rejection') or {}
        return (proof.get('effect_id') == order['child_order_id'] + '-send'
                and order.get('native_id') is None and order.get('filled_qty') == 0)
    return native_terminal(order)


def manually_released(order: Mapping[str, Any]) -> bool:
    resolution = order.get('cross_day_manual_resolution')
    if not isinstance(resolution, dict):
        return False
    order_day = order.get('native_trading_day')
    resolved_day = resolution.get('resolved_on_day')
    return (
        resolution.get('operator_confirmed') is True
        and not resolution.get('superseded_by_native')
        and not resolution.get('superseded_by_broker_presence')
        and isinstance(order_day, str)
        and resolution.get('original_trading_day') == order_day
        and isinstance(resolved_day, str) and resolved_day > order_day
        and bool(resolution.get('command_id'))
        and order.get('send_state') in {'UNKNOWN', 'CALL_RETURNED'}
        and order.get('native_id') is None
        and order.get('broker_state') in {None, 'NOT_SEEN'}
        and not order.get('filled_qty')
        and not order.get('broker_presence_observed')
        and not order.get('terminal_conflict')
    )


def locally_cross_day_expired(order: Mapping[str, Any]) -> bool:
    """Return True when Standalone locally expired a prior-day order without forging broker facts."""
    expiry = order.get('cross_day_local_expiry')
    if not isinstance(expiry, dict):
        return False
    order_day = order.get('native_trading_day')
    expired_day = expiry.get('expired_on_day')
    return (
        not expiry.get('superseded_by_native')
        and not expiry.get('superseded_by_broker_presence')
        and isinstance(order_day, str)
        and expiry.get('original_trading_day') == order_day
        and isinstance(expired_day, str)
        and expired_day > order_day
    )


def execution_resolved(order: Mapping[str, Any]) -> bool:
    return terminal(order) or manually_released(order) or locally_cross_day_expired(order)


def cancel_risk_blocked(order: Mapping[str, Any]) -> bool:
    if 'cancel_risk_blocked' in order:
        return bool(order['cancel_risk_blocked'])
    last = order.get('last_cancel_dispatch')
    if isinstance(last, dict):
        return last.get('result') == 'DEFINITELY_NOT_SENT' and last.get('error_code') == 'E_DSV_SDK_CANCEL_RISK'
    rejection = order.get('local_cancel_rejection') or {}
    return rejection.get('error_code') == 'E_DSV_SDK_CANCEL_RISK'


@dataclass(frozen=True)
class OrderRisk:
    child_order_id: str
    confirmed_filled_qty: int
    remaining_exposure_qty: int
    native_terminal_confirmed: bool
    execution_resolved: bool
    broker_presence_known: bool
    fact_conflict: bool
    send_uncertain: bool
    cancel_pending: bool
    cancel_identity: str | None
    cancel_capability: CancelCapability | str
    cancel_retry_eligible: bool
    cancel_coverage_qty: int

    @property
    def reservation_qty(self) -> int:
        return self.remaining_exposure_qty

    @property
    def cancel_covers_excess(self) -> bool:
        return self.cancel_coverage_qty > 0


def order_risk(order: ChildOrderRecord | Mapping[str, Any], *, sync_missing: bool = False) -> OrderRisk:
    resolved = execution_resolved(order)
    original = int(order['original_qty'])
    filled = int(order['filled_qty'])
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
    elif cancel_risk_blocked(order):
        capability = CancelCapability.RISK_REFUSED
    elif cancel_pending and (cancel_state != CancelStatus.SEND_POSSIBLE
                             and int(order.get('cancel_attempt') or 0) >= MAX_CANCEL_TOTAL_ATTEMPTS):
        capability = CancelCapability.RETRIES_EXHAUSTED
    elif cancel_pending and identity is not None:
        capability = CancelCapability.IN_FLIGHT
    elif cancel_state or identity is None:
        capability = CancelCapability.IDENTITY_UNAVAILABLE
    else:
        capability = CancelCapability.READY
    resolution = order.get('cross_day_manual_resolution')
    restored_cancel = (
        isinstance(resolution, dict) and resolution.get('cancel_status_restored')
        and (resolution.get('restored_cancel_seq') is None
             or order.get('cancel_seq', order.get('cancel_attempt', 0)) <= resolution['restored_cancel_seq'])
    )
    retry_eligible = (
        capability == CancelCapability.IN_FLIGHT
        and not sync_missing
        and order.get('broker_state') == BrokerOrderState.ALIVE
        and cancel_state != CancelStatus.SEND_POSSIBLE
    )
    coverage_qty = remaining if (retry_eligible and not restored_cancel) else 0
    return OrderRisk(
        order['child_order_id'], filled, remaining, native_terminal(order), resolved,
        bool(order.get('native_id') or order.get('broker_presence_observed')), conflict,
        send_state in UNCERTAIN_SEND, cancel_pending, identity, capability.value,
        retry_eligible, coverage_qty,
    )
