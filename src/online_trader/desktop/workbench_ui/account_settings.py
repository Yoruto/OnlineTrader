"""Account selection, account cards and local Workbench preferences."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QCheckBox, QComboBox, QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget

from online_trader.desktop.workbench_ui.widgets import button, group, row


@dataclass(frozen=True, slots=True)
class AccountPickerState:
    choices: Sequence[tuple[str, str | None]]
    selected_id: str | None = None
    can_switch: bool = False
    can_manage: bool = False
    can_attach: bool = False


def yuan(amount: str | None) -> str:
    if amount is None:
        return '—'
    return f'{amount[0]}¥{amount[1:]}' if amount[:1] in ('+', '-') else f'¥{amount}'


class AccountSettingsPanel:
    def __init__(self, *, settings: QSettings, get_picker_state: Callable[[], AccountPickerState]) -> None:
        self._settings = settings
        self._get_picker_state = get_picker_state
        self.account_picker = QComboBox()
        self.account_picker.setMinimumWidth(300)
        self.home_account_type = QLabel(objectName='homeAccountType')
        self.home_account = QLabel()
        self.home_account.setTextFormat(Qt.PlainText)
        self.home_money: dict[str, tuple[QLabel, QLabel]] = {}
        self.font_size = QSpinBox()
        self.font_size.setRange(8, 13)
        self.font_size.setValue(settings.value('font_size', 12, int))

    def build_account(
        self,
        layout: QVBoxLayout,
        *,
        select_account: Callable[[], None],
        manage: QPushButton,
        session: QPushButton,
        refresh: QPushButton,
        attach: QPushButton,
        status_labels: Sequence[QLabel],
        show_paired_log: Callable[[], None] | None,
    ) -> None:
        self._manage = manage
        self._attach = attach
        account = group('账号信息', layout)
        account.addLayout(row(self.home_account_type, self.home_account))
        self._switch = button('切换账号', select_account)
        account.addLayout(row(QLabel('模拟盘账号：'), self.account_picker, self._switch, manage))
        account.addWidget(QLabel('模拟盘初次默认使用 SimNow；账号及口令在「账户管理」中保存。'))
        account.addLayout(row(session, refresh, attach))
        for label in status_labels:
            account.addWidget(label)
        self.reload_accounts()

        funds = group('账号资金', layout, horizontal=True)
        for key, name, note in (
            ('today_pnl', '当日权益变动', '相比上一交易日结算'),
            ('float_profit', '浮动盈亏', '当前账户持仓'),
            ('available', '可用资金', '保证金占用 —'),
        ):
            card = group(name, funds, stretch=1)
            value = QLabel('—', objectName='homeMoney')
            caption = QLabel(note)
            card.addWidget(value)
            card.addWidget(caption)
            self.home_money[key] = value, caption
        if show_paired_log is not None:
            comparison = group('夜盘对照', layout)
            comparison.addWidget(QLabel('当前连接范围已绑定 SimNow 账号'))
            comparison.addWidget(button('查看运行日志', show_paired_log))
        layout.addStretch()

    def reload_accounts(self) -> None:
        state = self._get_picker_state()
        picker = self.account_picker
        picker.clear()
        for label, account_id in state.choices:
            picker.addItem(label, account_id)
        index = picker.findData(state.selected_id) if state.selected_id else -1
        if index >= 0:
            picker.setCurrentIndex(index)
        picker.setEnabled(state.can_switch)
        self._switch.setEnabled(state.can_switch)
        self._manage.setEnabled(state.can_manage)
        self._attach.setEnabled(state.can_attach)

    def selected_account_id(self) -> str | None:
        return self.account_picker.currentData()

    def render_identity(self, account_type: str, account_login: str) -> None:
        label = self.home_account_type
        label.setText(account_type)
        live = account_type == '正常账户'
        if label.property('live') != live:
            label.setProperty('live', live)
            label.style().unpolish(label)
            label.style().polish(label)
        label.setVisible(bool(account_type))
        self.home_account.setText('当前账号 ' + account_login)

    def render_funds(self, funds: Mapping[str, str | None]) -> None:
        for key, (value, caption) in self.home_money.items():
            amount = funds.get(key)
            value.setText(yuan(amount))
            if key == 'available':
                caption.setText(f'保证金占用 {yuan(funds.get("margin"))}')
            else:
                color = '#172438'
                if amount and amount.startswith('+'):
                    color = '#a22c37'
                elif amount and amount.startswith('-'):
                    color = '#07634d'
                style = f'color: {color};'
                if value.styleSheet() != style:
                    value.setStyleSheet(style)

    def build_system(
        self,
        layout: QVBoxLayout,
        *,
        sound_settings: QWidget,
        tray_preference: QWidget,
        recover: Callable[[], None] | None,
        fit_screen: Callable[[], None],
        show_license: Callable[[], None],
        show_about: Callable[[], None] | None = None,
        set_candles_visible: Callable[[bool], None],
        set_equity_visible: Callable[[bool], None],
    ) -> None:
        layout.addWidget(sound_settings)
        if recover is not None:
            recovery = group('运行恢复', layout)
            self._recovery_button = button('强制恢复工作台', recover)
            recovery.addWidget(self._recovery_button)
            self._recovery_status = QLabel('核对原执行器及空仓退出状态，恢复后保持停止开仓。')
            self._recovery_status.setWordWrap(True)
            recovery.addWidget(self._recovery_status)
        appearance = group('界面偏好', layout)
        appearance.addWidget(tray_preference)
        appearance.addLayout(row(QLabel('字号'), self.font_size, button('按屏幕自适应', fit_screen)))
        if show_about is not None:
            appearance.addLayout(row(button('关于 OnlineTrader', show_about), button('授权状态', show_license)))
        else:
            appearance.addWidget(button('授权状态', show_license))
        for title, key, default, set_visible in (
            ('显示 K 线图', 'show_candles', False, set_candles_visible),
            (
                '显示权益曲线',
                'show_equity',
                self._settings.value('show_charts', True, bool),
                set_equity_visible,
            ),
        ):
            chart = QCheckBox(title)
            chart.setChecked(self._settings.value(key, default, bool))
            set_visible(chart.isChecked())
            chart.toggled.connect(set_visible)
            chart.toggled.connect(lambda visible, setting=key: self._settings.setValue(setting, visible))
            appearance.addWidget(chart)
        layout.addStretch()

    def set_recovery_busy(self, busy: bool) -> None:
        self._recovery_button.setDisabled(busy)
        self._recovery_button.setText('正在恢复工作台…' if busy else '强制恢复工作台')

    def set_recovery_status(self, message: str) -> None:
        self._recovery_status.setText(message)
