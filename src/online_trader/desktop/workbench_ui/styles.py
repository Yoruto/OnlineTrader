"""Qt stylesheet for the Trading Workbench shell."""

import re


STYLE = """
QWidget { color: #162236; }
QWidget#tradingWorkspace { background: #f4f7fb; }
QWidget#tradingWorkspace[strategyRunning="true"] { background: #e3f5eb; }
QWidget#workspacePage, QScrollArea#workbenchScroll, QTabWidget::pane {
    background: #fafcff; border: 0;
}
QWidget#tradingWorkspace[strategyRunning="true"] QWidget#workspacePage,
QWidget#tradingWorkspace[strategyRunning="true"] QScrollArea#workbenchScroll,
QWidget#tradingWorkspace[strategyRunning="true"] QTabWidget::pane {
    background: #eef9f2;
}
QFrame#workspaceTop { background: #fafdff; border-bottom: 1px solid #d7e1ef; }
QWidget#tradingWorkspace[strategyRunning="true"] QFrame#workspaceTop {
    background: #d4f0e1; border-bottom: 1px solid #9bd8b7;
}
QLabel#brand { color: #111d30; font-size: 22px; font-weight: 700; padding-right: 10px; }
QLabel#brandVersion { color: #66778d; font-size: 12px; padding-right: 8px; }
QLabel#topStatus { font-size: 13px; color: #314057; padding-right: 7px; }
QLabel#workspaceTitle { font-size: 26px; font-weight: 700; color: #101a2b; padding: 1px 0 5px; }

QGroupBox {
    background: #ffffff; border: 1px solid #d8e2ef; border-radius: 8px;
    margin-top: 13px; font-weight: 600;
}
QGroupBox::title { subcontrol-origin: margin; left: 9px; padding: 0 4px; color: #2d435e; }
QGroupBox QWidget { font-weight: normal; }
QGroupBox#workspaceCard {
    background: #ffffff; margin-top: 0; padding-top: 24px;
}
QGroupBox#workspaceCard::title {
    subcontrol-origin: padding; top: 10px; left: 12px; padding: 0 0 0 8px;
    border-left: 3px solid #2b7bf4; color: #111c2e; font-size: 15px; font-weight: 700;
}
QFrame#workspaceFunds {
    background: #f7faff; border: 1px solid #d8e3f2; border-radius: 8px;
}
QWidget#tradingWorkspace[strategyRunning="true"] QFrame#workspaceFunds {
    background: #e6f7ee; border: 1px solid #a9dfc0;
}
QLabel#fundMetric { color: #172438; font-size: 14px; font-weight: 600; padding: 5px 8px; }
QLabel#fundMetric[gain="true"] { color: #bd263e; }
QLabel#fundMetric[loss="true"] { color: #08764d; }
QFrame#fundDivider { background: #d5e0ef; }
QSplitter::handle { background: transparent; }

QTabBar::tab {
    background: #eff4fa; color: #43546b; border: 1px solid #dee7f2;
    padding: 7px 13px;
}
QTabBar::tab:selected { background: #e4efff; color: #075de5; font-weight: 600; }
QTabWidget#workspaceNavigation::pane {
    background: #fafcff; border: 1px solid #e3eaf4; border-radius: 9px;
}
QWidget#tradingWorkspace[strategyRunning="true"] QTabWidget#workspaceNavigation::pane {
    background: #eef9f2; border: 1px solid #b7e4cb;
}
QTabWidget#workspaceSection::pane { border-top: 1px solid #e4ebf4; }
QTabWidget#workspaceSection > QTabBar::tab {
    background: transparent; color: #34465e; border: 0; border-bottom: 2px solid transparent;
    padding: 8px 15px;
}
QTabWidget#workspaceSection > QTabBar::tab:hover { background: #eef5ff; }
QTabWidget#workspaceSection > QTabBar::tab:selected {
    color: #075de5; border-bottom-color: #0963f7; font-weight: 700;
}

QPushButton {
    background: #ffffff; color: #253750; border: 1px solid #d4e0ef;
    border-radius: 6px; padding: 5px 10px;
}
QPushButton:hover { background: #eef5ff; border-color: #a7c8fa; }
QPushButton:pressed { background: #dceaff; }
QPushButton:focus { border-color: #4388f5; }
QPushButton:disabled { color: #6a7b91; background: #f0f3f8; border-color: #e1e8f1; }
QPushButton#strategyStart, QPushButton#strategyPause { font-weight: 700; padding: 7px 15px; }
QPushButton#strategyStart { background: #0963f7; color: white; border-color: #0963f7; }
QPushButton#strategyStart:hover { background: #074fc8; border-color: #074fc8; }
QPushButton#strategyPause { background: #fff7f2; border-color: #e8a082; color: #a03816; }
QPushButton#strategyPause:hover { background: #ffece0; border-color: #d47550; }
QPushButton#strategyStart:disabled, QPushButton#strategyPause:disabled {
    background: #ebf0f7; color: #657891; border-color: #dce5f0;
}
QPushButton#workspaceAccount {
    background: #e8f1ff; border-color: #d5e5ff; color: #1459b9; font-weight: 600;
}
QPushButton#workspaceAccount:hover { background: #dceaff; }

QLineEdit, QSpinBox, QComboBox {
    background: #ffffff; border: 1px solid #d3dfed; border-radius: 5px; padding: 3px 6px;
}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus { border-color: #4388f5; }
QTableWidget {
    background: #ffffff; alternate-background-color: #f9fbfe;
    border: 1px solid #e0e8f3; border-radius: 6px;
    selection-background-color: #dceaff; selection-color: #172438;
    outline: 0;
}
QTableWidget::item { padding: 3px 7px; border-bottom: 1px solid #edf2f8; }
QTableWidget::item:selected, QTableWidget::item:selected:!active {
    background: #dceaff; color: #172438; border-bottom: 1px solid #d5e6ff;
}
QHeaderView::section {
    background: #eff4fa; color: #33455d; border: 0;
    border-bottom: 1px solid #e0e8f3; padding: 6px 5px; font-weight: 600;
}
QTableWidget#dashboardGrid { border: 0; }
QLabel#decisionStatus {
    background: #e7f1ff; color: #084caf; border-radius: 6px;
    font-size: 16px; font-weight: 700; padding: 9px 11px;
}
QLabel#workspaceDetail { color: #26384f; padding: 2px 3px; }
QFrame#decisionField { background: #f4f8fd; border-radius: 3px; }
QLabel#decisionValue { font-weight: 600; color: #152640; }
QLabel#decisionReason {
    background: #f1f7ff; border: 1px solid #dceafe; border-radius: 6px;
    padding: 8px 10px; color: #2a4363;
}
QLabel#chartTitle { font-size: 15px; font-weight: 700; }
QLabel#chartSource, QLabel#workspaceNote { color: #5b6d84; }
QLabel#homeMoney { font-size: 22px; font-weight: 700; }
QLabel#homeAccountType { color: #214da5; background: #eaf1ff; border-radius: 4px; padding: 3px 7px; }
QLabel#homeAccountType[live="true"] { color: #7c4c08; background: #fff3df; }
QFrame#homeAttention {
    background: #fff6e4; border: 1px solid #f3dfb8; border-radius: 6px;
}
QLabel#homePending {
    color: #8b4e0e; background: transparent; border: 0; padding: 5px 9px;
}
QPushButton#homeAttentionAction {
    color: #7c4c08; background: #fffaf0; border-color: #e6c985; padding: 4px 10px;
}
QPushButton#homeAttentionAction:hover {
    background: #ffedc6; border-color: #d9b35c;
}
QLabel#waiting, QLabel#blocked, QLabel#pending { padding: 7px; }
QLabel#waiting { background: #ecfaf2; color: #195d40; }
QLabel#blocked { background: #fff0f0; color: #9d252c; }
QLabel#pending { background: #fff5e8; color: #884605; }
QPlainTextEdit#runtimeLog {
    background: #1d202a; color: #e4ebfa; border: 1px solid #394355;
    border-radius: 6px; font-family: Consolas;
}
"""


def style_for_font_size(size_pt: int) -> str:
    # Preserve the existing visual hierarchy at the default 12 pt setting.
    return re.sub(
        r'font-size: (\d+)px',
        lambda match: f'font-size: {round(int(match[1]) * size_pt / 12)}px',
        STYLE,
    )
