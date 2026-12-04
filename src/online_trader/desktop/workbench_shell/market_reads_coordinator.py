"""Market-data read orchestration, contract-catalog cache, and busy-queue coordination for WorkbenchLayout."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QTimer

from online_trader.accounts import AccountStore
from online_trader.configuration.contract_catalog_cache import (
    catalog_cache_path,
    load_catalog_cache,
    save_catalog_cache,
)
from online_trader.desktop.workbench_shell.host import MarketLayoutHost
from online_trader.desktop.workbench_ui.formatting import BEIJING
from online_trader.desktop.workbench_ui.market_reads import OffsetQuery, ReadKind
from online_trader.errors import TraderError


class WorkbenchMarketCoordinator:
    """Own contract-catalog caching, busy queueing, and reference-quote delivery for WorkbenchLayout."""

    def __init__(self, host: MarketLayoutHost) -> None:
        self._host = host
        self.catalog_load_pending = False
        self.catalog_from_cache = False
        self.catalog_cache_saved_at: datetime | None = None

    def reset_for_account_change(self) -> None:
        self.catalog_load_pending = False
        self.catalog_from_cache = False

    def subscribe_reference_quotes(self) -> None:
        host = self._host
        account = host.window.selected_account
        if host.market_reads.busy:
            return
        if host.window.view is not None and not host.window.projection_stale:
            host.parameters.render_rollover_status({item['contract_id']: item for item in host.window.view['markets']})
            host.window.show_home_feedback('已刷新原执行器的主力与行情资料。')
            return
        if account is None:
            host.window.show_home_feedback('请先选择提供行情的模拟账号。')
            return

        def start() -> None:
            profile = host.window.current_start_profile()
            codes = [item['code'] for item in profile.to_record()['settings']['symbols']]
            if not codes:
                raise TraderError('E_CONFIG', '品种列表为空。')
            host.window.show_home_feedback(f'正在订阅 {len(codes)} 个品种及对应主力行情。')
            host.add_activity(f'开始订阅 {len(codes)} 个品种的行情')
            host.start_market_read(account['account_id'], codes)

        host.window.run_ui_action(start)

    def start_market_read(
        self,
        account_id: str,
        codes: Sequence[str] = (),
        *,
        catalog: bool = False,
        offset_query: OffsetQuery | None = None,
        store: AccountStore | None = None,
    ) -> None:
        host = self._host
        target_store = store if store is not None else host.window.store
        if target_store is None:
            raise TraderError('E_ACCOUNT', '请先选择提供行情的模拟账号')
        host.market_reads.start(
            store=target_store, account_id=account_id, codes=codes, catalog=catalog, offset_query=offset_query,
        )

    def set_market_read_busy(self, busy: bool) -> None:
        host = self._host
        host.manual.set_catalog_loading(busy)
        host.parameters.set_market_busy(busy)

    def reference_quotes_received(self, kind: ReadKind, rows: object) -> None:
        host = self._host
        if kind == 'offset':
            if isinstance(rows, Mapping):
                host.parameters.accept_offset(rows)
            else:
                host.reference_quotes_failed(kind, 'E_SCHEMA')
            return
        if not isinstance(rows, (list, tuple)):
            host.reference_quotes_failed(kind, 'E_SCHEMA')
            return
        if kind == 'catalog':
            self.catalog_from_cache = False
            host.add_activity(host.manual.apply_catalog(rows))
            host.parameters.set_contract_catalog(rows)
            self._save_catalog_cache(rows)
            return
        host.quote_reference = {row['contract_id']: row | {'quote_reference_ready': row['ready']} for row in rows}
        markets = {row['contract_id']: row for row in (host.rendered_view or {}).get('markets', [])}
        host.parameters.render_rollover_status(markets)
        host.instrument_rules.set_markets(
            host.names, host.quote_reference | {code: row for code, row in markets.items() if row.get('fresh')},
        )
        for row in rows:
            code = row['contract_id']
            message = (
                f"{code} → 主力 {row['main_contract'] or '—'}，最新价 {row['last'] or '—'}，"
                f"保证金/手 {row['margin'] or '—'}，手续费/手 {row['commission'] or '—'}"
                if row['ready']
                else f'{code} 行情未就绪'
            )
            host.add_activity(message)
        host.window.show_home_feedback(f'行情订阅完成 · {sum(row["ready"] for row in rows)} / {len(rows)} 个品种就绪。')
        host.diagnostics.schedule_update()

    def reference_quotes_failed(self, kind: ReadKind, code: str) -> None:
        host = self._host
        record_failure = getattr(host.window, 'record_market_read_failure', None)
        if callable(record_failure):
            record_failure(
                kind,
                code,
                cause_type=host.market_reads.last_error_type,
                cause_detail=host.market_reads.last_error_detail,
            )
        if kind == 'offset':
            host.parameters.offset_failed(code)
            return
        if kind == 'catalog':
            if self.catalog_from_cache:
                message = f'合约目录联网刷新失败（{code}）· {self._cached_catalog_notice()}'
                host.manual.set_catalog_status(message)
            else:
                feedback = '已保留原合约目录' if host.manual.manual_catalog is not None else '仍可选择已配置合约'
                message = f'合约加载失败 · {feedback}（{code}）'
                host.manual.set_catalog_status(message)
                host.parameters.set_contract_catalog_error(code)
        else:
            message = f'行情订阅失败 · {code}'
            host.window.show_home_feedback(message)
        host.add_activity(message, category='error')

    def _catalog_cache_file(self) -> Path | None:
        runtime_root = getattr(self._host.window, 'resolve_runtime_root', lambda: None)()
        return None if runtime_root is None else catalog_cache_path(runtime_root)

    def _cached_catalog_notice(self) -> str:
        saved_at = self.catalog_cache_saved_at
        stamp = saved_at.astimezone(BEIJING).strftime('%m-%d %H:%M') if saved_at is not None else '较早'
        return f'当前使用 {stamp} 保存的缓存目录，可手动输入完整合约代码'

    def _save_catalog_cache(self, contracts: Sequence[str]) -> None:
        cache_file = self._catalog_cache_file()
        if cache_file is None:
            return
        try:
            save_catalog_cache(cache_file, contracts)
        except OSError as error:
            self._host.add_activity(f'合约目录缓存保存失败（{type(error).__name__}），不影响本次使用', category='error')

    def _apply_cached_catalog(self) -> bool:
        """Seed the parameter editors with the last known catalog; the live read still follows."""
        host = self._host
        if host.manual.manual_catalog is not None:
            return False
        cache_file = self._catalog_cache_file()
        loaded = None if cache_file is None else load_catalog_cache(cache_file)
        if loaded is None:
            return False
        contracts, saved_at = loaded
        self.catalog_from_cache = True
        self.catalog_cache_saved_at = saved_at
        host.parameters.set_contract_catalog(contracts)
        return True

    def market_read_finished(self) -> None:
        host = self._host
        host.window.market_read_finished()
        if self.catalog_load_pending and not host.window.closing:
            QTimer.singleShot(0, self.run_pending_catalog_load)

    def run_pending_catalog_load(self) -> None:
        host = self._host
        if not self.catalog_load_pending or host.window.closing:
            return
        if host.market_reads.busy:
            return  # The next finished read re-triggers this while the flag stays set.
        self.catalog_load_pending = False
        host.load_manual_catalog()

    def load_manual_catalog(self) -> bool:
        host = self._host
        store, account_id = host.window.market_account_source()
        self._apply_cached_catalog()
        if host.market_reads.busy:
            if host.market_reads.active_kind != 'catalog':
                # Queue behind the in-flight read instead of failing; a catalog read already running delivers itself.
                self.catalog_load_pending = True
                host.manual.set_catalog_status('正在等待当前行情读取结束后加载合约目录…')
            return True
        if account_id is None or store is None:
            record_failure = getattr(host.window, 'record_market_read_failure', None)
            if callable(record_failure):
                record_failure('catalog', 'E_ACCOUNT')
            if self.catalog_from_cache:
                host.manual.set_catalog_status(f'未选择行情账号 · {self._cached_catalog_notice()}')
            else:
                host.manual.set_catalog_status('请先选择提供行情的模拟账号')
                host.parameters.set_contract_catalog_error('E_ACCOUNT')
            return False
        host.manual.set_catalog_status('正在加载期货合约…')
        host.start_market_read(account_id, catalog=True, store=store)
        return True
