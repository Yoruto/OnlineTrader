"""Concise Workbench settings panel for optional algorithmic execution.

Follows the design plan UI rules:
- Embedded as a single optional tab under Strategy Parameters; never creates a
  second trading workbench or bypasses Runtime Owner controls.
- Clearly surfaces missing/incompatible module state and fallback reasons.
- Never offers toggles to bypass stop-loss, slippage protection, scheduled
  close, data-gap exit, or account convergence.
- Saves normalized ``algo_execution`` sections via ``save_algo_execution_config``
  so future integration into a unified config file reuses the exact schema.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from online_trader.execution.algorithm_loader import load_optional_algorithm_engine
from online_trader.execution.algorithm_port import (
    ALGO_EXECUTION_CONFIG_FILENAME,
    AlgorithmContractOverride,
    AlgorithmExecutionConfig,
    load_algo_execution_config,
    save_algo_execution_config,
)


_ALGORITHM_ITEMS = (
    ('DIRECT', 'DIRECT · 立即释放全部目标'),
    ('TWAP', 'TWAP · 时间加权均匀拆单'),
)

_LOAD_STATUS_TEXT = {
    'READY': '已就绪（可选算法模块已加载）',
    'DISABLED': '已关闭（使用原生执行，未加载算法模块）',
    'MISSING': '算法模块不可用（未安装，当前使用原生执行）',
    'INCOMPATIBLE': '算法模块版本不兼容（当前使用原生执行）',
    'LOAD_ERROR': '算法模块加载异常（当前使用原生执行）',
}

_SOURCE_TEXT = {
    'DEFAULT': '代码默认值',
    'STANDALONE_FILE': f'独立可选配置文件 ({ALGO_EXECUTION_CONFIG_FILENAME})',
    'EMBEDDED': '主配置内嵌节 (algo_execution)',
}


class AlgoExecutionPanel(QWidget):
    """Optional algorithmic execution settings and read-only runtime status."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        runtime_root_resolver: Callable[[], Path | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._runtime_root_resolver = runtime_root_resolver
        self._loaded_from_root: Path | None = None
        self._contract_overrides: dict[str, AlgorithmContractOverride] = {}
        self._known_contracts: list[str] = []
        self._runtime_status: dict[str, Any] | None = None
        self._offline_probe_result = None

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(10)

        # 1. Read-only runtime status banner
        status_group = QGroupBox('算法模块运行状态（只读）')
        status_layout = QVBoxLayout(status_group)
        self.status_summary_label = QLabel('状态：等待读取配置与运行投影…')
        self.status_summary_label.setWordWrap(True)
        self.status_detail_label = QLabel()
        self.status_detail_label.setWordWrap(True)
        self.safety_note_label = QLabel(
            '安全边界：止损、滑点保护退出、收盘强平、行情断流保护与全账户收敛始终由核心安全路径直接执行，'
            '不受算法拆单延迟；本页保存的配置仅对后续新计划或下次启动 Runtime 生效，不改动当前活动子单。'
        )
        self.safety_note_label.setWordWrap(True)
        status_layout.addWidget(self.status_summary_label)
        status_layout.addWidget(self.status_detail_label)
        status_layout.addWidget(self.safety_note_label)
        root_layout.addWidget(status_group)

        # 2. Global settings form
        global_group = QGroupBox('全局算法执行参数（默认关闭）')
        form = QFormLayout(global_group)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.enabled_check = QCheckBox('启用可选算法执行模块（仅作用于普通开仓）')
        self.enabled_check.toggled.connect(lambda _: self._render_status())
        form.addRow('模块开关：', self.enabled_check)

        self.algorithm_combo = QComboBox()
        for code, label in _ALGORITHM_ITEMS:
            self.algorithm_combo.addItem(label, code)
        self.algorithm_combo.currentIndexChanged.connect(self._update_field_states)
        form.addRow('数量调度算法：', self.algorithm_combo)

        self.algorithm_hint_label = QLabel()
        self.algorithm_hint_label.setWordWrap(True)
        form.addRow('', self.algorithm_hint_label)

        self.adaptive_check = QCheckBox('启用 Adaptive 自适应定价（被动排队 → 对手价 → 激进限价）')
        self.adaptive_check.toggled.connect(self._update_field_states)
        form.addRow('自适应定价：', self.adaptive_check)

        self.aggressive_ticks_spin = QSpinBox()
        self.aggressive_ticks_spin.setRange(0, 50)
        self.aggressive_ticks_spin.setValue(3)
        self.aggressive_ticks_spin.setSuffix(' Tick（按合约真实最小变动价位）')
        form.addRow('激进追单偏移：', self.aggressive_ticks_spin)

        self.twap_duration_spin = QSpinBox()
        self.twap_duration_spin.setRange(5, 14_400)
        self.twap_duration_spin.setValue(120)
        self.twap_duration_spin.setSuffix(' 秒（仅连续可交易时段推进）')
        form.addRow('TWAP 执行时长：', self.twap_duration_spin)

        self.twap_slices_spin = QSpinBox()
        self.twap_slices_spin.setRange(1, 240)
        self.twap_slices_spin.setValue(4)
        self.twap_slices_spin.setSuffix(' 片')
        form.addRow('TWAP 时间片数：', self.twap_slices_spin)

        self.twap_min_slice_spin = QSpinBox()
        self.twap_min_slice_spin.setRange(1, 1_000)
        self.twap_min_slice_spin.setValue(1)
        self.twap_min_slice_spin.setSuffix(' 手')
        form.addRow('TWAP 最小单片手数：', self.twap_min_slice_spin)

        self.max_child_qty_spin = QSpinBox()
        self.max_child_qty_spin.setRange(0, 10_000)
        self.max_child_qty_spin.setValue(0)
        self.max_child_qty_spin.setSpecialValueText('不限（沿用柜台/风控上限）')
        self.max_child_qty_spin.setSuffix(' 手')
        form.addRow('单笔最大子单手数：', self.max_child_qty_spin)

        self.deadline_spin = QSpinBox()
        self.deadline_spin.setRange(0, 86_400)
        self.deadline_spin.setValue(0)
        self.deadline_spin.setSpecialValueText('不限')
        self.deadline_spin.setSuffix(' 秒')
        form.addRow('计划截止时间：', self.deadline_spin)

        self.min_reprice_spin = QSpinBox()
        self.min_reprice_spin.setRange(0, 60_000)
        self.min_reprice_spin.setSingleStep(250)
        self.min_reprice_spin.setValue(1_000)
        self.min_reprice_spin.setSuffix(' ms')
        form.addRow('最小改价间隔：', self.min_reprice_spin)

        self.patience_spin = QSpinBox()
        self.patience_spin.setRange(0, 300_000)
        self.patience_spin.setSingleStep(500)
        self.patience_spin.setValue(3_000)
        self.patience_spin.setSuffix(' ms')
        form.addRow('被动排队等待上限：', self.patience_spin)

        self.velocity_window_spin = QSpinBox()
        self.velocity_window_spin.setRange(100, 60_000)
        self.velocity_window_spin.setSingleStep(500)
        self.velocity_window_spin.setValue(3_000)
        self.velocity_window_spin.setSuffix(' ms')
        form.addRow('短窗口测速周期：', self.velocity_window_spin)

        self.velocity_ticks_spin = QSpinBox()
        self.velocity_ticks_spin.setRange(1, 100)
        self.velocity_ticks_spin.setValue(2)
        self.velocity_ticks_spin.setSuffix(' Tick')
        form.addRow('速度升级激进阈值：', self.velocity_ticks_spin)

        root_layout.addWidget(global_group)

        # 3. Per-contract overrides (Contract > Global > Default)
        override_group = QGroupBox('合约级覆盖（优先级：合约覆盖 > 全局配置 > 代码默认值）')
        override_layout = QVBoxLayout(override_group)

        add_bar = QHBoxLayout()
        self.override_contract_combo = QComboBox()
        self.override_contract_combo.setEditable(True)
        self.override_contract_combo.setMinimumWidth(160)
        self.override_contract_combo.setPlaceholderText('如 SHFE.ag2701')
        self.override_algo_combo = QComboBox()
        self.override_algo_combo.addItem('沿用全局算法', None)
        for code, label in _ALGORITHM_ITEMS[:2]:
            self.override_algo_combo.addItem(label, code)
        self.override_adaptive_combo = QComboBox()
        self.override_adaptive_combo.addItem('Adaptive: 沿用全局', None)
        self.override_adaptive_combo.addItem('Adaptive: 开启', True)
        self.override_adaptive_combo.addItem('Adaptive: 关闭', False)
        self.override_ticks_spin = QSpinBox()
        self.override_ticks_spin.setRange(-1, 50)
        self.override_ticks_spin.setValue(-1)
        self.override_ticks_spin.setSpecialValueText('Tick: 沿用全局')
        self.override_ticks_spin.setSuffix(' Tick')
        self.override_twap_sec_spin = QSpinBox()
        self.override_twap_sec_spin.setRange(0, 14_400)
        self.override_twap_sec_spin.setValue(0)
        self.override_twap_sec_spin.setSpecialValueText('TWAP秒: 沿用全局')
        self.override_twap_sec_spin.setSuffix('s')
        self.override_twap_slices_spin = QSpinBox()
        self.override_twap_slices_spin.setRange(0, 240)
        self.override_twap_slices_spin.setValue(0)
        self.override_twap_slices_spin.setSpecialValueText('片数: 沿用全局')
        self.override_twap_slices_spin.setSuffix('片')

        self.add_override_button = QPushButton('添加/更新覆盖')
        self.add_override_button.clicked.connect(self._upsert_contract_override)
        self.remove_override_button = QPushButton('删除选中覆盖')
        self.remove_override_button.clicked.connect(self._remove_selected_override)
        self.remove_override_button.setEnabled(False)

        for widget in (
            self.override_contract_combo,
            self.override_algo_combo,
            self.override_adaptive_combo,
        ):
            add_bar.addWidget(widget)
        add_bar.addStretch()
        override_layout.addLayout(add_bar)

        parameter_bar = QHBoxLayout()
        for widget in (
            self.override_ticks_spin,
            self.override_twap_sec_spin,
            self.override_twap_slices_spin,
            self.add_override_button,
            self.remove_override_button,
        ):
            parameter_bar.addWidget(widget)
        parameter_bar.addStretch()
        override_layout.addLayout(parameter_bar)

        self.overrides_table = QTableWidget(0, 7)
        self.overrides_table.setHorizontalHeaderLabels([
            '合约', '算法', 'Adaptive', '激进偏移(Tick)', 'TWAP时长(秒)', 'TWAP片数', '生效来源',
        ])
        self.overrides_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.overrides_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.overrides_table.itemSelectionChanged.connect(
            lambda: self.remove_override_button.setEnabled(bool(self.overrides_table.selectedItems())),
        )
        self.overrides_table.verticalHeader().setVisible(False)
        self.overrides_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.overrides_table.setMinimumHeight(130)
        override_layout.addWidget(self.overrides_table)
        root_layout.addWidget(override_group)

        # 4. Action buttons
        action_bar = QHBoxLayout()
        self.reload_button = QPushButton('重新加载配置')
        self.reload_button.clicked.connect(lambda: self.reload_from_disk(force=True))
        self.reset_button = QPushButton('恢复默认（关闭）')
        self.reset_button.clicked.connect(self._reset_defaults)
        self.save_button = QPushButton('保存算法配置')
        self.save_button.clicked.connect(self._save_to_disk)
        self.feedback_label = QLabel()
        self.feedback_label.setWordWrap(True)
        for widget in (self.reload_button, self.reset_button, self.save_button):
            action_bar.addWidget(widget)
        action_bar.addWidget(self.feedback_label, 1)
        root_layout.addLayout(action_bar)

        # 5. Read-only execution quality & slippage summary (section 11)
        metrics_group = QGroupBox('执行效果与方向性滑点统计（只读，按原始理论参考价固定计算）')
        metrics_layout = QVBoxLayout(metrics_group)
        self.metrics_summary_label = QLabel('尚无算法执行计划记录。')
        self.metrics_summary_label.setWordWrap(True)
        metrics_layout.addWidget(self.metrics_summary_label)

        self.metrics_table = QTableWidget(0, 10)
        self.metrics_table.setHorizontalHeaderLabels([
            '合约', '方向', '算法', '目标/成交/未成', '成交率',
            '参考价', '成交均价', '滑点(Tick)', '改价/子单', '状态/耗时',
        ])
        self.metrics_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.metrics_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.metrics_table.verticalHeader().setVisible(False)
        self.metrics_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.metrics_table.setMinimumHeight(140)
        metrics_layout.addWidget(self.metrics_table)
        root_layout.addWidget(metrics_group)
        root_layout.addStretch()

        self._update_field_states()
        self.reload_from_disk(force=False)
        self._render_status()

    def _resolve_root(self) -> Path | None:
        if callable(self._runtime_root_resolver):
            try:
                resolved = self._runtime_root_resolver()
                return Path(resolved).resolve() if resolved is not None else None
            except Exception:
                return None
        return None

    def _update_field_states(self) -> None:
        algo = self.algorithm_combo.currentData()
        is_twap = algo == 'TWAP'
        self.twap_duration_spin.setEnabled(is_twap)
        self.twap_slices_spin.setEnabled(is_twap)
        self.twap_min_slice_spin.setEnabled(is_twap)
        if is_twap:
            self.algorithm_hint_label.setText(
                'TWAP 仅在连续撮合、行情新鲜且允许开仓时推进时间片；休市/断流恢复后平滑续跑，不一次性补发。'
            )
        else:
            self.algorithm_hint_label.setText(
                'DIRECT 立即释放全部目标缺口，可单独配合 Adaptive 三档定价（默认 3 Tick 激进偏移）。'
            )
        adaptive_on = self.adaptive_check.isChecked()
        for widget in (
            self.aggressive_ticks_spin,
            self.patience_spin,
            self.velocity_window_spin,
            self.velocity_ticks_spin,
        ):
            widget.setEnabled(adaptive_on)

    def set_config(self, config: AlgorithmExecutionConfig) -> None:
        self.enabled_check.setChecked(bool(config.enabled))
        idx = self.algorithm_combo.findData(config.algorithm)
        self.algorithm_combo.setCurrentIndex(max(0, idx))
        self.adaptive_check.setChecked(bool(config.adaptive_enabled))
        self.aggressive_ticks_spin.setValue(int(config.aggressive_offset_ticks))
        self.twap_duration_spin.setValue(int(config.twap_duration_seconds))
        self.twap_slices_spin.setValue(int(config.twap_slices))
        self.twap_min_slice_spin.setValue(int(config.twap_min_slice_qty))
        self.max_child_qty_spin.setValue(0 if config.max_child_qty is None else int(config.max_child_qty))
        self.deadline_spin.setValue(0 if config.deadline_seconds is None else int(config.deadline_seconds))
        self.min_reprice_spin.setValue(int(config.min_reprice_interval_ms))
        self.patience_spin.setValue(int(config.patience_timeout_ms))
        self.velocity_window_spin.setValue(int(config.price_velocity_window_ms))
        self.velocity_ticks_spin.setValue(int(config.velocity_aggressive_ticks))
        self._contract_overrides = dict(config.contracts)
        self._render_overrides_table()
        self._update_field_states()

    def build_config(self) -> AlgorithmExecutionConfig:
        max_child = self.max_child_qty_spin.value()
        deadline = self.deadline_spin.value()
        return AlgorithmExecutionConfig(
            enabled=self.enabled_check.isChecked(),
            algorithm=str(self.algorithm_combo.currentData() or 'DIRECT'),
            adaptive_enabled=self.adaptive_check.isChecked(),
            aggressive_offset_ticks=int(self.aggressive_ticks_spin.value()),
            max_child_qty=None if max_child <= 0 else int(max_child),
            deadline_seconds=None if deadline <= 0 else int(deadline),
            min_reprice_interval_ms=int(self.min_reprice_spin.value()),
            price_velocity_window_ms=int(self.velocity_window_spin.value()),
            velocity_aggressive_ticks=int(self.velocity_ticks_spin.value()),
            patience_timeout_ms=int(self.patience_spin.value()),
            twap_duration_seconds=int(self.twap_duration_spin.value()),
            twap_slices=int(self.twap_slices_spin.value()),
            twap_min_slice_qty=int(self.twap_min_slice_spin.value()),
            contracts=dict(self._contract_overrides),
        )

    def _render_overrides_table(self) -> None:
        items = sorted(self._contract_overrides.items())
        self.overrides_table.setRowCount(len(items))
        for row_idx, (cid, ov) in enumerate(items):
            cells = (
                cid,
                ov.algorithm or '沿用全局',
                '沿用全局' if ov.adaptive_enabled is None else ('开启' if ov.adaptive_enabled else '关闭'),
                '沿用全局' if ov.aggressive_offset_ticks is None else str(ov.aggressive_offset_ticks),
                '沿用全局' if ov.twap_duration_seconds is None else str(ov.twap_duration_seconds),
                '沿用全局' if ov.twap_slices is None else str(ov.twap_slices),
                '合约覆盖',
            )
            for col_idx, text in enumerate(cells):
                self.overrides_table.setItem(row_idx, col_idx, QTableWidgetItem(text))

    def _upsert_contract_override(self) -> None:
        cid = self.override_contract_combo.currentText().strip()
        if not cid:
            self.feedback_label.setText('请输入或选择合约代码后再添加覆盖。')
            return
        ticks = self.override_ticks_spin.value()
        twap_sec = self.override_twap_sec_spin.value()
        twap_slices = self.override_twap_slices_spin.value()
        override = AlgorithmContractOverride(
            algorithm=self.override_algo_combo.currentData(),
            adaptive_enabled=self.override_adaptive_combo.currentData(),
            aggressive_offset_ticks=None if ticks < 0 else int(ticks),
            twap_duration_seconds=None if twap_sec <= 0 else int(twap_sec),
            twap_slices=None if twap_slices <= 0 else int(twap_slices),
        )
        if all(
            v is None for v in (
                override.algorithm,
                override.adaptive_enabled,
                override.aggressive_offset_ticks,
                override.twap_duration_seconds,
                override.twap_slices,
            )
        ):
            self.feedback_label.setText('请至少为该合约指定一项非“沿用全局”的覆盖参数。')
            return
        self._contract_overrides[cid] = override
        self._render_overrides_table()
        self.feedback_label.setText(f'已暂存合约 {cid} 覆盖，点击「保存算法配置」写入文件。')

    def _remove_selected_override(self) -> None:
        row = self.overrides_table.currentRow()
        if row < 0:
            return
        item = self.overrides_table.item(row, 0)
        if item is None:
            return
        cid = item.text()
        self._contract_overrides.pop(cid, None)
        self._render_overrides_table()
        self.feedback_label.setText(f'已移除合约 {cid} 覆盖，点击「保存算法配置」生效。')

    def _reset_defaults(self) -> None:
        self.set_config(AlgorithmExecutionConfig())
        self.feedback_label.setText('已恢复默认值（模块关闭、DIRECT、激进偏移 3 Tick），点击保存写入文件。')

    def reload_from_disk(self, *, force: bool = False) -> None:
        if force:
            self._offline_probe_result = None
        root = self._resolve_root()
        if not force and root is not None and root == self._loaded_from_root:
            return
        cfg, meta = load_algo_execution_config(root)
        self._loaded_from_root = root
        self.set_config(cfg)
        if meta.get('status') == 'INVALID_DISABLED':
            self.feedback_label.setText(
                f"配置文件无效已自动禁用（{meta.get('reason_code')}）：{meta.get('detail') or ''}"
            )
        elif root is None:
            self.feedback_label.setText('尚未解析运行目录；连接或选择运行目录后可保存配置文件。')
        elif meta.get('status') == 'LOADED':
            self.feedback_label.setText(f"已加载 {ALGO_EXECUTION_CONFIG_FILENAME}。")
        else:
            self.feedback_label.setText(f'未发现 {ALGO_EXECUTION_CONFIG_FILENAME}，当前显示默认关闭配置。')

    def _save_to_disk(self) -> None:
        root = self._resolve_root()
        if root is None:
            QMessageBox.warning(self, '无法保存算法配置', '当前未定位到 Runtime 运行目录，无法写入配置文件。')
            return
        try:
            cfg = self.build_config()
            saved_path = save_algo_execution_config(root, cfg)
        except Exception as exc:
            QMessageBox.warning(self, '算法配置校验失败', f'无法保存配置：{exc}')
            return
        self._loaded_from_root = root
        self.feedback_label.setText(
            f'已保存至 {saved_path.name}（重启 Runtime 或下一次启动后生效，不改动当前活动子单）。'
        )
        self._render_status()

    def apply_runtime_status(
        self,
        status: Mapping[str, Any] | None,
        *,
        contracts: Iterable[str] = (),
    ) -> None:
        self._runtime_status = dict(status) if isinstance(status, Mapping) else None
        codes = [str(c) for c in dict.fromkeys(contracts) if str(c).strip()]
        if codes and codes != self._known_contracts:
            self._known_contracts = codes
            current = self.override_contract_combo.currentText()
            self.override_contract_combo.clear()
            self.override_contract_combo.addItems(codes)
            if current:
                self.override_contract_combo.setCurrentText(current)
        if self._loaded_from_root is None:
            self.reload_from_disk(force=False)
        self._render_status()

    def _render_status(self) -> None:
        st = self._runtime_status
        if st is None:
            # Offline preview before Runtime connects: only probe availability if
            # the user enabled the checkbox, never importing when disabled.
            if self.enabled_check.isChecked():
                if self._offline_probe_result is None:
                    self._offline_probe_result = load_optional_algorithm_engine(enabled=True)
                probe = self._offline_probe_result
                status_text = _LOAD_STATUS_TEXT.get(probe.status, probe.status)
                detail = (
                    f"本地探测：包版本={probe.package_version or '-'} · API={probe.api_version or '-'} · "
                    f"原因={probe.reason_code}"
                )
            else:
                status_text = _LOAD_STATUS_TEXT['DISABLED']
                detail = '当前尚未连接 Runtime 投影；模块处于默认关闭状态。'
            self.status_summary_label.setText(f'运行状态：{status_text}')
            self.status_detail_label.setText(detail)
            return

        load_status = str(st.get('load_status') or ('READY' if st.get('active') else 'DISABLED'))
        status_text = _LOAD_STATUS_TEXT.get(load_status, load_status)
        source_text = _SOURCE_TEXT.get(str(st.get('config_source') or 'DEFAULT'), str(st.get('config_source')))
        self.status_summary_label.setText(
            f"运行状态：{status_text} · 算法={st.get('algorithm', 'DIRECT')} · "
            f"Adaptive={'开启' if st.get('adaptive_enabled') else '关闭'} · "
            f"激进偏移={st.get('aggressive_offset_ticks', 3)} Tick"
        )
        detail_parts = [
            f'配置来源：{source_text}',
            f"包版本：{st.get('package_version') or '-'} (API v{st.get('api_version') or '-'})",
            f"TWAP：{st.get('twap_duration_seconds', 120)}s / {st.get('twap_slices', 4)}片",
            f"合约覆盖数：{st.get('contract_override_count', 0)}",
            f"运行异常隔离计划数：{st.get('faulted_plan_count', 0)}",
        ]
        reason = st.get('reason_code')
        if reason and reason not in {'OK', 'ALGO_DISABLED'}:
            detail_parts.append(f'降级/状态码：{reason}')
        if st.get('config_detail'):
            detail_parts.append(f"配置诊断：{st['config_detail']}")
        self.status_detail_label.setText(' · '.join(detail_parts))
        self._render_metrics(st.get('metrics'))

    def _render_metrics(self, metrics: Mapping[str, Any] | None) -> None:
        if not isinstance(metrics, Mapping) or int(metrics.get('total_plans') or 0) <= 0:
            self.metrics_summary_label.setText('尚无算法执行计划记录（滑点按交易意图创建时的理论参考价计算，含未成交统计）。')
            self.metrics_table.setRowCount(0)
            return
        fill_rate = metrics.get('overall_fill_rate')
        fill_rate_text = '-' if fill_rate is None else f'{float(fill_rate) * 100:.1f}%'
        avg_slip = metrics.get('avg_slippage_ticks')
        slip_text = '不可计算' if avg_slip is None else f'{avg_slip} Tick'
        self.metrics_summary_label.setText(
            f"计划总数：{metrics.get('total_plans', 0)}（进行中 {metrics.get('active_plans', 0)} / "
            f"已结束 {metrics.get('completed_plans', 0)}） · "
            f"总成交/目标：{metrics.get('total_filled_qty', 0)}/{metrics.get('total_target_qty', 0)} 手"
            f"（未成 {metrics.get('total_unfilled_qty', 0)} 手，成交率 {fill_rate_text}） · "
            f"平均方向性滑点：{slip_text}（样本 {metrics.get('slippage_sample_count', 0)}） · "
            f"子单 {metrics.get('total_child_orders', 0)} 笔 / 撤单改价 {metrics.get('total_reprice_cancels', 0)} 次"
        )
        rows = list(metrics.get('recent_plans') or ())
        self.metrics_table.setRowCount(len(rows))
        for row_idx, item in enumerate(rows):
            if not isinstance(item, Mapping):
                continue
            rate_val = item.get('fill_rate')
            rate_str = '-' if rate_val is None else f'{float(rate_val) * 100:.0f}%'
            slip_val = item.get('slippage_ticks')
            slip_str = '-' if slip_val is None else str(slip_val)
            dur = item.get('duration_ms')
            status_str = str(item.get('status') or '-')
            if dur is not None:
                status_str = f'{status_str} ({dur}ms)'
            algo_label = str(item.get('algorithm') or 'DIRECT')
            if item.get('adaptive_enabled'):
                algo_label += f"+Adp({item.get('aggressive_offset_ticks', 3)}T)"
            cells = (
                str(item.get('contract_id') or '-'),
                str(item.get('direction') or '-'),
                algo_label,
                f"{item.get('target_qty', 0)}/{item.get('filled_qty', 0)}/{item.get('unfilled_qty', 0)}",
                rate_str,
                str(item.get('theory_reference_price') or '-'),
                str(item.get('avg_fill_price') or '-'),
                slip_str,
                f"{item.get('reprice_cancel_count', 0)}/{item.get('child_order_count', 0)}",
                status_str,
            )
            for col_idx, text in enumerate(cells):
                self.metrics_table.setItem(row_idx, col_idx, QTableWidgetItem(text))
