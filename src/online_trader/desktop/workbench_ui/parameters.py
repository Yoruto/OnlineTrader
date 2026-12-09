"""Own the Workbench parameter baseline, editable previews and controls."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from online_trader.configuration.baseline import default_preview_profile
from online_trader.configuration.dsv import DsvProfile
from online_trader.configuration.files import load_profile
from online_trader.configuration.repository import ParameterConfigRepository
from online_trader.configuration.instrument_rules import ProductRule, product_code
from online_trader.configuration.rollover import expiry_date, expiry_warning, preview_rollover
from online_trader.contracts.codec import strict_loads
from online_trader.desktop.algo_execution_panel import AlgoExecutionPanel
from online_trader.desktop.settings import SettingsDialog
from online_trader.desktop.workbench_ui.formatting import BEIJING
from online_trader.desktop.workbench_ui.market_reads import OffsetQuery
from online_trader.desktop.workbench_ui.market_status import ProjectionRecord
from online_trader.desktop.workbench_ui.tables import populate, table
from online_trader.desktop.workbench_ui.widgets import button, group, row
from online_trader.errors import TraderError



_CORRUPT_OVERRIDES_MSG = (
    '本地启动配置（OnlineTrader-overrides.json）无效或已损坏，仅影响下次启动配置，不影响当前运行中的 Runtime；'
    '可点击上方按钮恢复备份或重置为默认配置。'
)
_MISSING_OVERRIDES_WITH_BACKUP_MSG = (
    '未找到本地启动覆盖配置（OnlineTrader-overrides.json），但存在上次有效配置备份（OnlineTrader-overrides.bak.json）；'
    '仅影响下次启动配置，不影响当前运行中的 Runtime，请核对后恢复备份或确认使用默认配置。'
)
_CORRUPT_DEFAULTS_MSG = (
    '本地版本默认配置（OnlineTrader-parameters.json）缺失或损坏；当前运行中的 Runtime 不受影响，但下次启动将失败。'
    '请核对程序目录或重新安装完整配置，切勿重置覆盖文件。'
)


def suggested_lots(
    symbol: ProjectionRecord,
    trade: ProjectionRecord,
    symbol_count: int,
    account: ProjectionRecord,
    market: ProjectionRecord,
    reference_rule: ProductRule | None,
) -> tuple[int | None, str]:
    """DSV's symbol-table estimate using displayed settings and proved inputs."""
    equity = Decimal(account.get('balance') or '0')
    if equity <= 0:
        equity = Decimal(trade['risk_reference_equity'])
    if equity <= 0:
        return None, '待连接或设置参考权益'
    stop = Decimal(symbol['stop_offset'])
    multiplier = Decimal(market.get('volume_multiple') or '0') if market.get('fresh') else Decimal(0)
    if multiplier <= 0 and reference_rule is not None:
        multiplier = Decimal(reference_rule.multiplier)
    if stop <= 0 or multiplier <= 0:
        return None, '等待有效止损距离和合约乘数'
    if trade['aggressive_mode']:
        last = Decimal(market.get('last') or '0') if market.get('fresh') else Decimal(0)
        if last <= 0:
            return None, '等待进取模式所需的最新价'
        margin = Decimal(market.get('margin') or '0')
        if margin <= 0:
            margin = last * multiplier * Decimal('0.15')
        cap = min(Decimal(trade['max_risk_ratio']), Decimal(trade['total_margin_cap']), Decimal(1))
        estimate = int(equity * cap / (max(1, symbol_count) * margin))
    else:
        estimate = int(equity * Decimal(trade['risk_per_trade_ratio']) / (stop * multiplier))
    return min(max(0, estimate), trade['max_volume']), '建议值按当前表单和参考数据计算，实际下单仍由原风控决定'


@dataclass(frozen=True, slots=True)
class ParameterMarket:
    view: ProjectionRecord | None
    stale: bool
    reference: Mapping[str, ProjectionRecord]
    rules: Mapping[str, ProductRule]


@dataclass(frozen=True, slots=True)
class ParameterActions:
    save: Callable[[DsvProfile], bool]
    restore_startup: Callable[[DsvProfile], None]
    notify: Callable[[str], None]
    dialog_created: Callable[[SettingsDialog], None]
    profile_reloaded: Callable[[], None]
    record_context: Callable[..., None]
    contract_catalog: Callable[[], Sequence[str] | None]
    load_catalog: Callable[[], bool]
    market_read_busy: Callable[[], bool]
    can_read_offset: Callable[[], bool]
    read_offset: Callable[[OffsetQuery], None]
    on_config_recovered: Callable[[DsvProfile, str], None] | None = None


