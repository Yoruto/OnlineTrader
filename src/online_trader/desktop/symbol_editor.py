"""One instrument at a time, with a fixed footer and atomic preview updates."""
from decimal import Decimal
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QPushButton, QScrollArea, QSizePolicy, QTabWidget, QVBoxLayout, QWidget)

from online_trader.configuration.dsv import MAX_SYMBOLS
from online_trader.configuration.editor import EditError, form_values, integer_text, number_text, profile_from_form
from online_trader.configuration.instrument_identity import validate_configured_contract
from online_trader.configuration.rollover import filter_active_contracts
from online_trader.configuration.symbol_csv import PRODUCT_NAMES, match_contract_catalog, resolve_contract, suggest_contracts
from online_trader.domain.values import decimal_text
from online_trader.errors import TraderError


MAX_CONTRACT_SUGGESTIONS = 6
MAX_RUNTIME_SYMBOLS = MAX_SYMBOLS


def fit_dialog(dialog, width, height):
    """Reserve room for the native frame and taskbar, including scaled displays."""
    available = dialog.screen().availableGeometry()
    width, height = min(width, available.width() - 40), min(height, available.height() - 64)
    dialog.resize(width, height)
    parent = dialog.parentWidget()
    center = parent.frameGeometry().center() if parent else available.center()
    dialog.move(max(available.left() + 10, min(center.x() - width // 2, available.right() - width - 10)),
                max(available.top() + 30, min(center.y() - height // 2, available.bottom() - height - 30)))


class SymbolEditorDialog(QDialog):
    def __init__(self, profile, parent=None, *, symbol_row=None, contract_catalog=None, catalog_loader=None,
                 max_symbols=MAX_RUNTIME_SYMBOLS, save_current_contract=False):
        super().__init__(parent)
        self.base_profile, self.base_hash = profile, profile.content_hash
        self.symbol_row = symbol_row
        self.max_symbols = max_symbols
        self.result_profile = self.result_symbol = None
        self._catalog_loader = catalog_loader
        self._catalog_loading = False
        self._catalog_error: str | None = None
        self._contract_catalog = None if contract_catalog is None else tuple(filter_active_contracts(contract_catalog))
        rows = form_values(profile)['symbols']
        if symbol_row is not None and not 0 <= symbol_row < len(rows):
            raise TraderError('E_CONFIG_EDIT', '请选择一个有效品种。')
        self.adding = symbol_row is None
        source = ({'name': '', 'code': '', 'open_offset': '0', 'stop_offset': '0', 'profit_offset': '0',
                   'order_volume': '自动', 'half_close_ratio': '0.5', 'hysteresis_points': '0', 'code_new': ''}
                  if self.adding else rows[symbol_row])
        title = '添加监控合约' if self.adding else '编辑合约参数'
        self.setWindowTitle('OnlineTrader · ' + title)
        self.setMinimumSize(420, 300)
        self.setSizeGripEnabled(True)
        self.setStyleSheet('QLineEdit { min-height: 27px; padding: 2px 7px; }'
                           'QLineEdit[invalid="true"] { border: 1px solid #c83a36; }'
                           'QPushButton { min-height: 30px; padding: 2px 14px; }')
        layout = QVBoxLayout(self); layout.setContentsMargins(18, 14, 18, 14); layout.setSpacing(10)
        heading = QLabel(title); heading.setStyleSheet('font-size: 18px; font-weight: bold;')
        layout.addWidget(heading)
        self.scroll = QScrollArea(); self.scroll.setWidgetResizable(True); self.scroll.setFrameShape(QScrollArea.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        body = QWidget(); content = QVBoxLayout(body); content.setContentsMargins(0, 0, 10, 0); content.setSpacing(12)
        self.fields = {}

        def field(key, label, value, form, placeholder=''):
            edit = QLineEdit(str(value)); edit.setObjectName('symbol_' + key); edit.setAccessibleName(label)
            edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            edit.setPlaceholderText(placeholder); self.fields[key] = edit; form.addRow(label, edit)
            return edit

        identity = QFormLayout(); identity.setVerticalSpacing(9)
        identity.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        field('code', '合约代码 *', source['code'], identity, '例如 cu2701、铜2701 或 SHFE.cu2701')
        self.contract_hint = QLabel('填写具体月份的合约，名称会自动补全。'); self.contract_hint.setWordWrap(True)
        self.contract_hint.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.contract_hint.setStyleSheet('color: #63738a;')
        self.retry_catalog_button = QPushButton('重试加载')
        self.retry_catalog_button.setObjectName('symbol_retry_catalog')
        self.retry_catalog_button.setAccessibleName('重试加载合约目录')
        self.retry_catalog_button.setAutoDefault(False)
        self.retry_catalog_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.retry_catalog_button.hide()
        hint_layout = QHBoxLayout()
        hint_layout.setContentsMargins(0, 0, 0, 0)
        hint_layout.setSpacing(8)
        hint_layout.addWidget(self.contract_hint, 1)
        hint_layout.addWidget(self.retry_catalog_button, 0, Qt.AlignTop)
        identity.addRow('', hint_layout)
        self.suggestion_list = QListWidget()
        self.suggestion_list.setObjectName('symbol_contract_suggestions')
        self.suggestion_list.setAccessibleName('匹配合约列表')
        self.suggestion_list.setFocusPolicy(Qt.NoFocus)
        self.suggestion_list.setSelectionMode(QListWidget.SingleSelection)
        self.suggestion_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.suggestion_list.setStyleSheet(
            'QListWidget { border: 1px solid #d0d7e2; border-radius: 4px; background: #ffffff; }'
            'QListWidget::item { padding: 4px 8px; }'
            'QListWidget::item:hover { background: #eef4ff; }'
            'QListWidget::item:selected { background: #dbeafe; color: #172438; }'
        )
        self.suggestion_list.hide()
        identity.addRow('', self.suggestion_list)
        field('name', '品种名称 *', source['name'], identity, '自动补全后也可以自行修改')
        content.addLayout(identity)
        self.parameter_tabs = QTabWidget()
        self.parameter_tabs.setAccessibleName('合约参数分类')
        offsets_page = QWidget()
        advanced_page = QWidget()
        self.parameter_tabs.addTab(offsets_page, '常用偏移')
        self.parameter_tabs.addTab(advanced_page, '进阶参数')
        content.addWidget(self.parameter_tabs)
        content.addStretch()
        form = QFormLayout(offsets_page)
        form.setVerticalSpacing(9)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        for key, label in (('open_offset', '开仓（点）'), ('stop_offset', '止损（点）'), ('profit_offset', '止盈（点）')):
            field(key, label, source[key], form)
        defaults = QLabel('偏移填 0 时启动将沿用默认值：开仓 100、止损 15、止盈 60（开启自动偏移时按日线重算）。')
        defaults.setWordWrap(True); defaults.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        defaults.setStyleSheet('color: #63738a;'); form.addRow(defaults)
        advanced = QFormLayout(advanced_page)
        advanced.setVerticalSpacing(9)
        advanced.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        volume = QWidget(); volume_row = QHBoxLayout(volume); volume_row.setContentsMargins(0, 0, 0, 0)
        self.volume_mode = QComboBox(); self.volume_mode.setAccessibleName('下单方式')
        self.volume_mode.addItems(['自动计算手数', '固定手数'])
        self.volume_input = QLineEdit('1' if source['order_volume'] == '自动' else source['order_volume'])
        self.volume_input.setAccessibleName('固定手数'); self.volume_input.setObjectName('symbol_order_volume')
        self.volume_input.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.fields['order_volume'] = self.volume_input
        volume_row.addWidget(self.volume_mode); volume_row.addWidget(self.volume_input); volume_row.addWidget(QLabel('手'))
        advanced.addRow('下单手数', volume)
        field('half_close_ratio', '半仓比例（%）', decimal_text(Decimal(source['half_close_ratio']) * 100), advanced)
        field('hysteresis_points', '滞回点', source['hysteresis_points'], advanced)
        field('code_new', '候选换月合约', source.get('code_new', ''), advanced, '选填，例如 cu2702')
        self.volume_mode.currentIndexChanged.connect(lambda index: self.volume_input.setEnabled(index == 1))
        self.volume_mode.setCurrentIndex(0 if source['order_volume'] == '自动' else 1)
        self.volume_input.setEnabled(self.volume_mode.currentIndex() == 1)
        self.scroll.setWidget(body); layout.addWidget(self.scroll, 1)
        self.error_label = QLabel(); self.error_label.setTextFormat(Qt.PlainText); self.error_label.setWordWrap(True)
        self.error_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.error_label.setStyleSheet('color: #b42318;'); self.error_label.hide(); layout.addWidget(self.error_label)
        footer = QWidget(); footer.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        actions = QHBoxLayout(footer); actions.setContentsMargins(0, 5, 0, 0)
        self.save_note = QLabel('确认后写入参数草稿。')
        self.save_note.setWordWrap(True)
        self.save_note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        actions.addWidget(self.save_note, 1)
        self.cancel_button = QPushButton('取消'); self.cancel_button.setAutoDefault(False)
        self.confirm_button = QPushButton('添加到草稿' if self.adding else '更新草稿')
        self.confirm_button.setDefault(True)
        self.confirm_button.setStyleSheet('background: #245bcb; color: white;')
        actions.addWidget(self.cancel_button); actions.addWidget(self.confirm_button); layout.addWidget(footer)
        self.cancel_button.clicked.connect(self.reject); self.confirm_button.clicked.connect(self.validate_symbol)
        self._auto_name = ''
        self._suggestion_codes = []
        self.retry_catalog_button.clicked.connect(self.start_catalog_load)
        self.suggestion_list.itemClicked.connect(self._on_suggestion_selected)
        self.suggestion_list.itemActivated.connect(self._on_suggestion_selected)
        self.fields['code'].textChanged.connect(self._on_code_changed)
        self.fields['code'].textEdited.connect(self._refresh_contract_suggestions)
        self.fields['code'].editingFinished.connect(self._normalize_contract)
        self._sync_contract()
        if save_current_contract and not self.adding:
            original_code = source['code']

            def update_save_label():
                try:
                    same_contract = resolve_contract(self.fields['code'].text().strip()) == original_code
                except TraderError:
                    same_contract = False
                self.confirm_button.setText('保存此合约' if same_contract else '更新换约草稿')
                self.save_note.setText('仅提交当前合约的参数。' if same_contract else '更换合约代码后，请在列表核对并保存。')

            self.fields['code'].textChanged.connect(update_save_label)
            update_save_label()
        fit_dialog(self, 620, 610)
        self.fields['code' if self.adding else 'open_offset'].setFocus()

    def _catalog_error_hint(self) -> str:
        code = self._catalog_error or 'E_CONTRACT_CATALOG'
        return f'合约目录加载失败（{code}），请手动填写完整合约代码（例如 cu2701 或 SHFE.cu2701）。'

    def _update_retry_catalog_button(self) -> None:
        can_retry = (
            self._catalog_loader is not None
            and not self._catalog_loading
            and self._contract_catalog is None
            and self._catalog_error is not None
        )
        self.retry_catalog_button.setVisible(can_retry)

    def start_catalog_load(self):
        if self._contract_catalog is not None or self._catalog_loader is None or self._catalog_loading:
            return
        self._catalog_loading = True
        self._catalog_error = None
        self._update_retry_catalog_button()
        self.contract_hint.setText('正在加载可选期货合约；也可以直接输入完整合约代码。')
        try:
            started = self._catalog_loader()
        except Exception:
            started = False
        if started is False and self._catalog_loading:
            self.set_contract_catalog_error('E_CONTRACT_CATALOG')

    def set_contract_catalog(self, contracts):
        self._contract_catalog = None if contracts is None else tuple(filter_active_contracts(contracts))
        self._catalog_loading = False
        self._catalog_error = None
        self._update_retry_catalog_button()
        self._refresh_contract_suggestions(self.fields['code'].text())

    def set_contract_catalog_error(self, code):
        self._catalog_loading = False
        self._catalog_error = str(code or 'E_CONTRACT_CATALOG')
        self._update_retry_catalog_button()
        self._set_suggestions(())
        text = self.fields['code'].text().strip()
        try:
            resolve_contract(text)
        except TraderError:
            self.contract_hint.setText(self._catalog_error_hint())

    def _set_suggestions(self, matches):
        codes = list(matches[:MAX_CONTRACT_SUGGESTIONS])
        if codes != self._suggestion_codes:
            self._suggestion_codes = codes
            self.suggestion_list.clear()
            for code in codes:
                product = PRODUCT_NAMES.get(re.sub(r'\d+$', '', code), '')
                label = f'{code}  ·  {product}' if product else code
                item = QListWidgetItem(label)
                item.setData(Qt.UserRole, code)
                self.suggestion_list.addItem(item)
        if codes:
            row_height = self.suggestion_list.sizeHintForRow(0)
            if row_height <= 0:
                row_height = 28
            visible_rows = min(len(codes), MAX_CONTRACT_SUGGESTIONS)
            self.suggestion_list.setFixedHeight(row_height * visible_rows + 6)
            self.suggestion_list.show()
        else:
            self.suggestion_list.hide()

    def _on_code_changed(self, text):
        self._sync_contract()

    def _on_suggestion_selected(self, item):
        if item is None:
            return
        code = item.data(Qt.UserRole) or item.text()
        self._set_suggestions(())
        self.fields['code'].setText(code)
        self._sync_contract()

    def _refresh_contract_suggestions(self, text):
        try:
            resolve_contract(text.strip())
        except TraderError:
            pass
        else:
            self._set_suggestions(())
            return

        matches, _ = suggest_contracts(text, self._contract_catalog, limit=MAX_CONTRACT_SUGGESTIONS)
        self._set_suggestions(matches)
        if matches:
            self.contract_hint.setText(f'找到 {len(matches)} 个可选合约，点击下方列表即可选中。')
        elif self._catalog_loading:
            self.contract_hint.setText('正在加载可选期货合约；也可以直接输入完整合约代码。')
        elif self._contract_catalog is not None:
            if text.strip():
                self.contract_hint.setText('当前目录没有匹配合约；可继续输入或手动填写完整代码。')
            elif not self._contract_catalog:
                self.contract_hint.setText('当前合约目录为空；请直接输入完整合约代码（例如 cu2701 或 SHFE.cu2701）。')
            else:
                self.contract_hint.setText('支持品种简称（如 ag、白银）从目录匹配，或直接输入完整代码。')
        else:
            if self._catalog_error is not None:
                self.contract_hint.setText(self._catalog_error_hint())
            else:
                self.contract_hint.setText('合约目录未加载；请直接输入完整合约代码（例如 cu2701 或 SHFE.cu2701）。')

    def _sync_contract(self):
        try: code = resolve_contract(self.fields['code'].text().strip())
        except TraderError:
            if not self._catalog_loading and self._contract_catalog is None:
                if self._catalog_error is not None:
                    self.contract_hint.setText(self._catalog_error_hint())
                else:
                    self.contract_hint.setText('合约目录未加载；请直接输入完整合约代码（例如 cu2701 或 SHFE.cu2701）。')
            return None
        name = PRODUCT_NAMES.get(re.sub(r'\d+$', '', code), '')
        self.contract_hint.setText('已识别：' + code)
        current = self.fields['name'].text()
        if name and current in ('', self._auto_name): self.fields['name'].setText(name)
        self._auto_name = name
        return code

    def _normalize_contract(self):
        try: self.fields['code'].setText(resolve_contract(self.fields['code'].text().strip()))
        except TraderError: pass

    @staticmethod
    def _set_invalid(widget, invalid):
        if bool(widget.property('invalid')) == invalid:
            return
        widget.setProperty('invalid', invalid)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _failure(self, key, message):
        self.error_label.setText(message); self.error_label.show()
        widget = self.fields.get(key, self.fields['code'])
        for index in range(self.parameter_tabs.count()):
            if self.parameter_tabs.widget(index).isAncestorOf(widget):
                self.parameter_tabs.setCurrentIndex(index)
                break
        self._set_invalid(widget, True)
        widget.setFocus(); widget.selectAll(); self.scroll.ensureWidgetVisible(widget)
        return False

    def validate_symbol(self):
        for widget in self.fields.values():
            self._set_invalid(widget, False)
        self.error_label.hide()
        if self.adding and len(self.base_profile.to_settings()['symbols']) >= self.max_symbols:
            return self._failure('code', f'最多监控 {self.max_symbols} 个品种，请先移除不需要的品种。')
        self._sync_contract()
        row = {key: widget.text().strip() for key, widget in self.fields.items()}
        try:
            row['code'] = validate_configured_contract(row['code'])
        except TraderError as error:
            if error.code == 'E_SYMBOL_EXPIRED':
                return self._failure('code', f'合约 {resolve_contract(row["code"])} 已过期或到期月份不合法，请选择未到期的期货合约。')
            return self._failure('code', '请填写带月份的合约代码，例如 cu2701 或 SHFE.cu2701。')
        if row.get('code_new'):
            try:
                row['code_new'] = validate_configured_contract(row['code_new'])
            except TraderError as error:
                if error.code == 'E_SYMBOL_EXPIRED':
                    return self._failure('code_new', f'候选换月合约 {resolve_contract(row["code_new"])} 已过期或到期月份不合法，请重新选择或留空。')
                return self._failure('code_new', '候选换月合约需要填写具体月份，或留空。')
        if not row['name']: return self._failure('name', '请填写品种名称。')
        existing = self.base_profile.to_settings()['symbols']
        if any(item['code'] == row['code'] for index, item in enumerate(existing) if index != self.symbol_row):
            return self._failure('code', '这个合约已在列表中，请选中原品种后编辑。')
        row['order_volume'] = '自动' if self.volume_mode.currentIndex() == 0 else row['order_volume']
        if self.volume_mode.currentIndex() == 1:
            try:
                if integer_text(row['order_volume'], 'order_volume') < 1: raise ValueError()
            except (TraderError, ValueError):
                return self._failure('order_volume', '固定手数请填写大于等于 1 的整数；自动下单请选“自动计算手数”。')
        try:
            percent = Decimal(number_text(row['half_close_ratio'], 'half_close_ratio'))
            if percent > 100: return self._failure('half_close_ratio', '半仓比例请填写 0～100 之间的百分数。')
            row['half_close_ratio'] = decimal_text(percent / 100)
        except TraderError: return self._failure('half_close_ratio', '半仓比例请填写 0～100 之间的百分数。')
        values = form_values(self.base_profile)
        index = len(existing) if self.adding else self.symbol_row
        if self.adding: values['symbols'].append(row)
        else: values['symbols'][index] = row
        try: candidate = profile_from_form(self.base_profile, values)
        except EditError as error:
            key = error.path.rsplit('.', 1)[-1]
            messages = {'open_offset': '开仓请填写大于等于 0 的数字。', 'stop_offset': '止损请填写大于等于 0 的数字。',
                        'profit_offset': '止盈请填写大于等于 0 的数字。', 'order_volume': '固定手数请填写正整数。',
                        'hysteresis_points': '滞回点请填写大于等于 0 的数字。', 'code_new': '候选换月合约需要填写具体月份，或留空。'}
            return self._failure(key, messages.get(key, '名称或参数格式不正确，请检查填写内容。'))
        self.result_profile = candidate; self.result_symbol = candidate.to_settings()['symbols'][index]
        self.accept(); return True
