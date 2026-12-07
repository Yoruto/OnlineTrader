"""Account- and boot-bound presentation source for Runtime logs."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re
import time
from typing import NamedTuple

from online_trader.desktop.runtime_logs import (
    JsonLogTail,
    comparison_file,
    executor_log_path,
    matches_operation_log_recovery,
    matches_run_identity,
    operation_log_message,
    resolve_run,
)
from online_trader.desktop.workbench_ui.formatting import beijing
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord, QUOTE_TIME_MESSAGES
from online_trader.desktop.workbench_ui.reasons import (
    ASCII_REASON_CODE,
    CLOCK_PROTECTION_REASONS,
    DIAGNOSTIC_DETAIL_MESSAGES,
    DIAGNOSTIC_EVENT_MESSAGES,
    OWNER_RECOVERY_MESSAGES,
    format_reason_text,
)
def dsv_log_category(message: str) -> str | None:
    if any(tag in message for tag in ('[错误]', '[风控]', '[警告]')):
        return 'error'
    if '[手动' in message:
        return 'manual'
    if '[半仓]' in message:
        return 'half'
    if '[平仓]' in message:
        if re.search(r'单笔\s*[:：]\s*\+', message):
            return 'close_win'
        if re.search(r'单笔\s*[:：]\s*-', message):
            return 'close_loss'
        return 'close'
    if '[自动]' in message:
        return 'auto'
    return None


LOG_TAGS = {
    '开仓': 'open',
    '平仓': 'close',
    '自动': 'auto',
    '错误': 'error',
    '手动': 'manual',
    '半仓': 'half',
    '风控': 'error',
    '警告': 'error',
}
LOG_PHASES = {
    'DSV_PRIMED_DISARMED': '策略已就绪，等待启动或同步',
    'DSV_OBSERVING': '策略正在监控所选合约',
    'DSV_MANAGING_OWNED': '继续管理已有持仓',
    'DSV_WAITING_GATEWAY_SYNC': '行情或交易连接中断，等待重新同步',
    'DSV_WAITING_CABINET_DAY_SYNC': '柜台快照不完整，等待同步并核对交易日',
    'DSV_RECONNECT_ORIGINAL_EXITS_NEED_RECONCILIATION': '同一交易日重连，等待核对原委托及持仓',
    'DSV_DAY_CHANGE_ORIGINAL_EXITS_NEED_RECONCILIATION': '柜台换日，等待核对原委托及持仓',
    'DSV_OBSERVATION_REBUILD_DEFERRED': '行情观察重建中断，等待重新核对时钟、盘段和连接',
    'DSV_STOPPING': '已停止开仓，继续保护并等待核对',
    'DSV_STOPPED': '策略已停止',
    'DSV_CLOCK_FAULT': 'Windows 时间待核对，暂停开仓和定时调度',
    'DSV_CLOCK_PROTECTION_BLOCKED': '本地自动保护待恢复，保留原持仓退出目标',
    'DSV_ENTRY_RECOVERY_PENDING': '等待柜台核对和实时行情，开仓权限暂挂',
    'CLOCK_REFRESH_RETRY_PROTECTION_ACTIVE': '参考时钟暂不可用，继续保护已有持仓',
    'DSV_CONTROLLER_INTERRUPTED_ORIGINAL_PROTECTION_CONTINUES': '控制连接中断，继续管理原持仓',
}


class WorkbenchLogLine(NamedTuple):
    text: str
    category: str | None = None
    timestamp: datetime | None = None


def log_time(value):
    try:
        moment = beijing(value)
    except (TypeError, ValueError, OverflowError):
        return '—', None
    return moment.strftime('%H:%M:%S'), moment


@dataclass(frozen=True, slots=True)
class RunLogContext:
    view: ProjectionRecord | None
    account_id: str | None
    candidates: tuple[Path, ...]
    account_root: Path | None
    paired_root: Path | None
    finished: tuple[str, str, Path] | None


RunLogBinding = tuple[tuple[str, str] | None, str | None, str | None, tuple[Path, ...], tuple[str, str, Path] | None]


class ReasonDeduplicator:
    """Main-thread pure-memory deduplicator for per-contract activity reasons."""

    def __init__(self) -> None:
        self._last_reasons: dict[str, list[str]] = {}

    def reset(self) -> None:
        self._last_reasons.clear()

    def reasons_changed(self, contract: str, reasons: Sequence[str]) -> bool:
        if list(reasons) == self._last_reasons.get(contract):
            return False
        self._last_reasons[contract] = list(reasons)
        return True


class RunLogSource:
    def __init__(self, get_context: Callable[[], RunLogContext | None]) -> None:
        self._get_context = get_context
        self.log_tails: dict[Path, JsonLogTail] = {}
        self.log_binding: RunLogBinding | None = None
        self.log_resolution_at = 0.0
        self.log_directory: Path | None = None
        self.log_comparison: Path | None = None
        self._executor_log_cache = None
        self._strategy_reasons_cache = None
        self._reason_dedupe = ReasonDeduplicator()

    def reset(self) -> None:
        self.log_binding = None
        self.log_directory = None
        self.log_comparison = None
        self.log_tails.clear()
        self._executor_log_cache = None
        self._strategy_reasons_cache = None
        self.reset_reason_deduplication()

    def reset_reason_deduplication(self) -> None:
        self._reason_dedupe.reset()

    def reasons_changed(self, contract: str, reasons: Sequence[str]) -> bool:
        return self._reason_dedupe.reasons_changed(contract, reasons)

    def latest_run(self) -> Path | None:
        context = self._get_context()
        if context is None:
            return None
        view = context.view
        finished = context.finished
        identity = (view['account_key'], view['kernel_boot_id']) if view is not None else None
        if finished is not None:
            identity = finished[:2]
        candidates = tuple(path.resolve() for path in context.candidates)
        binding = (
            identity,
            view['configuration'].get('run_directory') if view is not None else None,
            context.account_id,
            candidates,
            finished,
        )
        now = time.monotonic()
        same_binding = binding == self.log_binding
        archive = None
        if same_binding and self.log_directory is not None:
            archive = comparison_file(self.log_directory, identity) if identity is not None else None
            matches = (
                self.log_directory in self.log_binding[3]
                if identity is None
                else matches_run_identity(self.log_directory, identity)
            )
            if archive == self.log_comparison and matches:
                return self.log_directory
        elif same_binding and now - self.log_resolution_at < 2.5:
            return self.log_directory
        directory = resolve_run(view, candidates, context.account_root, context.paired_root, finished=finished)
        archive = comparison_file(directory, identity) if directory is not None and identity is not None else None
        if (
            directory != self.log_directory
            or archive != self.log_comparison
            or (self.log_binding and self.log_binding[0] != identity)
        ):
            self.log_tails.clear()
            self._reason_dedupe.reset()
        self.log_binding, self.log_directory = binding, directory
        self.log_comparison = archive
        self.log_resolution_at = now
        return directory

    def log_source_matches(self, run: Path, archive: Path | None) -> bool:
        identity = self.log_binding[0]
        if identity is None:
            return run in self.log_binding[3]
        return matches_run_identity(run, identity) and comparison_file(run, identity) == archive

    def log_paths(self, run: Path) -> list[Path]:
        paths = [
            executor_log_path(run),
            run / 'startup-failure.json',
            run / 'target-owner-status.json',
            run / 'runtime-failure.json',
            run / 'target-owner-diagnostics.json',
            *sorted(run.glob('phase-*.json')),
        ]
        comparison = self.log_comparison
        paths.append(run / 'strategy-log.jsonl')
        paths.append(run / 'order-blocking-log.jsonl')
        paths.append(run.with_name(run.name + '.operation-log-recovery.json'))
        if comparison is not None:
            paths.append(comparison)
        return paths

    def log_tail(self, path: Path) -> JsonLogTail:
        if path not in self.log_tails:
            document = path.suffix == '.json'
            limit = 65_536 if document else 360_000
            self.log_tails[path] = JsonLogTail(limit, document=document)
        return self.log_tails[path]

    def logged_strategy_reasons(self, run: Path | None) -> dict[tuple[str, str], set[str]]:
        if run is None:
            return {}
        archive = self.log_comparison
        path = run / 'strategy-log.jsonl'
        tail = self.log_tail(path)
        records = tail.read(path)
        if not self.log_source_matches(run, archive):
            self._strategy_reasons_cache = None
            self.latest_run()
            return {}
        identity = self.log_binding[0] if self.log_binding is not None else None
        cache_key = (run, identity, tail.version)
        cached = self._strategy_reasons_cache
        if cached is not None and cached[0] == cache_key:
            return cached[1]
        result: dict[tuple[str, str], set[str]] = {}
        for record in records:
            if not self.strategy_log_row_matches(record):
                continue
            kind = record.get('kind')
            code, day = record.get('contract_id'), record.get('trading_day')
            if all(isinstance(value, str) for value in (kind, code, day)) and record.get('message'):
                result.setdefault((code, day), set()).add(kind)
        self._strategy_reasons_cache = (cache_key, result)
        return result

    def strategy_log_row_matches(self, row):
        if not any(key in row for key in ('account_key', 'kernel_boot_id')):
            return True
        return (row.get('account_key'), row.get('kernel_boot_id')) == self.log_binding[0]

    def executor_log(self, run: Path) -> list[WorkbenchLogLine]:
        phases = []
        run_identity = self.log_binding[0]
        phase_paths = (executor_log_path(run), *sorted(run.glob('phase-*.json')))
        extra_paths = (
            run / 'startup-failure.json',
            run / 'target-owner-status.json',
            run / 'runtime-failure.json',
            run / 'target-owner-diagnostics.json',
            run.with_name(run.name + '.operation-log-recovery.json'),
            run / 'strategy-log.jsonl',
            run / 'order-blocking-log.jsonl',
        )
        all_paths = (*phase_paths, *extra_paths)
        tail_versions = tuple((str(path), self.log_tail(path).version) for path in all_paths)
        cache_key = (str(run), run_identity, tail_versions)
        cached = getattr(self, '_executor_log_cache', None)
        if cached is not None and cached[0] == cache_key:
            return list(cached[1])
        for path in phase_paths:
            for record in self.log_tail(path).read(path):
                phase = record.get('phase')
                if not isinstance(phase, str):
                    continue
                at, stamp = log_time(record.get('observed_at_utc'))
                if phase == 'DSV_OPERATION_LOG_DEGRADED':
                    if (record.get('account_key'), record.get('kernel_boot_id')) == run_identity:
                        phases.append(
                            WorkbenchLogLine(f'[{at}] [日志] {operation_log_message(record)}', 'error', stamp)
                        )
                    continue
                message = record.get('message') or LOG_PHASES.get(phase, '策略状态已更新')
                if not isinstance(message, str):
                    message = LOG_PHASES.get(phase, '策略状态已更新')
                if phase == 'DSV_CLOCK_PROTECTION_BLOCKED':
                    protection = record.get('clock_protection')
                    blocked = protection.get('blocked_cycles') if isinstance(protection, dict) else None
                    if isinstance(blocked, dict):
                        reasons = {
                            CLOCK_PROTECTION_REASONS.get(code, code)
                            for code in blocked.values()
                            if isinstance(code, str)
                        }
                        if reasons:
                            message += ' · ' + '、'.join(sorted(reasons))
                error = record.get('error_code')
                if isinstance(error, str):
                    message += ' · ' + error
                exception = record.get('exception')
                if isinstance(exception, dict) and exception.get('exception_id'):
                    message += ' · ' + exception['exception_id']
                phases.append(WorkbenchLogLine(f'[{at}] [执行器] {message}', 'error' if error else None, stamp))
        failure = run / 'startup-failure.json'
        for record in self.log_tail(failure).read(failure):
            if run_identity is not None and any(
                record.get(key) not in (None, expected)
                for key, expected in zip(('account_key', 'kernel_boot_id'), run_identity)
            ):
                continue
            at, stamp = log_time(record.get('observed_at_utc'))
            exception = record.get('exception')
            exception_id = exception.get('exception_id') if isinstance(exception, dict) else None
            suffix = f' · {exception_id}' if isinstance(exception_id, str) and exception_id else ''
            prefix = f'[{at}] ' if stamp is not None else ''
            phases.append(
                WorkbenchLogLine(
                    f'{prefix}[执行器] {record.get("message", "启动失败")} · {record.get("error_code", "—")}{suffix}',
                    'error',
                    stamp,
                )
            )
        target_status = run / 'target-owner-status.json'
        target_phase_labels = {
            'WAITING_FOR_NATIVE_SYNC': '等待柜台完整同步',
            'READY': 'Target Owner 已同步就绪',
            'NEEDS_REVIEW': 'Target Owner 状态待核对',
            'STOPPED': 'Target Owner 已安全停止',
        }
        for record in self.log_tail(target_status).read(target_status):
            if run_identity is not None and any(
                record.get(key) not in (None, expected)
                for key, expected in zip(('account_key', 'runtime_boot_id'), run_identity)
            ):
                continue
            phase = record.get('phase')
            if not isinstance(phase, str):
                continue
            at, stamp = log_time(record.get('observed_at_utc'))
            label = target_phase_labels.get(phase, phase)
            authority = record.get('entry_authority')
            parts = [label]
            if isinstance(authority, str):
                parts.append(f'权限 {authority}')
            error_code = record.get('error_code')
            if isinstance(error_code, str):
                parts.append(error_code)
            detail = record.get('detail')
            if isinstance(detail, str) and detail.strip():
                parts.append(detail.strip())
            exception = record.get('exception')
            if isinstance(exception, dict) and exception.get('exception_id'):
                parts.append(exception['exception_id'])
            category = 'error' if (error_code or phase == 'NEEDS_REVIEW') else None
            phases.append(WorkbenchLogLine(f'[{at}] [执行器] {" · ".join(parts)}', category, stamp))
        runtime_failure = run / 'runtime-failure.json'
        for record in self.log_tail(runtime_failure).read(runtime_failure):
            if run_identity is not None and any(
                record.get(key) not in (None, expected)
                for key, expected in zip(('account_key', 'runtime_boot_id'), run_identity)
            ):
                continue
            at, stamp = log_time(record.get('observed_at_utc'))
            parts = [str(record.get('error_code') or 'E_RUNTIME_OWNER_EXITED')]
            if isinstance(record.get('detail'), str) and record['detail'].strip():
                parts.append(record['detail'].strip())
            exception = record.get('exception')
            if isinstance(exception, dict) and exception.get('exception_id'):
                parts.append(exception['exception_id'])
            phases.append(WorkbenchLogLine(f'[{at}] [执行器] 运行异常退出 · {" · ".join(parts)}', 'error', stamp))
        target_diagnostics = run / 'target-owner-diagnostics.json'
        for record in self.log_tail(target_diagnostics).read(target_diagnostics):
            if run_identity is not None and any(
                record.get(key) not in (None, expected)
                for key, expected in zip(('account_key', 'runtime_boot_id'), run_identity)
            ):
                continue
            at, stamp = log_time(record.get('observed_at_utc'))
            parts = [str(record.get('diagnostic') or 'TARGET_DIAGNOSTIC')]
            if record.get('error_code'):
                parts.append(str(record['error_code']))
            if record.get('authority_effect'):
                parts.append(str(record['authority_effect']))
            if record.get('error_category'):
                parts.append(str(record['error_category']))
            if isinstance(record.get('detail'), str) and record['detail'].strip():
                parts.append(record['detail'].strip())
            exception = record.get('exception')
            if isinstance(exception, dict) and exception.get('exception_id'):
                parts.append(exception['exception_id'])
            category = 'warning' if record.get('authority_effect') == 'NONE' else 'error'
            phases.append(WorkbenchLogLine(f'[{at}] [执行器] 诊断 · {" · ".join(parts)}', category, stamp))
        recovery_path = run.with_name(run.name + '.operation-log-recovery.json')
        for recovery in self.log_tail(recovery_path).read(recovery_path):
            if matches_operation_log_recovery(recovery, run, run_identity):
                at, stamp = log_time(recovery.get('observed_at_utc'))
                phases.append(
                    WorkbenchLogLine(
                        f'[{at}] [日志] {operation_log_message(recovery)}',
                        None if recovery.get('status') == 'RECOVERED' else 'error',
                        stamp,
                    )
                )
        path = run / 'strategy-log.jsonl'
        for record in self.log_tail(path).read(path):
            if not self.strategy_log_row_matches(record):
                continue
            stamp = record.get('native_time_utc') or record.get('observed_at_utc')
            tag, message = record.get('tag'), record.get('message')
            if not all(isinstance(value, str) and value for value in (stamp, tag, message)):
                continue
            at, moment = log_time(stamp)
            if moment is None:
                continue
            category = record.get('category')
            phases.append(
                WorkbenchLogLine(
                    f'[{at}] [{tag}] {message}', category if isinstance(category, str) else LOG_TAGS.get(tag), moment
                )
            )
        blocking_path = run / 'order-blocking-log.jsonl'
        for record in self.log_tail(blocking_path).read(blocking_path):
            if run_identity is not None and any(
                record.get(key) not in (None, expected)
                for key, expected in zip(('account_key', 'runtime_boot_id'), run_identity)
            ):
                continue
            at, moment = log_time(record.get('at'))
            if moment is None:
                continue
            event = record.get('event')
            contract = record.get('contract_id')
            reason = record.get('reason') or record.get('previous_reason')
            detail = record.get('detail') or record.get('previous_detail')
            event_label = DIAGNOSTIC_EVENT_MESSAGES.get(event, event) if isinstance(event, str) else None
            parts = [item for item in (contract, event_label) if isinstance(item, str) and item]
            if isinstance(reason, str) and reason:
                parts.append(format_reason_text(reason))
            if isinstance(detail, str) and detail and detail != reason:
                detail_text = (
                    DIAGNOSTIC_DETAIL_MESSAGES.get(detail)
                    or QUOTE_TIME_MESSAGES.get(detail)
                    or (format_reason_text(detail) if ASCII_REASON_CODE.fullmatch(detail) else detail)
                )
                parts.append(detail_text)
            if record.get('error_code'):
                error_code = str(record['error_code'])
                parts.append(OWNER_RECOVERY_MESSAGES.get(error_code, error_code))
            category = (
                'error'
                if event == 'EFFECT_DISPATCH_UNKNOWN' or reason == 'EXIT_MANUAL_TAKEOVER_REQUIRED'
                else None
                if event in {
                    'ORDER_UNBLOCKED',
                    'STARTUP_TARGET_INFERENCE',
                    'UNKNOWN_NEGATIVE_RECONCILED',
                    'POSITION_RETIRED_BROKER_ZERO',
                }
                else 'warning'
                if event in {'ORDER_BLOCKED', 'EFFECT_DISPATCH_DEFINITELY_NOT_SENT', 'REDUCE_ALLOCATION_UNALIGNED'}
                else None
            )
            tag = (
                '解除'
                if event == 'ORDER_UNBLOCKED'
                else '推演'
                if event == 'STARTUP_TARGET_INFERENCE'
                else '成交核对'
                if event == 'REDUCE_ALLOCATION_UNALIGNED'
                else '核对'
                if event in {'UNKNOWN_NEGATIVE_RECONCILED', 'POSITION_RETIRED_BROKER_ZERO'}
                else '收敛'
                if event == 'CONVERGENCE_ACTION'
                else '阻挡'
            )
            phases.append(WorkbenchLogLine(f'[{at}] [{tag}] {" · ".join(parts)}', category, moment))
        self._executor_log_cache = (cache_key, list(phases))
        return phases

    def comparison_logs(self, run: Path) -> tuple[list[WorkbenchLogLine], list[WorkbenchLogLine]]:
        path = self.log_comparison
        product, dsv = [], []
        if path is None:
            return product, dsv
        strategy_path = run / 'strategy-log.jsonl'
        recorded = {
            row['event_seq']
            for row in self.log_tail(strategy_path).read(strategy_path)
            if isinstance(row.get('event_seq'), str) and self.strategy_log_row_matches(row)
        }
        expected_boot = self.log_binding[0][1]
        for record in self.log_tail(path).read(path):
            event = record.get('data', {})
            if not isinstance(event, dict):
                continue
            if record.get('kind') == 'DSV_LOG':
                stamp = event.get('source_time_utc')
                at, moment = log_time(stamp)
                if moment is not None:
                    kind = event.get('kind')
                    message = event.get('message')
                    category = dsv_log_category(message) if isinstance(message, str) else None
                    if category is None:
                        category = event.get('operator_tag')
                    if not isinstance(category, str):
                        if isinstance(kind, str):
                            category = {'ENTRY_ORDER': 'open', 'ENTRY_FILL': 'open', 'EXIT_DECISION': 'close'}.get(kind)
                    detail = message or f'{kind or ""} {event.get("reason", "")}'.rstrip()
                    dsv.append(
                        WorkbenchLogLine(f'[{at}] [DSV] {event.get("contract_id", "—")} · {detail}', category, moment)
                    )
            elif record.get('kind') == 'PRODUCT_COMMITTED_EVENT':
                if event.get('kernel_boot_id', expected_boot) != expected_boot:
                    continue
                sequence = event.get('event_seq')
                if isinstance(sequence, str) and sequence in recorded:
                    continue
                label, category = {
                    'ENTRY_PREPARED': ('开仓意图', 'open'),
                    'EXIT_PREPARED': ('平仓意图', 'close'),
                    'FILL_CONFIRMED': ('柜台成交', None),
                    'SEND_ABORTED': ('发送取消', 'error'),
                    'EXECUTION_CANCEL_TIMEOUT': ('撤单待核对', 'error'),
                }.get(event.get('event_type'), (None, None))
                if label is None:
                    continue
                payload = event.get('payload', {})
                if not isinstance(payload, dict):
                    continue
                data = payload.get('data', payload)
                if not isinstance(data, dict):
                    continue
                cycle = data.get('cycle')
                cycle = cycle if isinstance(cycle, dict) else {}
                plan = cycle.get('plan')
                plan = plan if isinstance(plan, dict) else {}
                fill = data.get('fill')
                child_id = None
                detail = ''
                if isinstance(fill, dict):
                    effect = '开仓' if fill.get('effect') == 'OPEN' else '平仓'
                    if category is None:
                        category = 'open' if fill.get('effect') == 'OPEN' else 'close'
                    child_id = fill.get('child_order_id')
                    detail = f'{effect} {fill.get("quantity", "—")} 手 @ {fill.get("price", "—")}'
                elif cycle.get('orders'):
                    order = cycle['orders'][-1]
                    child_id = order.get('child_order_id')
                    detail = f'{order.get("original_qty", "—")} 手 @ {order.get("limit_price", "—")}'
                stamp = (fill or {}).get('observed_at_utc') or (cycle.get('money_quote') or {}).get('observed_at_utc')
                at, moment = log_time(stamp)
                manual_children = (cycle.get('execution') or {}).get('manual_reduction_children', {})
                if category == 'open' and cycle.get('entry_origin') == 'MANUAL':
                    category = 'manual'
                elif category == 'close' and (
                    child_id in manual_children or (cycle.get('nominal_exit') or {}).get('exit_reason') == 'MANUAL_EXIT'
                ):
                    category = 'manual'
                product.append(
                    WorkbenchLogLine(
                        f'[{at}] [执行器] {label} {plan.get("contract_id", "—")} {detail}'.rstrip(), category, moment
                    )
                )
        return product, dsv
