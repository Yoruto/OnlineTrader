"""Shared DSV run-input validation and run-directory claim helpers (decoupled from legacy dsv_simulation)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from online_trader.configuration.dsv import DsvProfile
from online_trader.configuration.files import publish_new_bytes
from online_trader.contracts.codec import canonical_bytes, strict_loads
from online_trader.errors import TraderError
from online_trader.online_scope import DsvSimulationGrant
from online_trader.scheduling.calendar import TradingCalendar


def claim_run_output(output: Path, grant: DsvSimulationGrant) -> None:
    """Claim the output once, including when different accounts start concurrently."""
    records = (
        'comparison-*', 'run-identity.json', 'strategy-log.jsonl', 'phase-[0-9][0-9][0-9][0-9]*.json',
        'result.json', 'startup-failure.json', 'auto-offsets-starting.json',
        'auto-offsets-completed.json', 'market-latency*.jsonl*', 'market-quote-trace*.jsonl',
        'workbench-latency-*', 'final-relogin.json', 'final-money-report.json',
    )
    try:
        recovery = output.with_name(output.name + '.operation-log-recovery.json')
        if recovery.exists() or any(next(output.glob(pattern), None) is not None for pattern in records):
            raise TraderError('E_RUN_OUTPUT', 'Choose a new DSV output directory for each run')
        publish_new_bytes(
            canonical_bytes({'account_key': grant.account_key, 'scope_hash': grant.content_hash}),
            output / 'dsv-run-claim.json',
        )
    except TraderError as error:
        if error.code == 'E_RUN_OUTPUT':
            raise
        raise TraderError(
            'E_RUN_OUTPUT', 'Cannot claim this DSV output directory. Choose a new writable path.',
        ) from error


_claim_run_output = claim_run_output


def load_inputs(scope: Path, profile_path: Path, calendar_path: Path):
    grant = DsvSimulationGrant.load(scope)
    profile = DsvProfile.from_record(strict_loads(Path(profile_path).read_bytes()))
    calendar = TradingCalendar.from_record(strict_loads(Path(calendar_path).read_bytes()))
    return validate_inputs(grant, profile, calendar)


def validate_inputs(grant: DsvSimulationGrant, profile: DsvProfile, calendar: TradingCalendar):
    record = calendar.to_record()
    value = grant.value
    if grant.automatic_offsets:
        from online_trader.configuration.offsets import FORMULAS

        if profile.to_record()['settings']['auto_offset']['formula'] not in FORMULAS:
            raise TraderError('E_AUTO_OFFSETS', 'The source scope selects an unsupported DSV calculation formula')
    if profile.content_hash != value['profile_hash'] or calendar.content_hash != value['calendar_hash']:
        raise TraderError('E_ONLINE_SCOPE', 'Profile and calendar must match before any connection is attempted')
    configured = {row['code'] for row in profile.to_record()['settings']['symbols']}
    if not set(value['contracts']) <= configured or not record['complete']:
        raise TraderError('E_ONLINE_SCOPE', 'Every scoped contract requires an explicit profile and complete calendar')
    start, end = (datetime.fromisoformat(value[key]) for key in ('not_before_utc', 'not_after_utc'))
    if not datetime.fromisoformat(record['coverage_from_utc']) <= start < end <= datetime.fromisoformat(
        record['coverage_to_utc'],
    ):
        raise TraderError('E_CALENDAR_INCOMPLETE', 'Finite strategy window is outside calendar coverage')
    for code in value['contracts']:
        item = next((row for row in record['contracts'] if row['contract_id'] == code), None)
        if item is None or any(
            not any(s['trading_day'] == day and s['force_close_at_end'] for s in item['sessions'])
            for day in grant.trading_days
        ):
            raise TraderError(
                'E_CALENDAR_INCOMPLETE', 'Each strategy contract needs its exact cabinet-day close reference',
            )
    return grant, profile, calendar
