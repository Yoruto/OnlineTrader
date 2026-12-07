from datetime import date
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.files import load_profile
from online_trader.configuration.symbol_csv import suggest_contracts
from online_trader.desktop.editor import ParameterEditorDialog
from online_trader.desktop.settings import SettingsDialog
from online_trader.desktop.symbol_editor import SymbolEditorDialog


class SymbolEditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.profile, self.manifest = load_confirmed_baseline()
        self.windows = []

    def tearDown(self):
        for window in reversed(self.windows):
            window.close(); window.deleteLater()
        self.app.processEvents()

    def dialog(self, row=None):
        dialog = SymbolEditorDialog(self.profile, symbol_row=row)
        self.windows.append(dialog)
        return dialog

    def test_add_alias_name_and_parameters_are_applied_atomically(self):
        dialog = self.dialog()
        dialog.fields['code'].setText('铜2701')
        self.assertEqual(dialog.fields['name'].text(), '铜')
        dialog.fields['stop_offset'].setText('12.5')
        dialog.volume_mode.setCurrentIndex(1)
        dialog.volume_input.setText('2')
        dialog.fields['half_close_ratio'].setText('40')
        self.assertTrue(dialog.validate_symbol())
        row = dialog.result_symbol
        self.assertEqual((row['code'], row['name'], row['stop_offset'], row['order_volume'], row['half_close_ratio']),
                         ('SHFE.cu2701', '铜', 12.5, 2, 0.4))
        result = dialog.result_profile.to_settings()
        self.assertEqual(result['symbols'][:-1], self.profile.to_settings()['symbols'])
        for section in ('trade', 'schedule', 'auto_offset'):
            self.assertEqual(result[section], self.profile.to_settings()[section])
        self.assertEqual(len(self.profile.to_settings()['symbols']), 5)

    def test_cancel_add_and_edit_never_publish_partial_changes(self):
        for row in (None, 0):
            dialog = self.dialog(row)
            dialog.fields['code'].setText('cu2701')
            dialog.fields['stop_offset'].setText('123')
            dialog.cancel_button.click()
            self.assertEqual(dialog.result(), QDialog.Rejected)
            self.assertIsNone(dialog.result_profile)
            self.assertIsNone(dialog.result_symbol)

    def test_edit_retains_unedited_values_and_custom_name(self):
        dialog = self.dialog(4)
        dialog.fields['name'].setText('自定义白银')
        dialog.fields['code'].setText('ag2702')
        self.assertEqual(dialog.fields['name'].text(), '自定义白银')
        self.assertTrue(dialog.validate_symbol())
        row = dialog.result_symbol
        self.assertEqual(row['code'], 'SHFE.ag2702')
        self.assertEqual(row['code_new'], 'SHFE.ag2702')
        self.assertEqual(row['half_close_ratio'], 0.4)
        self.assertEqual(dialog.result_profile.to_settings()['symbols'][:4], self.profile.to_settings()['symbols'][:4])

    def test_name_tracks_known_product_until_manually_changed(self):
        dialog = self.dialog()
        dialog.fields['code'].setText('cu2701'); dialog.fields['code'].setText('rb2701')
        self.assertEqual(dialog.fields['name'].text(), '螺纹钢')
        dialog.fields['name'].setText('自定义'); dialog.fields['code'].setText('cu2701')
        self.assertEqual(dialog.fields['name'].text(), '自定义')

    def test_duplicate_and_invalid_values_stay_open_with_inline_errors(self):
        dialog = self.dialog()
        self.assertFalse(dialog.validate_symbol())
        self.assertIn('合约代码', dialog.error_label.text())
        dialog.fields['code'].setText('p2701')
        self.assertFalse(dialog.validate_symbol()); self.assertIn('已在列表', dialog.error_label.text())
        dialog.fields['code'].setText('cu2701'); dialog.fields['stop_offset'].setText('-1')
        self.assertFalse(dialog.validate_symbol()); self.assertIn('止损请填写大于等于 0 的数字。', dialog.error_label.text())
        dialog.fields['stop_offset'].setText('12'); dialog.fields['half_close_ratio'].setText('101')
        self.assertFalse(dialog.validate_symbol()); self.assertEqual(dialog.parameter_tabs.currentIndex(), 1)
        self.assertIn('0～100', dialog.error_label.text())
        self.assertIsNone(dialog.result_profile)

    def test_fixed_quantity_needs_positive_integer_and_auto_preserves_zero(self):
        for invalid in ('0', '自动', '1.5', '-1', '2147483648'):
            dialog = self.dialog(); dialog.fields['code'].setText('cu2701')
            dialog.volume_mode.setCurrentIndex(1); dialog.volume_input.setText(invalid)
            self.assertFalse(dialog.validate_symbol())
            self.assertIn('固定手数', dialog.error_label.text())
        dialog.volume_mode.setCurrentIndex(0)
        self.assertTrue(dialog.validate_symbol()); self.assertEqual(dialog.result_symbol['order_volume'], 0)

    def test_footer_is_inside_small_dialog_with_advanced_fields_and_error(self):
        dialog = self.dialog(); dialog.show(); dialog.resize(480, 360)
        dialog.parameter_tabs.setCurrentIndex(1); dialog.fields['code'].setText('cu2701')
        dialog.fields['half_close_ratio'].setText('101'); dialog.validate_symbol()
        self.app.processEvents()
        for button in (dialog.confirm_button, dialog.cancel_button):
            self.assertTrue(button.isVisible())
            top_left = button.mapTo(dialog, QPoint(0, 0))
            self.assertTrue(dialog.rect().contains(top_left))
            self.assertTrue(dialog.rect().contains(top_left + QPoint(button.width() - 1, button.height() - 1)))

    def test_main_entry_add_edit_cancel_and_saved_file_round_trip(self):
        settings = SettingsDialog(baseline_loader=lambda: (self.profile, self.manifest)); self.windows.append(settings)
        with patch.object(SymbolEditorDialog, 'exec', side_effect=AssertionError('nested exec must not be called')):
            self.assertTrue(settings.open_edit_preview(add_symbol=True))
            dialog = settings._symbol_editor
            self.assertIsNotNone(dialog)
            dialog.fields['code'].setText('cu2701')
            dialog.confirm_button.click()
            self.app.processEvents()
            self.assertIsNone(settings._symbol_editor)

            self.assertTrue(settings.open_edit_preview(symbol_row=5))
            dialog = settings._symbol_editor
            self.assertIsNotNone(dialog)
            dialog.fields['stop_offset'].setText('33')
            dialog.confirm_button.click()
            self.app.processEvents()
            self.assertIsNone(settings._symbol_editor)

            before = settings.profile.content_hash
            self.assertTrue(settings.open_edit_preview(symbol_row=5))
            dialog = settings._symbol_editor
            self.assertIsNotNone(dialog)
            dialog.fields['stop_offset'].setText('99')
            dialog.cancel_button.click()
            self.app.processEvents()
            self.assertIsNone(settings._symbol_editor)
        self.assertEqual(settings.profile.content_hash, before)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'saved.json'
            self.assertTrue(settings.export_file(path))
            self.assertEqual(load_profile(path).content_hash, before)
            self.assertEqual(load_profile(path).to_settings()['symbols'][-1]['stop_offset'], 33)

    def test_advanced_editor_new_form_cancel_and_accept_preserve_other_drafts(self):
        editor = ParameterEditorDialog(self.profile); self.windows.append(editor)
        editor.fields['trade.max_volume'].setText('12')
        with patch.object(SymbolEditorDialog, 'exec', side_effect=AssertionError('nested exec must not be called')):
            editor.add_button.click()
            child = editor._symbol_editor
            self.assertIsNotNone(child)
            child.fields['code'].setText('cu2701')
            child.cancel_button.click()
            self.app.processEvents()
            self.assertIsNone(editor._symbol_editor)
            self.assertEqual(editor.symbols_table.rowCount(), 5)

            editor.add_button.click()
            child = editor._symbol_editor
            self.assertIsNotNone(child)
            child.fields['code'].setText('cu2701')
            child.confirm_button.click()
            self.app.processEvents()
            self.assertIsNone(editor._symbol_editor)
        self.assertEqual(editor.fields['trade.max_volume'].text(), '12')
        self.assertTrue(editor.validate_preview())
        self.assertEqual(editor.result_profile.to_settings()['trade']['max_volume'], 12)
        self.assertEqual(len(editor.result_profile.to_settings()['symbols']), 6)

    def test_contract_dropdown_uses_real_catalog_without_offline_months(self):
        ref = date(2026, 12, 2)
        # Catalog unavailable (None) or empty (()) never invents offline months.
        self.assertEqual(suggest_contracts('ag', None, limit=6, today=ref), ([], False))
        self.assertEqual(suggest_contracts('ag', (), limit=6, today=ref), ([], False))
        # Catalog available without CM does not invent CM months.
        catalog = [f'SHFE.ag2612', *(f'SHFE.ag270{m}' for m in range(1, 9)), 'SHFE.cu2701']
        self.assertEqual(suggest_contracts('cm', catalog, limit=6, today=ref), ([], False))

        dialog = self.dialog()
        dialog.show()
        self.app.processEvents()
        dialog.fields['code'].setFocus()
        QTest.keyClicks(dialog.fields['code'], 'ag')
        self.assertEqual(dialog.suggestion_list.count(), 0)
        self.assertFalse(dialog.suggestion_list.isVisible())

        dialog.set_contract_catalog_error('E_CONTRACT_CATALOG')
        self.assertEqual(dialog.suggestion_list.count(), 0)
        self.assertFalse(dialog.suggestion_list.isVisible())
        self.assertIn('手动填写完整合约代码', dialog.contract_hint.text())

        # Manual entry remains possible when catalog is unavailable.
        dialog.fields['code'].setText('SHFE.cm2705')
        self.assertTrue(dialog.validate_symbol())

        dialog2 = self.dialog()
        dialog2.set_contract_catalog(catalog)
        dialog2.show()
        self.app.processEvents()
        dialog2.fields['code'].setFocus()
        QTest.keyClicks(dialog2.fields['code'], 'ag')
        codes = [dialog2.suggestion_list.item(i).data(Qt.UserRole) for i in range(dialog2.suggestion_list.count())]
        self.assertEqual(
            codes,
            ['SHFE.ag2612', 'SHFE.ag2701', 'SHFE.ag2702', 'SHFE.ag2703', 'SHFE.ag2704', 'SHFE.ag2705'],
        )

        # Once a new product is listed in the real catalog, suggestions appear from the catalog.
        listed_cm = catalog + ['SHFE.cm2705', 'SHFE.cm2706']
        self.assertEqual(
            suggest_contracts('cm', listed_cm, limit=6, today=ref),
            (['SHFE.cm2705', 'SHFE.cm2706'], True),
        )

    def test_empty_catalog_and_failed_catalog_preserve_three_state_across_reopen(self):
        from online_trader.desktop.editor import ParameterEditorDialog

        loads = []
        parent = ParameterEditorDialog(
            self.profile,
            contract_catalog=None,
            catalog_loader=lambda: loads.append(1) or True,
        )
        self.windows.append(parent)

        # Unloaded (None) triggers catalog load once; empty catalog () preserves loaded state.
        self.assertTrue(parent.add_symbol())
        self.assertEqual(len(loads), 1)
        parent.set_contract_catalog(())
        self.assertEqual(parent._contract_catalog, ())
        parent._symbol_editor.reject()
        self.app.processEvents()

        # Reopening after empty catalog () must not re-trigger catalog_loader.
        self.assertTrue(parent.add_symbol())
        self.assertEqual(len(loads), 1)
        parent._symbol_editor.fields['code'].setFocus()
        QTest.keyClicks(parent._symbol_editor.fields['code'], 'ag')
        self.assertEqual(parent._symbol_editor.suggestion_list.count(), 0)
        parent._symbol_editor.reject()
        self.app.processEvents()

        # Catalog failure (None) allows reopening without inventing offline months.
        parent2 = ParameterEditorDialog(
            self.profile,
            contract_catalog=None,
            catalog_loader=lambda: loads.append(2) or True,
        )
        self.windows.append(parent2)
        self.assertTrue(parent2.add_symbol())
        parent2.set_contract_catalog_error('E_CONTRACT_CATALOG')
        parent2._symbol_editor.fields['code'].setFocus()
        QTest.keyClicks(parent2._symbol_editor.fields['code'], 'ag')
        self.assertEqual(parent2._symbol_editor.suggestion_list.count(), 0)
        parent2._symbol_editor.reject()
        self.app.processEvents()

    def test_contract_dropdown_single_click_selects_and_closes(self):
        dialog = self.dialog()
        catalog = ['SHFE.ag2612', 'SHFE.ag2701', 'SHFE.ag2702']
        dialog.set_contract_catalog(catalog)
        dialog.show()
        self.app.processEvents()
        code = dialog.fields['code']
        code.setFocus()
        QTest.keyClicks(code, 'ag')
        self.app.processEvents()

        suggestion_list = dialog.suggestion_list
        self.assertTrue(suggestion_list.isVisible())
        item = suggestion_list.item(1)
        self.assertEqual(item.data(Qt.UserRole), 'SHFE.ag2701')
        rect = suggestion_list.visualItemRect(item)
        QTest.mouseClick(suggestion_list.viewport(), Qt.LeftButton, pos=rect.center())
        self.app.processEvents()

        self.assertEqual(code.text(), 'SHFE.ag2701')
        self.assertEqual(dialog.fields['name'].text(), '白银')
        self.assertFalse(suggestion_list.isVisible())
        self.assertIsNone(dialog.result_profile)  # Still requires form confirmation.
        dialog.set_contract_catalog(catalog + ['SHFE.ag2703'])
        self.app.processEvents()
        self.assertFalse(suggestion_list.isVisible())
        self.assertEqual(code.text(), 'SHFE.ag2701')
        dialog.fields['stop_offset'].setText('12')
        self.assertEqual(code.text(), 'SHFE.ag2701')

    def test_contract_dropdown_item_activation_selects_and_closes(self):
        dialog = self.dialog()
        dialog.set_contract_catalog(['SHFE.ag2612', 'SHFE.ag2701', 'SHFE.ag2702'])
        dialog.show()
        self.app.processEvents()
        code = dialog.fields['code']
        code.setFocus()
        QTest.keyClicks(code, 'ag')
        self.app.processEvents()
        suggestion_list = dialog.suggestion_list
        self.assertTrue(suggestion_list.isVisible())
        item = suggestion_list.item(1)
        self.assertIsNotNone(item)
        dialog._on_suggestion_selected(item)
        self.app.processEvents()
        self.assertEqual(code.text(), 'SHFE.ag2701')
        self.assertEqual(dialog.fields['name'].text(), '白银')
        self.assertFalse(suggestion_list.isVisible())
        self.assertIsNone(dialog.result_profile)

    def test_complete_contract_input_does_not_keep_popup_open(self):
        dialog = self.dialog()
        dialog.set_contract_catalog(['SHFE.ag2612', 'SHFE.ag2701', 'SHFE.ag2702'])
        dialog.show()
        self.app.processEvents()
        code = dialog.fields['code']
        code.setFocus()
        QTest.keyClicks(code, 'ag2701')
        self.app.processEvents()
        self.assertEqual(code.text(), 'ag2701')
        self.assertEqual(dialog.fields['name'].text(), '白银')
        self.assertFalse(dialog.suggestion_list.isVisible())

    def test_runtime_symbol_limit_enforces_max_symbols(self):
        from online_trader.configuration.dsv import DsvProfile, MAX_SYMBOLS
        settings = self.profile.to_settings()
        base = settings['symbols'][0]
        products = ('cu', 'al', 'zn', 'pb', 'ni', 'sn', 'au')
        symbols = []
        for product in products:
            for month in range(1, 13):
                if len(symbols) >= MAX_SYMBOLS:
                    break
                symbols.append(dict(base, code=f'SHFE.{product}27{month:02d}', name=f'{product}{month:02d}'))
            if len(symbols) >= MAX_SYMBOLS:
                break
        settings['symbols'] = symbols
        full_profile = DsvProfile.from_settings(settings)
        dialog = SymbolEditorDialog(full_profile)
        self.windows.append(dialog)
        dialog.fields['code'].setText('ag2702')
        self.assertFalse(dialog.validate_symbol())
        self.assertIn(str(MAX_SYMBOLS), dialog.error_label.text())

    def test_open_edit_preview_reports_config_conflict_to_caller(self):
        from online_trader.configuration.dsv import DsvProfile
        settings = SettingsDialog(baseline_loader=lambda: (self.profile, {}))
        self.windows.append(settings)
        failures = []
        finished = []

        started = settings.open_edit_preview(
            add_symbol=True,
            on_failed=failures.append,
            on_finished=finished.append,
        )
        self.assertTrue(started)
        editor = settings._symbol_editor
        self.assertIsNotNone(editor)

        s1 = settings.profile.to_settings()
        s1['trade']['max_volume'] = 12
        settings.set_preview_profile(DsvProfile.from_settings(s1))

        editor.fields['code'].setText('ag2702')
        editor.confirm_button.click()
        self.app.processEvents()
        self.assertEqual(finished, [False])
        self.assertEqual(len(failures), 1)
        self.assertIn('E_CONFIG_CONFLICT', failures[0])

    def test_open_edit_preview_cancel_reopen_and_duplicate_click_guard(self):
        settings = SettingsDialog(baseline_loader=lambda: (self.profile, self.manifest))
        self.windows.append(settings)
        finished = []

        self.assertTrue(settings.open_edit_preview(add_symbol=True, on_finished=finished.append))
        first = settings._symbol_editor
        self.assertIsNotNone(first)
        # Repeated add click while open must reuse existing dialog without spawning a second one.
        self.assertFalse(settings.open_edit_preview(add_symbol=True, on_finished=finished.append))
        self.assertIs(settings._symbol_editor, first)

        first.fields['code'].setText('cu2701')
        first.cancel_button.click()
        self.app.processEvents()
        self.assertIsNone(settings._symbol_editor)
        self.assertEqual(finished, [False])
        self.assertEqual(len(settings.profile.to_settings()['symbols']), 5)

        self.assertTrue(settings.open_edit_preview(add_symbol=True, on_finished=finished.append))
        second = settings._symbol_editor
        self.assertIsNotNone(second)
        second.fields['code'].setText('cu2701')
        second.confirm_button.click()
        self.app.processEvents()
        self.assertIsNone(settings._symbol_editor)
        self.assertEqual(finished, [False, True])
        self.assertEqual(len(settings.profile.to_settings()['symbols']), 6)
        self.assertEqual(settings.profile.to_settings()['symbols'][-1]['code'], 'SHFE.cu2701')

    def test_two_level_parameter_editor_async_transactions_and_cancel_isolation(self):
        settings = SettingsDialog(baseline_loader=lambda: (self.profile, self.manifest))
        self.windows.append(settings)
        initial_hash = settings.profile.content_hash

        with (
            patch.object(ParameterEditorDialog, 'exec', side_effect=AssertionError('nested exec must not be called')),
            patch.object(SymbolEditorDialog, 'exec', side_effect=AssertionError('nested exec must not be called')),
        ):
            # 1) Child cancel keeps parent draft intact; child accept + parent cancel keeps settings intact.
            settings.edit_button.click()
            parent = settings._parameter_editor
            self.assertIsNotNone(parent)
            # Duplicate click on edit button reuses the open parent editor.
            settings.edit_button.click()
            self.assertIs(settings._parameter_editor, parent)

            parent.add_button.click()
            child = parent._symbol_editor
            self.assertIsNotNone(child)
            # Duplicate click on add button reuses the open child editor.
            parent.add_button.click()
            self.assertIs(parent._symbol_editor, child)
            child.fields['code'].setText('cu2701')
            child.cancel_button.click()
            self.app.processEvents()
            self.assertIsNone(parent._symbol_editor)
            self.assertEqual(parent.symbols_table.rowCount(), 5)

            parent.add_button.click()
            child = parent._symbol_editor
            self.assertIsNotNone(child)
            child.fields['code'].setText('cu2701')
            child.confirm_button.click()
            self.app.processEvents()
            self.assertIsNone(parent._symbol_editor)
            self.assertEqual(parent.symbols_table.rowCount(), 6)
            self.assertEqual(settings.profile.content_hash, initial_hash)

            parent.cancel_button.click()
            self.app.processEvents()
            self.assertIsNone(settings._parameter_editor)
            self.assertEqual(settings.profile.content_hash, initial_hash)
            self.assertEqual(len(settings.profile.to_settings()['symbols']), 5)

            # 2) Child confirm + parent confirm publishes final merged data to SettingsDialog.
            settings.edit_button.click()
            parent = settings._parameter_editor
            self.assertIsNotNone(parent)
            parent.fields['trade.max_volume'].setText('14')
            parent.add_button.click()
            child = parent._symbol_editor
            self.assertIsNotNone(child)
            child.fields['code'].setText('cu2701')
            child.fields['stop_offset'].setText('22')
            child.confirm_button.click()
            self.app.processEvents()
            self.assertIsNone(parent._symbol_editor)
            self.assertEqual(parent.symbols_table.rowCount(), 6)

            parent.apply_button.click()
            self.app.processEvents()
            self.assertIsNone(settings._parameter_editor)

        final = settings.profile.to_settings()
        self.assertEqual(final['trade']['max_volume'], 14)
        self.assertEqual(len(final['symbols']), 6)
        self.assertEqual(final['symbols'][-1]['code'], 'SHFE.cu2701')
        self.assertEqual(final['symbols'][-1]['stop_offset'], 22)

    def test_open_edit_preview_cleans_up_and_notifies_when_apply_callback_raises(self):
        settings = SettingsDialog(baseline_loader=lambda: (self.profile, self.manifest))
        self.windows.append(settings)
        failures = []
        finished = []

        def broken_apply(_candidate, _expected_hash):
            raise RuntimeError('simulated apply failure')

        started = settings.open_edit_preview(
            add_symbol=True,
            apply_result=broken_apply,
            on_failed=failures.append,
            on_finished=finished.append,
        )
        self.assertTrue(started)
        editor = settings._symbol_editor
        self.assertIsNotNone(editor)
        editor.fields['code'].setText('ag2702')
        with self.assertLogs('online_trader.desktop.settings', level='ERROR') as logs:
            editor.confirm_button.click()
            self.app.processEvents()
        self.assertIsNone(settings._symbol_editor)
        self.assertEqual(finished, [False])
        self.assertEqual(len(failures), 1)
        self.assertIn('E_CONFIG_APPLY', failures[0])
        self.assertTrue(any('Failed to apply edited parameter preview' in line for line in logs.output))
        self.assertEqual(len(settings.profile.to_settings()['symbols']), 5)


if __name__ == '__main__': unittest.main()
