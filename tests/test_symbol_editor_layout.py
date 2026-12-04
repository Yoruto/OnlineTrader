"""Offscreen layout guard for the symbol editor (regression: a wrapped hint inflated the form by 200+ px)."""

from datetime import date
import os
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.desktop.symbol_editor import SymbolEditorDialog

# Generous ceilings: they catch the 200+ px blank-gap class of regression without pinning exact pixels.
MAX_HINT_HEIGHT_PX = 90
MAX_GAP_BETWEEN_FORM_ROWS_PX = 36
MAX_NAME_FIELD_TOP_PX = 260


def _next_months(count: int) -> list[str]:
    today = date.today()
    codes = []
    for offset in range(1, count + 1):
        index = today.year * 12 + today.month - 1 + offset
        codes.append(f'CFFEX.IH{index // 12 % 100:02d}{index % 12 + 1:02d}')
    return codes


class SymbolEditorLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.profile, _ = load_confirmed_baseline()
        self.dialogs = []

    def tearDown(self):
        for dialog in reversed(self.dialogs):
            dialog.close()
            dialog.deleteLater()
        self.app.processEvents()

    def _open(self, **kwargs) -> SymbolEditorDialog:
        dialog = SymbolEditorDialog(self.profile, **kwargs)
        self.dialogs.append(dialog)
        dialog.show()
        self.app.processEvents()
        return dialog

    @staticmethod
    def _top(dialog: SymbolEditorDialog, widget) -> int:
        return widget.mapTo(dialog.scroll.widget(), QPoint(0, 0)).y()

    def _assert_identity_block_is_compact(self, dialog: SymbolEditorDialog) -> None:
        self.app.processEvents()
        self.assertLessEqual(dialog.contract_hint.height(), MAX_HINT_HEIGHT_PX)
        name_top = self._top(dialog, dialog.fields['name'])
        self.assertLessEqual(name_top, MAX_NAME_FIELD_TOP_PX)
        hint_bottom = self._top(dialog, dialog.contract_hint) + dialog.contract_hint.height()
        if dialog.suggestion_list.isVisible():
            list_top = self._top(dialog, dialog.suggestion_list)
            self.assertLessEqual(list_top - hint_bottom, MAX_GAP_BETWEEN_FORM_ROWS_PX)
            below = list_top + dialog.suggestion_list.height()
        else:
            below = hint_bottom
        self.assertLessEqual(name_top - below, MAX_GAP_BETWEEN_FORM_ROWS_PX)

    def test_initial_state_has_no_blank_gap_between_code_and_name(self):
        dialog = self._open()
        self._assert_identity_block_is_compact(dialog)

    def test_candidate_list_sits_directly_below_the_hint(self):
        dialog = self._open(contract_catalog=_next_months(4))
        dialog.fields['code'].setText('ih')
        dialog.fields['code'].textEdited.emit('ih')
        self.assertTrue(dialog.suggestion_list.isVisible())
        self.assertGreaterEqual(dialog.suggestion_list.count(), 1)
        self._assert_identity_block_is_compact(dialog)

    def test_catalog_error_state_shows_retry_button_without_inflating_the_form(self):
        dialog = self._open(catalog_loader=lambda: True)
        dialog.set_contract_catalog_error('E_STARTUP_METADATA')
        self.assertTrue(dialog.retry_catalog_button.isVisible())
        self.assertGreater(dialog.retry_catalog_button.height(), 0)
        self._assert_identity_block_is_compact(dialog)

    def test_long_error_text_wraps_inside_hint_without_pushing_name_field_out_of_view(self):
        dialog = self._open(catalog_loader=lambda: True)
        dialog.set_contract_catalog_error('E_CONTRACT_CATALOG_' + 'X' * 40)
        self._assert_identity_block_is_compact(dialog)
        self.assertLess(self._top(dialog, dialog.fields['name']), dialog.scroll.viewport().height())


if __name__ == '__main__':
    unittest.main()