class ParameterWorkspace:
    def __init__(
        self,
        parent: QWidget,
        *,
        settings: QSettings,
        paired_profile_path: Path | None,
        dsv_config: str | Path | None,
        require_reviewed_profile: bool,
        runtime_mode: bool,
        get_view: Callable[[], ProjectionRecord | None],
        market: Callable[[], ParameterMarket],
        allows_operation: Callable[[str], bool],
        resolve_runtime_root: Callable[[], Path | None],
        actions: ParameterActions,
    ) -> None:
        self._parent = parent
        self._actions = actions
        self.settings = settings
        self._runtime_mode = runtime_mode
        self._paired = paired_profile_path is not None
        self._get_view = get_view
        self._market = market
        self._allows_operation = allows_operation
        self._resolve_runtime_root = resolve_runtime_root
        self.dialog: SettingsDialog | None = None
        self.dsv_config = Path(dsv_config) if dsv_config is not None and not self._paired else None
        self.require_reviewed_profile = require_reviewed_profile
        self.dsv_profile_loaded = False
        self.profile_source = '本次绑定参数' if self._paired else '离线预览'
        if self._paired:
            self.profile = DsvProfile.from_record(strict_loads(paired_profile_path.read_bytes()))
        else:
            self.profile = default_preview_profile()
            if self._runtime_mode:
                runtime_root = self._resolve_runtime_root()
                if runtime_root is not None:
                    repo = ParameterConfigRepository(runtime_root)
                    if repo.defaults_path().is_file():
                        try:
                            self.profile = repo.load_effective()
                            self.profile_source = '本地启动配置（尚未连接 Runtime）'
                        except TraderError:
                            try:
                                self.profile = load_profile(repo.defaults_path(), dsv=True)
                                self.profile_source = '本地版本默认配置 · 覆盖配置异常'
                            except TraderError:
                                self.profile_source = '离线预览 · 本地启动配置损坏'
            elif self.dsv_config is not None:
                try:
                    self.profile = load_profile(self.dsv_config, dsv=True)
                    self.profile_source = '本机 DSV 已保存参数'
                    self.dsv_profile_loaded = True
                except TraderError as error:
                    reason = '无法读取 DSV 配置' if error.code == 'E_CONFIG_FILE' else 'DSV 参数无效'
                    self.profile_source = f'{reason} · 显示离线预览'
            elif require_reviewed_profile:
                self.profile_source = '未找到本机 DSV 配置 · 显示离线预览'
        self.symbols = self.profile.to_record()['settings']['symbols']
        self.preview_symbols = self.symbols
        self.names = {item['code']: item['name'] for item in self.symbols}
        self.parameter_save_buttons = []
        self._runtime_synced_hash = None
        self._runtime_synced_raw = None
        self._saved_next_boot_hash = None
        self._saved_next_boot_profile = None
        self._disk_config_error = None
        self._preserving_trade_panel_widgets = False
        self.symbol_feedback_label = None
        self._offset_requested_input = None

    def accept_offset(self, inputs: ProjectionRecord) -> None:
        if self._offset_requested_input != self.calculator.calculation_input():
            self.offset_preview.setText('账号或计算输入已变化，请按当前参数重新联网计算。')
            return
        self.offset_preview.setText(
            '请核对计算结果，勾选后可应用到本地参数预览。'
            if self.calculator.calculate_with_market(inputs)
            else '联网数据已读取，计算未完成。'
        )

    def offset_failed(self, code: str) -> None:
        messages = {
            'E_OFFSET_DAY': '截止交易日与可核对的当前交易日不一致。',
            'E_OFFSET_SESSION': '所选合约未处于共同交易时段，可继续使用离线计算。',
            'E_OFFSET_QUOTE_TIME': '振幅报价时间未通过核对。',
            'E_OFFSET_DAILY_NOT_READY': '所需的已完成日线尚未同步。',
            'E_OFFSET_INPUTS': '当前振幅尚未同步。',
            'E_CREDENTIALS': '所选账户的行情凭据不完整。',
            'E_DEPENDENCY': '本机行情组件未就绪。',
        }
        detail = messages.get(code, '未取得完整的已完成日线和当日振幅。')
        self.offset_preview.setText(f'{detail} 原缓存及参数预览仍可用。 · {code}')

    def invalidate_market_read(self, *, offset_interrupted: bool) -> None:
        self._offset_requested_input = None
        if offset_interrupted:
            self.offset_preview.setText('账户已切换，请按当前账号重新联网计算。')

    def set_market_busy(self, busy: bool) -> None:
        for name in ('quote_reference_button', 'offset_market_button'):
            control = getattr(self, name, None)
            if control is not None:
                control.setEnabled(not busy)

    def set_contract_catalog(self, contracts: Sequence[str] | None) -> None:
        if self.dialog is not None:
            self.dialog.set_contract_catalog(contracts)

    def set_contract_catalog_error(self, code: str) -> None:
        if self.dialog is not None:
            self.dialog.set_contract_catalog_error(code)

    @property
    def has_saved_next_boot_profile(self) -> bool:
        return self._saved_next_boot_hash is not None

    @property
    def saved_next_boot_profile(self) -> DsvProfile | None:
        return self._saved_next_boot_profile

    @property
    def saved_next_boot_hash(self) -> str | None:
        return self._saved_next_boot_hash

    @property
    def disk_config_error(self) -> str | None:
        return self._disk_config_error

    def refresh_disk_config_health(self) -> None:
        self._inspect_disk_overrides_health()
        self._refresh_disk_config_recovery_banner()

    def set_timed_start_scheduled(self, scheduled: bool) -> None:
        self.timed_start_button.setText('取消定时启动' if scheduled else '安排定时启动')

    def sync_draft(
        self, *, update_calculator: bool = False, create_dialog: bool = False
    ) -> tuple[DsvProfile | None, bool]:
        panel = getattr(self, 'trade_params_panel', None)
        if panel is None:
            return None, False
        dialog = self.parameter_dialog() if create_dialog else self.dialog
        base = dialog.profile if dialog is not None else self.profile
        candidate = panel.try_merge_into_profile(base)
        if candidate is None:
            return None, panel.has_unsaved_changes()
        if dialog is not None and candidate.content_hash != dialog.profile.content_hash:
            dialog.set_preview_profile(candidate, emit_signal=False)
        panel._base_profile = candidate
        if (
            update_calculator
            and getattr(self, 'calculator', None) is not None
            and self.calculator.base_hash != candidate.content_hash
        ):
            self.calculator.set_base_profile(candidate)
            self.offset_preview.setText('参数预览已更新，请重新计算偏移。')
        return candidate, False

    def parameter_dialog(self) -> SettingsDialog:
        if self.dialog is None:
            dialog = SettingsDialog(
                self._parent,
                baseline_loader=lambda: (self.profile, {'rule_set_id': self.profile_source}),
                contract_catalog=self._actions.contract_catalog(),
                contract_catalog_loader=self._actions.load_catalog,
                manual_only=self._runtime_mode,
            )
            self.dialog = dialog
            self._actions.dialog_created(dialog)
            dialog.preview_changed.connect(self.render_parameters)
            dialog.templates_changed.connect(self.reload_template_picker)
            dialog.template_directory_changed.connect(lambda path: self.settings.setValue('template_directory', path))
            directory = self.settings.value('template_directory', '', str)
            if directory:
                dialog.set_template_directory(directory)
        return self.dialog

    def reload_template_picker(self):
        source = self.dialog.template_combo
        self.template_picker.clear()
        self.template_picker.addItems([source.itemText(index) for index in range(source.count())])
        self.template_picker.setCurrentIndex(source.currentIndex())

    def choose_template_store(self, dialog):
        directory = self.settings.value('template_directory', '', str)
        if directory and dialog.set_template_directory(directory):
            return True
        return self.select_template_directory()

    def select_template_directory(self) -> bool:
        directory = QFileDialog.getExistingDirectory(self._parent, '选择本地模板目录')
        if not directory:
            return False
        dialog = self.parameter_dialog()
        if dialog.set_template_directory(directory):
            return True
        QMessageBox.warning(self._parent, '选择模板目录', dialog.error_label.text())
        return False

    def apply_selected_template(self):
        dialog = self.parameter_dialog()
        if self.template_picker.currentIndex() < 0:
            if not self.choose_template_store(dialog) or self.template_picker.currentIndex() < 0:
                return
        if not dialog.apply_template(self.template_picker.currentText()):
            QMessageBox.warning(self._parent, '应用模板', dialog.error_label.text())

    def save_parameter_template(self):
        dialog = self.parameter_dialog()
        panel = getattr(self, 'trade_params_panel', None)
        if panel is not None:
            candidate = panel.try_build_profile(dialog.profile)
            if candidate is None:
                return
            dialog.set_preview_profile(candidate, emit_signal=False)
        if not dialog.template_save_button.isEnabled() and not self.choose_template_store(dialog):
            return
        name, accepted = QInputDialog.getText(self._parent, '保存为模板', '模板名称')
        overwrite = self.template_picker.findText(name) >= 0
        if accepted and overwrite and QMessageBox.question(
            self._parent, '覆盖模板', f'用当前交易参数覆盖模板“{name}”？', QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) != QMessageBox.Yes:
            return
        if accepted and not dialog.save_template(name, overwrite=overwrite):
            QMessageBox.warning(self._parent, '保存为模板', dialog.error_label.text())

    def delete_selected_template(self):
        dialog = self.parameter_dialog()
        name = self.template_picker.currentText()
        if (
            name
            and QMessageBox.question(
                self._parent, '删除模板', f'从当前列表删除“{name}”？', QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            == QMessageBox.Yes
        ):
            if not dialog.delete_template(name):
                QMessageBox.warning(self._parent, '删除模板', dialog.error_label.text())

    def symbol_parameters_page(
        self,
        layout: QVBoxLayout,
        *,
        show_execution: Callable[[], None],
        can_subscribe: bool,
        subscribe_quotes: Callable[[], None],
    ) -> None:
        self.symbols_page(
            layout, show_execution=show_execution, can_subscribe=can_subscribe, subscribe_quotes=subscribe_quotes
        )

    def has_unsaved_symbol_changes(self) -> bool:
        dialog = self.dialog
        current_profile = dialog.profile if dialog is not None else self.profile
        baseline = self._saved_next_boot_profile if self._saved_next_boot_profile is not None else self.profile
        if current_profile.content_hash == baseline.content_hash:
            return False
        current_symbols = current_profile.to_record()['settings']['symbols']
        baseline_symbols = baseline.to_record()['settings']['symbols']
        return current_symbols != baseline_symbols

    def has_unsaved_parameter_changes(self) -> bool:
        panel = getattr(self, 'trade_params_panel', None)
        return panel is not None and panel.has_unsaved_changes()

    def set_parameter_feedback(self, message: str, *, error: bool = False) -> None:
        label = getattr(self, 'symbol_feedback_label', None)
        if label is not None:
            label.setText(message)
            label.setStyleSheet(
                'color: #b42318; font-weight: 600;' if error else 'color: #08764d; font-weight: 600;' if message else ''
            )
            label.setVisible(bool(message))
        panel = getattr(self, 'trade_params_panel', None)
        if panel is not None:
            panel.set_feedback(message, error=error)

    def mark_next_boot_saved(self, profile: DsvProfile) -> None:
        self._saved_next_boot_hash = profile.content_hash
        self._saved_next_boot_profile = profile
        if self.dialog is not None:
            self.dialog.set_preview_profile(profile, emit_signal=False)
        self.set_parameter_feedback('新合约配置已保存到启动配置（OnlineTrader-overrides.json），重启后台服务后生效。')
        self.render_parameters(profile)

    def clear_next_boot_saved(self, profile: DsvProfile | None = None) -> None:
        self._saved_next_boot_hash = None
        self._saved_next_boot_profile = None
        target = profile if profile is not None else self.profile
        if self.dialog is not None:
            self.dialog.set_preview_profile(target, emit_signal=False)
        self.render_parameters(target)

    def sync_runtime_profile(self, view: ProjectionRecord) -> None:
        raw = (view or {}).get('configuration', {}).get('strategy_profile')
        if not isinstance(raw, Mapping):
            return
        if (
            self._runtime_synced_raw is not None
            and raw == self._runtime_synced_raw
            and self._runtime_synced_hash == self.profile.content_hash
        ):
            return

        def _unfreeze(value):
            if isinstance(value, Mapping):
                return {key: _unfreeze(item) for key, item in value.items()}
            if isinstance(value, tuple):
                return [_unfreeze(item) for item in value]
            return value

        try:
            remote = DsvProfile.from_record(_unfreeze(raw))
        except TraderError:
            return
        if remote.content_hash == self._runtime_synced_hash and remote.content_hash == self.profile.content_hash:
            self._runtime_synced_raw = raw
            return
        old_active_hash = self.profile.content_hash
        first_runtime_sync = self._runtime_synced_hash is None
        remote_changed = remote.content_hash != old_active_hash
        self._runtime_synced_hash = remote.content_hash
        self._runtime_synced_raw = raw
        self.profile_source = '当前 Runtime 运行配置'
        dialog = self.dialog
        panel = getattr(self, 'trade_params_panel', None)
        panel_dirty = panel is not None and panel.has_unsaved_changes()
        if panel_dirty and dialog is not None:
            self.sync_draft(update_calculator=True, create_dialog=False)
        dirty = (dialog is not None and dialog.profile.content_hash != old_active_hash) or panel_dirty
        self.profile = remote
        self.symbols = remote.to_record()['settings']['symbols']
        self.names = {item['code']: item['name'] for item in self.symbols}
        if self._saved_next_boot_hash == remote.content_hash:
            self._saved_next_boot_hash = None
            self._saved_next_boot_profile = None
        if first_runtime_sync:
            self._sync_saved_next_boot_from_disk(remote)
        if dialog is not None:
            prev_preserve = self._preserving_trade_panel_widgets
            if panel_dirty:
                self._preserving_trade_panel_widgets = True
            try:
                dialog.set_runtime_baseline(remote, self.profile_source, preserve_draft=True)
                if not dirty and self._saved_next_boot_profile is not None:
                    dialog.set_preview_profile(self._saved_next_boot_profile, emit_signal=False)
            finally:
                self._preserving_trade_panel_widgets = prev_preserve
            if not dirty and self._saved_next_boot_profile is not None:
                self.render_parameters(self._saved_next_boot_profile)
        elif not dirty:
            self.render_parameters(self._saved_next_boot_profile or remote)
        elif panel is not None:
            panel.update_active_baseline(
                remote,
                profile_source=self.profile_source,
                saved_next_boot_hash=self._saved_next_boot_hash,
                saved_next_boot_profile=self._saved_next_boot_profile,
            )
        if self._disk_config_error is not None:
            self.set_parameter_feedback(self._disk_config_error, error=True)
        elif remote_changed and dirty and (
            dialog is None or dialog.profile.content_hash != remote.content_hash or self.has_unsaved_parameter_changes()
        ):
            self.set_parameter_feedback(
                '当前 Runtime 运行配置已更新，本地仍有未保存草稿；若直接保存将覆盖新运行配置。',
                error=True,
            )
        elif not dirty and self._saved_next_boot_profile is not None:
            self.set_parameter_feedback(
                '检测到已保存的下次启动配置（OnlineTrader-overrides.json），重启后台服务后生效。'
            )
        self._refresh_disk_config_recovery_banner()
        self.update_runtime_capabilities()

    def _detect_disk_overrides_issue(self, repo: ParameterConfigRepository) -> str | None:
        if not repo.defaults_path().is_file():
            return _CORRUPT_DEFAULTS_MSG
        try:
            load_profile(repo.defaults_path(), dsv=True)
        except TraderError:
            return _CORRUPT_DEFAULTS_MSG
        if not repo.overrides_path().is_file():
            return _MISSING_OVERRIDES_WITH_BACKUP_MSG if repo.has_valid_backup() else None
        try:
            repo.load_effective()
        except TraderError:
            return _CORRUPT_OVERRIDES_MSG
        return None

    def _sync_saved_next_boot_from_disk(self, remote: DsvProfile) -> None:
        self._disk_config_error = None
        if not self._runtime_mode or self._saved_next_boot_hash is not None:
            return
        runtime_root = self._resolve_runtime_root()
        if runtime_root is None:
            return
        repo = ParameterConfigRepository(runtime_root)
        issue = self._detect_disk_overrides_issue(repo)
        if issue is not None:
            self._disk_config_error = issue
            return
        if not repo.overrides_path().is_file():
            return
        try:
            disk_profile = repo.load_effective()
        except TraderError:
            self._disk_config_error = _CORRUPT_OVERRIDES_MSG
            return
        if disk_profile.content_hash != remote.content_hash:
            self._saved_next_boot_hash = disk_profile.content_hash
            self._saved_next_boot_profile = disk_profile

    def _inspect_disk_overrides_health(self) -> None:
        self._disk_config_error = None
        if not self._runtime_mode:
            return
        runtime_root = self._resolve_runtime_root()
        if runtime_root is None:
            return
        self._disk_config_error = self._detect_disk_overrides_issue(ParameterConfigRepository(runtime_root))

    def _refresh_disk_config_recovery_banner(self) -> None:
        banner = getattr(self, '_disk_config_recovery_frame', None)
        if banner is None:
            return
        if self._disk_config_error is None:
            banner.setVisible(False)
            return
        runtime_root = self._resolve_runtime_root()
        has_backup = False
        has_defaults = False
        if runtime_root is not None:
            repo = ParameterConfigRepository(runtime_root)
            if repo.defaults_path().is_file():
                try:
                    load_profile(repo.defaults_path(), dsv=True)
                    has_defaults = True
                except TraderError:
                    has_defaults = False
            has_backup = has_defaults and repo.has_valid_backup()
        self._disk_config_recovery_label.setText(self._disk_config_error)
        self._restore_backup_button.setVisible(has_backup)
        self._restore_backup_button.setEnabled(has_backup)
        self._reset_defaults_button.setVisible(has_defaults)
        self._reset_defaults_button.setEnabled(has_defaults)
        banner.setVisible(True)

    def _restore_overrides_backup(self) -> None:
        runtime_root = self._resolve_runtime_root()
        if runtime_root is None:
            return
        answer = QMessageBox.question(
            self._parent,
            '恢复上次有效配置备份',
            '将从上一次保存的有效备份恢复 OnlineTrader-overrides.json（若原文件已损坏会先另存隔离副本）。\n\n'
            '此操作仅修复本地启动配置文件，不会修改当前运行中的持仓、委托或保护计划。是否继续？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        repo = ParameterConfigRepository(runtime_root)
        try:
            restored = repo.restore_overrides_from_backup()
        except (TraderError, OSError) as error:
            QMessageBox.critical(self._parent, '恢复配置备份失败', str(error))
            return
        self._apply_recovered_disk_profile(restored, '已从上次有效备份恢复本地启动配置；如需立即生效请在安全状态下重启后台服务。')

    def _reset_overrides_defaults(self) -> None:
        runtime_root = self._resolve_runtime_root()
        if runtime_root is None:
            return
        answer = QMessageBox.question(
            self._parent,
            '重置为默认基线配置',
            '将把本地启动配置（OnlineTrader-overrides.json）重置为显式的默认基线（空覆盖，必要时先另存损坏副本）。\n\n'
            '此操作仅修复本地启动配置文件，不会修改当前运行中的持仓、委托或保护计划。是否继续？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        repo = ParameterConfigRepository(runtime_root)
        try:
            restored = repo.reset_overrides_to_defaults()
        except (TraderError, OSError) as error:
            QMessageBox.critical(self._parent, '重置默认配置失败', str(error))
            return
        self._apply_recovered_disk_profile(restored, '已重置本地启动配置为版本默认配置；如需立即生效请在安全状态下重启后台服务。')

    def _apply_recovered_disk_profile(self, restored: DsvProfile, message: str) -> None:
        self._disk_config_error = None
        if self._get_view() is None:
            self.profile = restored
            self.symbols = restored.to_record()['settings']['symbols']
            self.names = {item['code']: item['name'] for item in self.symbols}
            self.clear_next_boot_saved(restored)
            self.render_parameters(restored)
        elif restored.content_hash != self.profile.content_hash:
            self.mark_next_boot_saved(restored)
            self.render_parameters(restored)
        else:
            self.clear_next_boot_saved(self.profile)
        self._refresh_disk_config_recovery_banner()
        self.set_parameter_feedback(message)
        if self._actions.on_config_recovered is not None:
            self._actions.on_config_recovered(restored, message)

    def update_runtime_capabilities(self) -> None:
        view = self._get_view() or {}
        live_parameter_save = bool(view.get('configuration', {}).get('live_parameter_save'))
        has_runtime_store = self._runtime_mode and self._resolve_runtime_root() is not None
        parameter_allowed = (
            not live_parameter_save
            or self._allows_operation('SAVE_DSV_PARAMETERS')
            or (has_runtime_store and self.has_unsaved_symbol_changes())
        )
        for control in self.parameter_save_buttons:
            control.setEnabled(parameter_allowed)

    def strategy_page(
        self, layout: QVBoxLayout, *, show_timed_start: bool, arrange_timed_start: Callable[[], None]
    ) -> None:
        from online_trader.desktop.trade_parameters_panel import TradeParametersPanel

        panel = TradeParametersPanel(
            runtime_mode=self._runtime_mode,
            show_timed_start=show_timed_start,
        )
        self.trade_params_panel = panel
        self.template_picker = panel.template_picker
        self.parameter_state = panel.parameter_state
        self.parameter_fields = panel.parameter_fields
        self.parameter_switches = panel.parameter_switches
        self.schedule_fields = panel.schedule_fields
        self.timed_start_button = panel.timed_start_button
        self.parameter_save_buttons.append(panel.save_button)

        panel.save_requested.connect(self.export_parameters_preview)
        panel.revert_requested.connect(self.revert_trade_parameters)
        panel.apply_template_requested.connect(self.apply_selected_template)
        panel.save_template_requested.connect(self.save_parameter_template)
        panel.delete_template_requested.connect(self.delete_selected_template)
        panel.template_directory_requested.connect(self.select_template_directory)
        panel.import_file_requested.connect(self.import_parameters_from_file)
        panel.export_file_requested.connect(self.export_parameters_to_file)
        panel.timed_start_requested.connect(arrange_timed_start)
        panel.draft_committed.connect(lambda: self.sync_draft(update_calculator=True, create_dialog=False))

        recovery_frame = QFrame()
        recovery_frame.setObjectName('diskConfigRecoveryBanner')
        recovery_frame.setFrameShape(QFrame.Shape.StyledPanel)
        recovery_layout = QHBoxLayout(recovery_frame)
        recovery_layout.setContentsMargins(10, 6, 10, 6)
        recovery_label = QLabel()
        recovery_label.setWordWrap(True)
        recovery_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        restore_btn = button('恢复上次备份', self._restore_overrides_backup)
        reset_btn = button('重置为默认配置', self._reset_overrides_defaults)
        recovery_layout.addWidget(recovery_label, 1)
        recovery_layout.addWidget(restore_btn)
        recovery_layout.addWidget(reset_btn)
        recovery_frame.setVisible(False)
        self._disk_config_recovery_frame = recovery_frame
        self._disk_config_recovery_label = recovery_label
        self._restore_backup_button = restore_btn
        self._reset_defaults_button = reset_btn
        layout.addWidget(recovery_frame)

        panel.load_profile(self.profile, active_profile=self.profile, profile_source=self.profile_source)
        layout.addWidget(panel, 1)
        self._inspect_disk_overrides_health()
        self._refresh_disk_config_recovery_banner()

    def revert_trade_parameters(self):
        dialog = self.dialog
        panel = getattr(self, 'trade_params_panel', None)
        saved_next = self._saved_next_boot_profile
        if saved_next is not None:
            has_unsaved = panel is not None and panel.has_unsaved_changes()
            if has_unsaved:
                if dialog is not None:
                    dialog.set_preview_profile(saved_next, emit_signal=False)
                self.render_parameters(saved_next)
                self.set_parameter_feedback(
                    '已撤销未保存修改，恢复为已保存的下次启动配置（OnlineTrader-overrides.json）。'
                )
                return
            try:
                self._actions.restore_startup(self.profile)
            except (TraderError, OSError) as error:
                message = f'未能撤销已保存的启动配置：{error}'
                self.set_parameter_feedback(message, error=True)
                QMessageBox.critical(self._parent, '撤销配置失败', message)
                return
            self.clear_next_boot_saved(self.profile)
            self.set_parameter_feedback('已撤销下次启动配置，恢复为当前运行配置。')
            return
        if dialog is not None:
            dialog.set_preview_profile(self.profile, emit_signal=False)
        self.render_parameters(self.profile)
        self.set_parameter_feedback('已撤销未保存修改，恢复为当前运行配置。')

    def import_parameters_from_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self._parent, '导入 OnlineTrader 业务参数', '', 'JSON (*.json)'
        )
        if not path:
            return
        dialog = self.parameter_dialog()
        baseline = self.saved_next_boot_profile or self.profile
        if dialog.profile.content_hash != baseline.content_hash or self.has_unsaved_parameter_changes():
            if QMessageBox.question(
                self._parent, '替换参数草稿', '用导入文件替换当前未保存的修改？',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) != QMessageBox.Yes:
                return
        if not dialog.import_file(path, source_kind='settings'):
            QMessageBox.warning(self._parent, '导入 OnlineTrader 业务参数', dialog.error_label.text())
            return
        self.set_parameter_feedback('已导入到编辑区（尚未生效），核对后请点击「保存并生效」。')

    def export_parameters_to_file(self):
        dialog = self.parameter_dialog()
        panel = getattr(self, 'trade_params_panel', None)
        if panel is not None:
            candidate = panel.try_build_profile(dialog.profile)
            if candidate is None:
                return
            dialog.set_preview_profile(candidate, emit_signal=False)
        path, _ = QFileDialog.getSaveFileName(
            self._parent, '导出业务参数', 'OnlineTrader-business-settings.json', 'JSON (*.json)'
        )
        if path:
            if not dialog.export_file(path):
                QMessageBox.warning(self._parent, '导出业务参数', dialog.error_label.text())
            else:
                self.set_parameter_feedback('已导出业务参数到：' + Path(path).name)

    def symbols_page(
        self,
        layout: QVBoxLayout,
        *,
        show_execution: Callable[[], None],
        can_subscribe: bool,
        subscribe_quotes: Callable[[], None],
    ) -> None:
        contracts = group('品种列表', layout, stretch=1)
        self.symbol_preview_state = QLabel()
        self.symbol_preview_state.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.symbol_feedback_label = QLabel()
        self.symbol_feedback_label.setWordWrap(True)
        self.symbol_feedback_label.hide()
        status_row = QHBoxLayout()
        status_row.setSpacing(7)
        status_row.addWidget(self.symbol_preview_state, 1)
        status_row.addWidget(button('查看执行参数', show_execution))
        contracts.addLayout(status_row)
        contracts.addWidget(self.symbol_feedback_label)
        if not self._paired and not self._runtime_mode:
            dsv_buttons = [
                button('重读 DSV 参数', lambda: self.reload_dsv_parameters()),
                button('选择 DSV 配置', self.choose_dsv_parameters),
            ]
            if can_subscribe:
                self.quote_reference_button = button('订阅行情（新主力）', subscribe_quotes)
                dsv_buttons.append(self.quote_reference_button)
            contracts.addLayout(row(*dsv_buttons))
        elif not self._paired and can_subscribe:
            self.quote_reference_button = button('订阅行情（新主力）', subscribe_quotes)
            contracts.addWidget(self.quote_reference_button, alignment=Qt.AlignLeft)
        self.symbol_grid = table(
            [
                '品种名',
                '合约代码',
                '主力合约',
                '换月提醒（到期日）',
                '候选换月',
                '开仓',
                '止损',
                '止盈',
                '下单手数',
                '半仓参数',
                '滞回点',
                '建议手数',
            ]
        )
        symbol_header = self.symbol_grid.horizontalHeader()
        symbol_header.setStretchLastSection(False)
        for column, width in ((5, 54), (6, 54), (7, 54), (8, 68), (9, 68), (10, 58), (11, 68)):
            symbol_header.setSectionResizeMode(column, QHeaderView.Interactive)
            symbol_header.resizeSection(column, width)
        self.symbol_grid.setMinimumHeight(140)
        contracts.addWidget(self.symbol_grid, 1)
        self.symbol_grid.itemDoubleClicked.connect(lambda _: QTimer.singleShot(0, self.edit_selected_symbol))
        import_button = QPushButton('导入合约清单')
        import_menu = QMenu(import_button)
        import_menu.addAction('替换清单…', self.import_symbols_preview)
        import_menu.addAction('合并到清单…', lambda: self.import_symbols_preview(mode='merge'))
        import_button.setMenu(import_menu)
        actions = row(
            button('添加合约', self.add_symbol),
            button('编辑合约参数', self.edit_selected_symbol),
            button('删除选中', self.remove_selected_symbols),
            import_button,
            button('导出Excel', self.export_symbols_preview),
            button('清空列表', lambda: self.remove_selected_symbols(all_symbols=True)),
            button('换月预览', self.stage_selected_rollover),
        )
        symbol_save = button('保存参数', self.export_parameters_preview)
        self.parameter_save_buttons.append(symbol_save)
        actions.addWidget(symbol_save)
        contracts.addLayout(actions)

    def render_parameters(self, profile: DsvProfile) -> None:
        settings = profile.to_record()['settings']
        self.preview_symbols = settings['symbols']
        selected_item = self.symbol_grid.item(self.symbol_grid.currentRow(), 1)
        selected_code = selected_item.text() if selected_item else None
        if self.calculator.base_hash != profile.content_hash:
            self.calculator.set_base_profile(profile)
            self.offset_preview.setText('参数预览已更新，请重新计算偏移。')
        self.parameter_state.setText(self.profile_source)
        if profile.content_hash != self.profile.content_hash:
            if self._saved_next_boot_hash == profile.content_hash:
                self.parameter_state.setText('已保存至启动配置 · 下次重启后台服务后生效')
            else:
                active_settings = self.profile.to_record()['settings']
                old_codes = {item['code'] for item in active_settings['symbols']}
                new_codes = {item['code'] for item in settings['symbols']}
                added = [item['code'] for item in settings['symbols'] if item['code'] not in old_codes]
                removed = [item['code'] for item in active_settings['symbols'] if item['code'] not in new_codes]
                live = (self._get_view() or {}).get('configuration', {}).get('live_parameter_save')
                if added and not removed and live:
                    self.parameter_state.setText(
                        f'待保存草稿（新增 {"、".join(added)}）· 点击「保存参数」立即加入监控并生效'
                    )
                elif added or removed:
                    parts = []
                    if added:
                        parts.append('新增 ' + '、'.join(added))
                    if removed:
                        parts.append('移除 ' + '、'.join(removed))
                    self.parameter_state.setText(f'待保存草稿（{"；".join(parts)}）· 点击「保存参数」生效')
                else:
                    self.parameter_state.setText(
                        '本地参数草稿 · 保存后应用到当前策略' if live else '本地参数草稿 · 用于下次启动'
                    )
        elif self._saved_next_boot_hash is not None and self._saved_next_boot_hash != self.profile.content_hash:
            self.parameter_state.setText('已改回当前运行配置 · 尚未保存覆盖待重启启动配置')
        state_text = self.parameter_state.text()
        self.symbol_preview_state.setText(state_text)
        state_tooltip = f'{state_text}\n{self.dsv_config}' if self.dsv_config is not None else state_text
        self.parameter_state.setToolTip(state_tooltip)
        self.symbol_preview_state.setToolTip(state_tooltip)
        self.update_runtime_capabilities()
        live = bool((self._get_view() or {}).get('configuration', {}).get('live_parameter_save') or self._runtime_mode)
        panel = getattr(self, 'trade_params_panel', None)
        if panel is not None:
            if self._preserving_trade_panel_widgets:
                panel.update_active_baseline(
                    self.profile,
                    base_profile=profile,
                    profile_source=self.profile_source,
                    saved_next_boot_hash=self._saved_next_boot_hash,
                    saved_next_boot_profile=self._saved_next_boot_profile,
                    live_save=live,
                )
            else:
                panel.load_profile(
                    profile,
                    active_profile=self.profile,
                    profile_source=self.profile_source,
                    saved_next_boot_hash=self._saved_next_boot_hash,
                    saved_next_boot_profile=self._saved_next_boot_profile,
                    live_save=live,
                )
        populate(
            self.symbol_grid,
            [
                [
                    s['name'],
                    s['code'],
                    '—',
                    '到期日未取到（可不换月）',
                    s.get('code_new') or '—',
                    s['open_offset'],
                    s['stop_offset'],
                    s['profit_offset'],
                    s['order_volume'] or '自动',
                    s['half_close_ratio'],
                    s['hysteresis_points'],
                    '—',
                ]
                for s in settings['symbols']
            ],
        )
        self.render_rollover_status(
            {item['contract_id']: item for item in (self._market().view or {}).get('markets', ())}
        )
        if self.symbol_grid.rowCount():
            index = next((index for index, item in enumerate(self.preview_symbols) if item['code'] == selected_code), 0)
            self.symbol_grid.setCurrentCell(index, 1)

    def choose_dsv_parameters(self):
        path, _ = QFileDialog.getOpenFileName(
            self._parent, '选择 DSV config.json', str(self.dsv_config or ''), 'JSON (*.json)'
        )
        if path and self.reload_dsv_parameters(Path(path)):
            self.settings.setValue('dsv_config_path', str(self.dsv_config))

    def reload_dsv_parameters(self, path=None):
        source = path or self.dsv_config
        if source is None:
            self._actions.notify('请先选择 DSV 的 config.json。')
            return False
        try:
            profile = load_profile(source, dsv=True)
        except TraderError:
            self._actions.notify('读取 DSV 配置失败，请检查文件后重试。')
            return False
        dialog = self.dialog
        panel = getattr(self, 'trade_params_panel', None)
        has_draft = (dialog is not None and dialog.profile.content_hash != self.profile.content_hash) or (
            panel is not None and panel.has_unsaved_changes()
        )
        if (
            has_draft
            and QMessageBox.question(
                self._parent,
                '重读 DSV 参数',
                '用 DSV 已保存参数替换当前未导出的编辑？',
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return False
        self.dsv_config = source
        self.set_dsv_profile(profile)
        self._actions.notify('已读取 DSV 交易、定时、偏移计算及品种参数。')
        return True

    def set_dsv_profile(self, profile):
        self.dsv_profile_loaded = True
        self.profile_source = '本机 DSV 已保存参数'
        self.profile = profile
        self.symbols = profile.to_record()['settings']['symbols']
        self.names = {symbol['code']: symbol['name'] for symbol in self.symbols}
        dialog = self.dialog
        if dialog is None:
            self.render_parameters(profile)
        else:
            dialog.set_reference_profile(profile, self.profile_source)
        self._actions.profile_reloaded()

    def checked_start_profile(self) -> DsvProfile:
        merged, _ = self.sync_draft(update_calculator=False, create_dialog=False)
        dialog = self.dialog
        profile = dialog.profile if dialog is not None else (merged or self.profile)
        edited = profile.content_hash != self.profile.content_hash
        if self.dsv_config is not None:
            try:
                current = load_profile(self.dsv_config, dsv=True)
            except TraderError as error:
                raise TraderError('E_DSV_PROFILE', 'DSV 配置读取失败，请检查文件或选择正确的 DSV 配置。') from error
            if current.content_hash != self.profile.content_hash or not self.dsv_profile_loaded:
                if not edited:
                    self.set_dsv_profile(current)
                raise TraderError(
                    'E_DSV_PROFILE_CHANGED',
                    'DSV 参数已变化，请核对品种和交易参数后重新启动。已有本地编辑时，请先重读 DSV 参数。',
                )
        elif self.require_reviewed_profile and not self._paired and not edited:
            raise TraderError('E_DSV_PROFILE', '请先选择本机 DSV 配置，或在交易参数页导入已核对的业务参数。')
        return profile

    def render_rollover_status(self, markets: Mapping[str, ProjectionRecord]) -> None:
        profile = self.dialog.profile if self.dialog is not None else self.profile
        settings = profile.to_record()['settings']
        symbols = settings['symbols']
        context = self._market()
        account = (context.view or {}).get('account_metrics') or {}

        for index, symbol in enumerate(symbols):
            market = markets.get(symbol['code'], {})
            reference = context.reference.get(symbol['code'], {})
            facts = market.get('rollover') or {key: reference.get(key) for key in ('main_contract', 'main_expiry_date')}
            today = expiry_date(facts.get('as_of_date')) or datetime.now(BEIJING).date()
            warning, urgent = expiry_warning(facts.get('expiry_date'), today)
            candidate = facts.get('candidate')
            basis = facts.get('candidate_basis')
            if candidate:
                hints = {
                    'MAIN': '非主力',
                    'VOLUME': '成交量领先',
                    'OPEN_INTEREST': '持仓量领先',
                    'DUAL': '持仓和成交量双超',
                }
                warning += f'  ·  {hints.get(basis, "候选")} {candidate}'
            saved = symbol.get('code_new')
            if saved == symbol['code']:
                saved = None
            values = (facts.get('main_contract') or '—', warning, saved or candidate or '—')
            for column, value in zip((2, 3, 4), values):
                item = self.symbol_grid.item(index, column)
                if item.text() != value:
                    item.setText(value)
                tooltip = value
                if column == 2 and facts.get('main_expiry_date'):
                    tooltip += '  ·  主力到期日 ' + facts['main_expiry_date']
                if item.toolTip() != tooltip:
                    item.setToolTip(tooltip)
                color = QColor('#a52718') if column == 3 and urgent else QColor('#172438')
                if item.foreground().color() != color:
                    item.setForeground(color)
            rule = context.rules.get(product_code(symbol['code']))
            estimate, note = suggested_lots(symbol, settings['trade'], len(symbols), account, market, rule)
            item = self.symbol_grid.item(index, 11)
            estimate_text = f'{estimate} 手' if estimate is not None else '—'
            if item.text() != estimate_text:
                item.setText(estimate_text)
            if item.toolTip() != note:
                item.setToolTip(note)

    def run_symbol_dialog_edit[T](self, action: Callable[[SettingsDialog], T]) -> T:
        _, preserve = self.sync_draft(update_calculator=True, create_dialog=True)
        dialog = self.parameter_dialog()
        prev_preserve = self._preserving_trade_panel_widgets
        if preserve:
            self._preserving_trade_panel_widgets = True
        try:
            return action(dialog)
        finally:
            self._preserving_trade_panel_widgets = prev_preserve

    def stage_selected_rollover(self):
        selected = self.symbol_grid.selectionModel().selectedRows()
        if len(selected) != 1:
            QMessageBox.information(self._parent, '换月预览', '请先选中一个品种。')
            return
        _, preserve = self.sync_draft(update_calculator=True, create_dialog=True)
        dialog = self.parameter_dialog()
        profile = dialog.profile
        symbol = profile.to_record()['settings']['symbols'][selected[0].row()]
        code = symbol['code']
        saved = symbol.get('code_new')
        if saved == code:
            saved = None

        def live_candidate():
            view = self._market().view or {}
            if self._market().stale or view.get('truncated') or view.get('connection', {}).get('fault'):
                return None
            market = next((item for item in view.get('markets', []) if item['contract_id'] == code), {})
            return (market.get('rollover') or {}).get('candidate')

        target = saved or live_candidate()
        if target is None:
            QMessageBox.information(self._parent, '换月预览', '行情暂未给出换月候选，可先在品种编辑中填写目标合约。')
            return
        try:
            candidate = preview_rollover(profile, code, target)
        except TraderError as error:
            QMessageBox.warning(self._parent, '换月预览', str(error))
            return
        if (
            QMessageBox.question(
                self._parent,
                '换月预览',
                f'将 {symbol["name"]} 的草稿合约从 {code} 改为 {target}？\n'
                '保存预览后，用新参数和新合约日历审查下一次运行范围。当前执行器仍管理原合约。',
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return
        prev_preserve = self._preserving_trade_panel_widgets
        if preserve:
            self._preserving_trade_panel_widgets = True
        try:
            applied = not (not saved and live_candidate() != target) and dialog.apply_edited_preview(
                candidate, expected_hash=profile.content_hash
            )
        finally:
            self._preserving_trade_panel_widgets = prev_preserve
        if not applied:
            QMessageBox.warning(self._parent, '换月预览', '候选或参数预览已变化，请重新核对。')

    def _parameter_binding(self) -> tuple:
        view = self._get_view() or {}
        return (
            view.get('account_key'), view.get('kernel_boot_id'), view.get('configuration', {}).get('config_revision'),
            self.profile.content_hash, self.saved_next_boot_hash,
        )

    def _open_symbol_dialog_edit(self, *, symbol_row=None, add_symbol=False, on_applied=None):
        _, preserve = self.sync_draft(update_calculator=True, create_dialog=True)
        dialog = self.parameter_dialog()
        active_editor = dialog._symbol_editor or dialog._parameter_editor
        if active_editor is not None:
            active_editor.raise_()
            active_editor.activateWindow()
            return

        action_name = 'symbol_editor.add' if add_symbol else 'symbol_editor.edit'
        self._actions.record_context(last_action=action_name, active_dialog='SymbolEditorDialog')
        binding = self._parameter_binding()
        code = self.preview_symbols[symbol_row]['code'] if symbol_row is not None else None
        view = self._get_view() or {}
        direct_save = (
            self._runtime_mode and code in self.names and not self.has_saved_next_boot_profile
            and bool(view.get('configuration', {}).get('live_parameter_save'))
        )

        def _apply_result(candidate, expected_hash):
            if self._runtime_mode and self._parameter_binding() != binding:
                dialog.error_label.setText('账户或参数版本已变化，请重新打开合约并核对最新参数。')
                return False
            prev_preserve = self._preserving_trade_panel_widgets
            if preserve:
                self._preserving_trade_panel_widgets = True
            try:
                applied = dialog.apply_edited_preview(candidate, expected_hash=expected_hash)
            finally:
                self._preserving_trade_panel_widgets = prev_preserve
            if not applied or add_symbol:
                return applied
            edited = candidate.to_record()['settings']['symbols'][symbol_row]
            if not direct_save or edited['code'] != code:
                self.set_parameter_feedback('合约修改已更新到草稿，核对列表后请点击「保存参数」。')
                return True
            if self._market().stale or not self._allows_operation('SAVE_DSV_PARAMETERS'):
                self.set_parameter_feedback('当前后台未允许保存参数。修改已保留在草稿中，可在状态恢复后重新保存。', error=True)
                return True
            # The Owner accepts a full profile. Start with its active version so other drafts stay local.
            record = self.profile.to_record()
            active_rows = record['settings']['symbols']
            active_index = next(index for index, item in enumerate(active_rows) if item['code'] == code)
            if active_rows[active_index] == edited:
                self.set_parameter_feedback(f'{code} 的参数与当前运行配置一致。')
                return True
            active_rows[active_index] = edited
            self._actions.save(DsvProfile.from_record(record))
            return True

        def _on_failed(error_message):
            message = error_message or '参数预览已变化，品种修改未应用；请重新打开编辑。'
            self.set_parameter_feedback(message, error=True)
            self._actions.notify(message)

        def _on_finished(applied):
            self._actions.record_context(last_action=action_name + '.closed', active_dialog='')
            if applied and on_applied is not None:
                on_applied()

        try:
            started = dialog.open_edit_preview(
                symbol_row=symbol_row,
                add_symbol=add_symbol,
                apply_result=_apply_result,
                on_failed=_on_failed,
                on_finished=_on_finished,
                save_current_contract=direct_save,
            )
        except Exception:
            self._actions.record_context(last_action=action_name + '.error', active_dialog='')
            raise
        if not started:
            self._actions.record_context(last_action=action_name + '.aborted', active_dialog='')

    def add_symbol(self):
        def _after_add():
            self.symbol_grid.selectRow(self.symbol_grid.rowCount() - 1)
            self.symbol_grid.scrollToBottom()
            self.set_parameter_feedback('已加入草稿列表，请点击「保存参数」使配置生效。')
            self._actions.notify('品种已添加到草稿列表。点击“保存参数”可保存并应用。')

        self._open_symbol_dialog_edit(add_symbol=True, on_applied=_after_add)

    def edit_selected_symbol(self):
        selected = self.symbol_grid.selectionModel().selectedRows()
        if len(selected) == 1:
            index = selected[0].row()

            self._open_symbol_dialog_edit(symbol_row=index)
        else:
            self._actions.notify('请先选中一个合约，再点击“编辑合约参数”；也可以双击合约行。')

    def remove_selected_symbols(self, *, all_symbols=False):
        def _apply(dialog):
            settings = dialog.profile.to_settings()
            selected = (
                set(range(len(settings['symbols'])))
                if all_symbols
                else {item.row() for item in self.symbol_grid.selectionModel().selectedRows()}
            )
            if (
                not selected
                or QMessageBox.question(
                    self._parent,
                    '编辑品种预览',
                    f'从参数预览移除 {len(selected)} 个品种？',
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                != QMessageBox.Yes
            ):
                return False
            settings['symbols'] = [symbol for index, symbol in enumerate(settings['symbols']) if index not in selected]
            return dialog.apply_edited_preview(
                DsvProfile.from_settings(settings), expected_hash=dialog.profile.content_hash
            )

        if self.run_symbol_dialog_edit(_apply):
            self.set_parameter_feedback('品种移除已更新到草稿，请点击「保存参数」使配置生效。')

    def import_symbols_preview(self, *, mode='replace'):
        path, _ = QFileDialog.getOpenFileName(self._parent, '导入品种预览', '', '品种表 (*.xlsx *.csv)')
        if not path:
            return
        ok, error_text = self.run_symbol_dialog_edit(
            lambda dialog: (dialog.import_symbols_file(path, mode=mode), dialog.error_label.text())
        )
        if not ok:
            QMessageBox.warning(self._parent, '导入品种', error_text)

    def export_symbols_preview(self):
        self.sync_draft(update_calculator=True, create_dialog=True)
        dialog = self.parameter_dialog()
        path, _ = QFileDialog.getSaveFileName(
            self._parent, '导出品种预览', '品种列表.xlsx', 'Excel (*.xlsx);;CSV (*.csv)'
        )
        if path and not dialog.export_symbols_file(path):
            QMessageBox.warning(self._parent, '导出品种', dialog.error_label.text())

    def export_parameters_preview(self):
        dialog = self.parameter_dialog()
        panel = getattr(self, 'trade_params_panel', None)
        if panel is not None:
            candidate = panel.try_build_profile(dialog.profile)
            if candidate is None:
                return
            if candidate.content_hash != dialog.profile.content_hash:
                dialog.set_preview_profile(candidate, emit_signal=False)
        else:
            candidate = dialog.profile
        window = self._parent
        view = self._get_view() or {}
        live = view.get('configuration', {}).get('live_parameter_save')
        if self._runtime_mode or live:
            self._actions.save(candidate)
            return
        path, _ = QFileDialog.getSaveFileName(window, '保存业务参数', 'dsv-business-settings.json', 'JSON (*.json)')
        if path:
            if not dialog.export_file(path):
                QMessageBox.warning(window, '保存业务参数', dialog.error_label.text())
            else:
                self._actions.notify('参数已保存到文件：' + Path(path).name)

    def algo_execution_page(self, layout: QVBoxLayout) -> None:
        self.algo_execution_panel = AlgoExecutionPanel(
            parent=self._parent,
            runtime_root_resolver=self._resolve_runtime_root,
        )
        layout.addWidget(self.algo_execution_panel)

    def offset_page(self, layout: QVBoxLayout) -> None:
        from online_trader.desktop.calculator import OffsetCalculatorDialog

        calculator = OffsetCalculatorDialog(self.profile, self._parent)
        calculator.setWindowFlags(Qt.Widget)
        calculator.cancel_button.hide()
        calculator.apply_button.setText('应用所选到本地预览')
        self.offset_preview = QLabel('计算结果在此核对')
        self.offset_preview.setWordWrap(True)
        self.offset_market_button = button('一键计算（联网）', self.calculate_market_offsets)
        layout.addLayout(row(self.offset_market_button, self.offset_preview))

        def applied():
            _, preserve = self.sync_draft(update_calculator=False, create_dialog=True)
            if preserve:
                calculator.error_label.setText('交易参数存在未完成的非法输入，请先修正后再应用偏移。')
                self.offset_preview.setText('请先修正交易参数面板中的非法输入。')
                return
            candidate = calculator.result_profile
            dialog = self.parameter_dialog()
            if candidate is not None and dialog.apply_edited_preview(candidate, expected_hash=calculator.base_hash):
                self.offset_preview.setText('所选偏移已应用到主控预览，可保存参数。')
            else:
                calculator.error_label.setText('参数预览已变化，请重新计算后应用。')
            calculator.show()

        calculator.accepted.connect(applied)
        layout.addWidget(calculator, 1)
        self.calculator = calculator

    def calculate_market_offsets(self):
        if self._actions.market_read_busy():
            return
        self.calculator.invalidate()
        self.calculator.error_label.clear()
        if not self._actions.can_read_offset():
            self.offset_preview.setText('请先在「账户与设置」选用有行情凭据的账号。')
            return
        requested = self.calculator.calculation_input()
        if not requested[0].to_record()['settings']['symbols']:
            self.offset_preview.setText('请先在策略参数里添加合约。')
            return
        self._offset_requested_input = requested
        self.offset_preview.setText('正在读取原生日线和当前振幅…')
        try:
            self._actions.read_offset(requested[:3])
        except TraderError as error:
            self._offset_requested_input = None
            detail = str(error) or '无法启动行情读取，请稍后重试。'
            self.calculator.error_label.setText(detail)
            self.offset_preview.setText(detail)
