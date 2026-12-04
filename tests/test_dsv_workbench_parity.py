import copy
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMessageBox

from tests.qt_lifecycle import dispose_widget

from online_trader.configuration.dsv import DsvProfile
from online_trader.contracts.codec import canonical_bytes, content_hash
from online_trader.contracts.validation import validate_message
from online_trader.desktop.workbench import WorkbenchWindow
from online_trader.desktop.workbench_layout import suggested_lots
from online_trader.kernel.workbench import workbench_view
from online_trader.transport.status_client import StatusClient
from tests import test_online_dsv, test_workbench


def comparison_fixture(run, view):
    directory = run/'comparison-example'
    directory.mkdir()
    (directory/'manifest.json').write_bytes(canonical_bytes({
        'schema_version':'DSV_COMPARISON/1', 'events_file':'events.jsonl',
        'account_key':view['account_key'], 'kernel_boot_id':view['kernel_boot_id'],
    }))
    return directory


class DsvWorkbenchParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_empty_bound_strategy_log_keeps_chinese_filter_feedback(self):
        window = WorkbenchWindow(None)
        window.timer.stop()
        self.addCleanup(dispose_widget, window)
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            (run/'strategy-log.jsonl').touch()
            view = test_workbench.view()
            comparison_fixture(run, view)
            view['configuration'].update(run_directory=str(run), scoped_contracts=['DCE.p2701'])
            view['markets'] = [{'contract_id':'DCE.p2701','fresh':True,'trading_day':'2026-11-12',
                                'entry_reasons':['GEOMETRY_BLOCK']}]
            window.view = view
            window.render_view()
            window.dashboard.show_details(window.dashboard.log_tab)
            window.dashboard.flush_log_worker()
            window.dashboard.log_view_tabs.setCurrentWidget(window.dashboard.log_text)
            window.dashboard.log_filter.setCurrentText('工作台')
            self.assertIn('日内振幅超出开仓上限', window.dashboard.log_text.toPlainText())

    def test_committed_80_percent_stop_is_separate_from_geometry_and_position(self):
        case = test_online_dsv.OnlineDsvTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        case.entered(trade={'protect_80_enabled':True,'protect_stop_day':True,'half_close_enabled':False})
        before = workbench_view(case.kernel)
        self.assertIsNone(before['markets'][0]['day_stop_reason'])
        self.assertFalse(before['cycles'][0]['exit_pending'])
        self.assertEqual(before['cycles'][0]['entry_price'],'1055')
        self.assertEqual([row['trading_day'] for row in before['equity_history']],['2026-11-10'])

        case.quote(price=1096,high=1096)
        held = workbench_view(case.kernel)
        self.assertIn('GEOMETRY_BLOCK',held['markets'][0]['entry_reasons'])
        self.assertEqual(held['markets'][0]['day_stop_reason'],'浮盈曾达止盈80%')
        self.assertFalse(held['cycles'][0]['exit_pending'])

        case.quote(price=1078,high=1096)
        pending = workbench_view(case.kernel)
        self.assertEqual(pending['markets'][0]['day_stop_reason'],'浮盈曾达止盈80%')
        self.assertTrue(pending['cycles'][0]['exit_pending'])

    def test_three_dsv_status_boxes_and_cabinet_account_display(self):
        window = WorkbenchWindow(None)
        window.timer.stop()
        self.addCleanup(dispose_widget, window)
        view = test_workbench.view()
        view['connection'].update(broker_connected=True, synchronized=True)
        codes = ['DCE.p2701','DCE.l2701','SHFE.bu2701','CZCE.OI701','SHFE.ag2702']
        view['configuration']['scoped_contracts'] = codes
        view['entry_authority'] = 'ARMED'
        view['markets'] = [{'contract_id':code,'fresh':True,'trading_day':'2026-11-12',
                            'entry_reasons':['GEOMETRY_BLOCK']} for code in codes]
        view['markets'][1]['day_stop_reason'] = '净亏达40点'
        view['markets'][4]['day_stop_reason'] = '浮盈曾达止盈80%'
        view['cycles'] = [
            {'contract_id':'DCE.p2701','direction':'LONG','remaining_quantity':1,
             'lifecycle':'HOLDING','position_cycle_id':'held','exit_pending':False},
            {'contract_id':'SHFE.bu2701','direction':'SHORT','remaining_quantity':1,
             'lifecycle':'EXIT_PENDING','position_cycle_id':'exiting','exit_pending':True},
        ]
        view['account_metrics'] = {'trading_day':'2026-11-12','balance':'998440.85',
                                   'pre_balance':'1000818.31','close_profit':'-2020',
                                   'commission':'357.46','position_profit':'0','margin':'0',
                                   'risk_ratio':'0.012','opening_orders':6}
        window.dashboard.render(view)
        waiting,stopped,pending = [label.text() for label in window.dashboard.status_labels]
        self.assertEqual(waiting.count('日内振幅超出开仓上限'),3)
        self.assertIn('DCE.l2701',stopped)
        self.assertIn('浮盈曾达止盈80%',stopped)
        self.assertNotIn('DCE.p2701',stopped)
        self.assertIn('SHFE.bu2701',pending)
        self.assertNotIn('DCE.p2701',pending)
        fields = window.dashboard.fund_metrics
        self.assertEqual(window.dashboard.connection_monitor.fund_values.get('today_pnl'), '-2,377.46')
        self.assertIn('1.20%', fields['risk_ratio'][0].text())
        self.assertIn('0.00%', fields['margin_ratio'][0].text())

    def test_strategy_log_filters_export_and_clear_preserve_dsv_record_order(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            window = WorkbenchWindow(None)
            window.timer.stop()
            try:
                window.selected_account = {'account_id': 'this-account', 'account_key': 'account-test',
                                           'environment': 'ONLINE_SIM', 'masked_login': '****82'}
                window._strategy_starter = SimpleNamespace(account_id='this-account',run_directory=run,
                                                         is_preparing=lambda: False, status_timer=Mock())
                dashboard = window.dashboard
                strategy = run/'strategy-log.jsonl'
                started = '2026-11-12T05:30:00Z'
                (run/'executor.log').write_bytes(canonical_bytes({'phase':'DSV_OBSERVING',
                                                                  'observed_at_utc':started})+b'\n')
                view = test_workbench.view()
                comparison = comparison_fixture(run, view)
                (comparison/'events.jsonl').write_bytes(canonical_bytes({'kind':'DSV_LOG','data':{
                    'source_time_utc':started,'contract_id':'DCE.p2701','kind':'ENTRY_FILTER','reason':'GEOMETRY'}})+b'\n')
                content = [('提示','棕榈油(DCE.p2701) 振幅超出上限'),('提示','棕榈油(DCE.p2701) 当日高低及触发价'),
                           ('跳过','棕榈油(DCE.p2701) 当日行情已越过多头不追价线')]
                kinds = ['GEOMETRY_BLOCK','TRIGGER_HINT','LONG:NO_CHASE_AFTER_ACT']
                records = b''.join(canonical_bytes({'observed_at_utc':started,'tag':tag,'message':message,
                    'kind':kind,'trading_day':'2026-11-12','contract_id':'DCE.p2701'})+b'\n'
                    for (tag,message),kind in zip(content,kinds))
                strategy.write_bytes(records)
                view['entry_authority'] = 'ARMED'
                view['configuration']['scoped_contracts'] = ['DCE.p2701']
                view['markets'] = [{'contract_id':'DCE.p2701','fresh':True,'last':'8932','source_time_utc':started,'trading_day':'2026-11-12',
                                    'entry_reasons':['GEOMETRY_BLOCK','LONG:NO_CHASE_AFTER_ACT','RECONCILIATION_REQUIRED']}]
                window.view = view
                window.render_view()
                detail = window.tables['markets'].item(0,window.tables['markets'].columnCount()-1).text()
                self.assertIn('行情已越过不追价线，本次跳过开仓',detail)
                self.assertIn('当日行情已越过多头不追价线',dashboard.status_labels[0].text())
                dashboard.add_activity('本地连接诊断')
                dashboard.show_details(dashboard.log_tab)
                dashboard.flush_log_worker()
                dashboard.log_view_tabs.setCurrentWidget(dashboard.log_text)
                dashboard.log_filter.setCurrentText('工作台')
                self.assertIn('本地连接诊断',dashboard.log_text.toPlainText())
                self.assertIn('柜台待核对',dashboard.log_text.toPlainText())
                self.assertNotIn('日内振幅超出开仓上限',dashboard.log_text.toPlainText())
                dashboard.log_filter.setCurrentText('DSV 对照')
                self.assertEqual(dashboard.visible_log_lines,['[13:30:00] [DSV] DCE.p2701 · ENTRY_FILTER GEOMETRY'])
                dashboard.log_filter.setCurrentText('执行器')
                expected = ['[13:30:00] [执行器] 策略正在监控所选合约',
                            *(f'[13:30:00] [{tag}] {message}' for tag,message in content)]
                self.assertEqual(dashboard.visible_log_lines,expected)
                exported = run/'export.txt'
                with patch('online_trader.desktop.workbench_layout.QFileDialog.getSaveFileName',return_value=(str(exported),'')):
                    dashboard.export_log()
                dashboard.wait_for_exports()
                self.assertEqual(exported.read_text(encoding='utf-8').splitlines(),expected)
                dashboard.log_event_filter.setCurrentText('错误')
                dashboard.log_filter.setCurrentText('工作台')
                dashboard.add_activity('SHFE.ag2702 状态刷新失败',category='error')
                dashboard.add_activity('DCE.p2701 状态刷新失败',category='error')
                dashboard.log_search.setText('shfe.AG2702')
                dashboard.update_logs()
                dashboard.flush_log_worker()
                self.assertEqual(len(dashboard.visible_log_lines),1)
                self.assertIn('SHFE.ag2702',dashboard.visible_log_lines[0])
                dashboard.log_search.clear()
                dashboard.log_event_filter.setCurrentText('全部事件')
                dashboard.log_filter.setCurrentText('执行器')
                with patch('online_trader.desktop.workbench_layout.QMessageBox.question',return_value=QMessageBox.Yes):
                    dashboard.clear_log()
                dashboard.flush_log_worker()
                self.assertEqual(dashboard.visible_log_lines,[])
                self.assertEqual(strategy.read_bytes(),records)
                with strategy.open('ab') as stream:
                    stream.write(canonical_bytes({'observed_at_utc':'2026-11-12T06:50:00Z','tag':'执行',
                                                  'message':'棕榈油(DCE.p2701) 距收盘不足 10 分钟，不再开新仓'})+b'\n')
                dashboard.update_logs()
                dashboard.flush_log_worker()
                self.assertEqual(dashboard.visible_log_lines,['[14:50:00] [执行] 棕榈油(DCE.p2701) 距收盘不足 10 分钟，不再开新仓'])
                window.selected_account = {'account_id': 'different-account', 'account_key': 'different-account-key',
                                           'environment': 'ONLINE_SIM', 'masked_login': '****16'}
                dashboard.update_logs()
                dashboard.flush_log_worker()
                self.assertEqual(dashboard.visible_log_lines,[])
            finally:
                dispose_widget(window)

    def test_dsv_auto_log_tag_appears_in_both_open_and_close_filters(self):
        window = WorkbenchWindow(None)
        self.addCleanup(dispose_widget, window)
        window.timer.stop()
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            window.selected_account = {'account_id': 'this-account', 'account_key': 'account-test',
                                           'environment': 'ONLINE_SIM', 'masked_login': '****82'}
            window._session_dialog = SimpleNamespace(account_id='this-account',run_directory=run,
                                                     clear_scheduled_start=Mock())
            window.view = test_workbench.view()
            comparison = comparison_fixture(run, window.view)
            rows = [{'kind':'DSV_LOG','data':{'kind':kind,'operator_tag':tag,'contract_id':code,
                                            'source_time_utc':'2026-11-12T05:30:00Z'}}
                    for kind,tag,code in [('EXIT_DECISION','auto','DCE.p2701'),('EXIT_DECISION','manual','SHFE.bu2701'),
                                          ('EXIT_DECISION','half','DCE.l2701'),('EXIT_DECISION','close_win','SHFE.ag2702')]]
            rows.append({'kind':'DSV_LOG','data':{'kind':'EXIT_DECISION', 'contract_id':'CZCE.OI701',
                         'source_time_utc':'2026-11-12T05:30:00Z', 'message':'[平仓] 单笔:-5'}})
            automatic_close = '[13:30:01] [DSV] CZCE.OI701 · [自动] [平仓] 自动退出'
            rows.append({'kind':'DSV_LOG','data':{'kind':'EXIT_DECISION', 'contract_id':'CZCE.OI701',
                         'source_time_utc':'2026-11-12T05:30:01Z', 'message':'[自动] [平仓] 自动退出',
                         'operator_tag':'auto'}})
            (comparison/'events.jsonl').write_bytes(b''.join(canonical_bytes(row)+b'\n' for row in rows))
            dashboard = window.dashboard
            dashboard.show_details(dashboard.log_tab)
            dashboard.flush_log_worker()
            dashboard.log_filter.setCurrentText('DSV 对照')
            for category in ('开仓','平仓','手动'):
                dashboard.log_event_filter.setCurrentText(category)
                expected = 'SHFE.bu2701' if category=='手动' else 'DCE.p2701'
                expected_rows = [f'[13:30:00] [DSV] {expected} · EXIT_DECISION']
                if category == '平仓':
                    expected_rows.append(automatic_close)
                self.assertEqual(dashboard.visible_log_lines, expected_rows)
            dashboard.log_filter.setCurrentText('全部')
            dashboard.log_event_filter.setCurrentText('平仓')
            self.assertEqual(dashboard.visible_log_lines,
                             ['[13:30:00] [DSV] DCE.p2701 · EXIT_DECISION', automatic_close])

    def test_workbench_log_rejects_another_owner_in_the_published_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            local = QSettings(str(run/'ui.ini'), QSettings.IniFormat)
            with patch('online_trader.desktop.workbench_layout.workbench_preferences', return_value=local):
                window = WorkbenchWindow(None)
            self.addCleanup(dispose_widget, window)
            window.timer.stop()
            view = test_workbench.view()
            comparison_fixture(run, view | {'kernel_boot_id':'previous-boot'})
            record = {'observed_at_utc':'2026-11-12T05:30:00Z', 'tag':'策略', 'message':'other owner log'}
            (run/'strategy-log.jsonl').write_bytes(canonical_bytes(record)+b'\n')
            view['configuration']['run_directory'] = str(run)
            window.view = view
            dashboard = window.dashboard
            dashboard.show_details(dashboard.log_tab)
            dashboard.flush_log_worker()
            dashboard.log_view_tabs.setCurrentWidget(dashboard.log_text)
            dashboard.log_filter.setCurrentText('执行器')
            self.assertEqual(dashboard.visible_log_lines, [])
            self.assertIsNone(dashboard.latest_run())

    def test_workbench_log_revalidates_owner_when_archive_changes_during_read(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            local = QSettings(str(run/'ui.ini'), QSettings.IniFormat)
            with patch('online_trader.desktop.workbench_layout.workbench_preferences', return_value=local):
                window = WorkbenchWindow(None)
            window.timer.stop()
            self.addCleanup(dispose_widget, window)
            view = test_workbench.view()
            comparison_fixture(run, view)
            strategy = run/'strategy-log.jsonl'
            record = {'observed_at_utc':'2026-11-12T05:30:00Z', 'tag':'策略', 'message':'current owner log'}
            strategy.write_bytes(canonical_bytes(record)+b'\n')
            view['configuration']['run_directory'] = str(run)
            window.view = view
            dashboard = window.dashboard
            dashboard.show_details(dashboard.log_tab)
            dashboard.flush_log_worker()
            dashboard.log_view_tabs.setCurrentWidget(dashboard.log_text)
            dashboard.log_filter.setCurrentText('执行器')
            self.assertIn('current owner log', dashboard.log_text.toPlainText())

            log_reader = dashboard.log_tail(strategy)
            read = log_reader.read
            def add_foreign_archive(path):
                (run/'comparison-other').mkdir(exist_ok=True)
                with strategy.open('ab') as stream:
                    stream.write(canonical_bytes(record | {'message':'foreign owner log'})+b'\n')
                return read(path)
            with patch.object(log_reader, 'read', side_effect=add_foreign_archive):
                dashboard.update_logs()
                dashboard.flush_log_worker()
            self.assertEqual(dashboard.visible_log_lines, [])
            self.assertIsNone(dashboard.latest_run())

    def test_operation_log_recovery_and_rebuilt_rows_are_bound_to_current_owner(self):
        from online_trader.runtime.strategy_log import publish_log_recovery

        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            run = parent / 'run'
            run.mkdir()
            local = QSettings(str(parent/'ui.ini'), QSettings.IniFormat)
            with patch('online_trader.desktop.workbench_layout.workbench_preferences', return_value=local):
                window = WorkbenchWindow(None)
            window.timer.stop()
            self.addCleanup(dispose_widget, window)
            view = test_workbench.view()
            identity = {key: view[key] for key in ('account_key', 'kernel_boot_id')}
            comparison_fixture(run, view)
            recovery = {'schema_version': 'DSV_OPERATION_LOG_RECOVERY/1', **identity,
                        'run_directory': str(run), 'status': 'DEGRADED',
                        'observed_at_utc': '2026-11-12T05:30:00Z',
                        'first_event_seq': '12', 'through_event_seq': '16'}
            path = parent / 'run.operation-log-recovery.json'
            publish_log_recovery(path, recovery)
            view['configuration']['run_directory'] = str(run)
            window.view = view
            dashboard = window.dashboard
            dashboard.show_details(dashboard.log_tab)
            dashboard.flush_log_worker()
            dashboard.log_view_tabs.setCurrentWidget(dashboard.log_text)
            dashboard.log_filter.setCurrentText('执行器')
            self.assertIn('操作日志降级', dashboard.log_text.toPlainText())
            failure = run / 'startup-failure.json'
            for exception in ({'exception_id': 'start-example-id'}, None):
                with self.subTest(exception=exception):
                    failure.write_bytes(canonical_bytes(identity | {'message': '启动回执中的异常',
                        'error_code': 'E_STARTUP_TEST', 'exception': exception}))
                    dashboard.update_logs()
                    dashboard.flush_log_worker()
                    displayed = dashboard.log_text.toPlainText()
                    self.assertIn('启动回执中的异常', displayed)
                    self.assertIn('操作日志降级', displayed)
                    if exception:
                        self.assertIn(exception['exception_id'], displayed)

            publish_log_recovery(path, recovery | {'status': 'RECOVERED'})
            record = identity | {'observed_at_utc': '2026-11-12T05:30:00Z', 'tag': '执行', 'message': '已补回报单'}
            other = record | {'account_key': 'other-owner', 'message': '其他账户的报单'}
            (run/'strategy-log.jsonl').write_bytes(canonical_bytes(record)+b'\n'+canonical_bytes(other)+b'\n')
            dashboard.update_logs()
            dashboard.flush_log_worker()
            self.assertIn('已从账本补回操作日志', dashboard.log_text.toPlainText())
            self.assertIn('已补回报单', dashboard.log_text.toPlainText())
            self.assertNotIn('其他账户的报单', dashboard.log_text.toPlainText())

            publish_log_recovery(path, recovery | {'kernel_boot_id': 'foreign-boot'})
            failure.write_bytes(canonical_bytes(identity | {'account_key': 'foreign-owner', 'message': '其他账户启动失败'}))
            dashboard.update_logs()
            dashboard.flush_log_worker()
            self.assertNotIn('操作日志降级', dashboard.log_text.toPlainText())
            self.assertNotIn('已从账本补回操作日志', dashboard.log_text.toPlainText())
            self.assertNotIn('其他账户启动失败', dashboard.log_text.toPlainText())

    def test_suggested_lots_is_display_only_with_unknown_inputs(self):
        window = WorkbenchWindow(None)
        self.addCleanup(dispose_widget, window)
        window.timer.stop()
        dashboard = window.dashboard
        settings = dashboard.profile.to_record()['settings']
        trade = settings['trade'] | {'risk_per_trade_ratio':'0.002','max_volume':30,'risk_reference_equity':'1000000',
                                    'max_risk_ratio':'0.85','total_margin_cap':'0.7','aggressive_mode':False}
        symbol = settings['symbols'][0] | {'stop_offset':'16'}
        quote = {'fresh':True,'volume_multiple':'10','last':'9000','margin':'10000'}
        self.assertEqual(suggested_lots(symbol,trade,5,{},quote,None)[0],12)
        self.assertEqual(suggested_lots(symbol,trade | {'aggressive_mode':True},5,{},quote,None)[0],14)
        self.assertIsNone(suggested_lots(symbol,trade,5,{},quote | {'fresh':False},None)[0])
        grid = dashboard.symbol_grid
        view = test_workbench.view()
        view['account_metrics'] = {'balance':'1000000','trading_day':'2026-11-10'}
        view['markets'] = [quote | {'contract_id':symbol['code']}]
        window.view = view
        window.render_view()
        self.assertEqual(grid.horizontalHeaderItem(11).text(),'建议手数')
        self.assertEqual(grid.item(0,11).text(),'12 手')
        self.assertEqual(dashboard.profile.to_record()['settings'],settings)

    def test_independent_workbench_displays_owner_bound_cabinet_day_sessions(self):
        case = test_online_dsv.OnlineDsvTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        case.start()
        window = WorkbenchWindow(None)
        self.addCleanup(dispose_widget, window)
        window.timer.stop()
        window.view = workbench_view(case.kernel)
        window.render_view()
        dashboard = window.dashboard
        self.assertIn('执行器已绑定 · 柜台交易日 2026-11-10',dashboard.calendar_status.text())
        self.assertEqual(dashboard.session_grid.rowCount(),1)
        self.assertEqual(dashboard.session_grid.item(0,2).text(),'09:00–15:00')

    def test_home_displays_clock_price_protection_and_the_exact_block_cause(self):
        from datetime import timedelta

        case = test_online_dsv.OnlineDsvTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        case.entered(trade={'half_close_enabled': False}, max_quote_age_ms=5000)
        case.clock.value -= timedelta(seconds=4)
        case.session.step()
        window = WorkbenchWindow(None)
        self.addCleanup(dispose_widget, window)
        window.timer.stop()
        window._stale = False
        window.view = workbench_view(case.kernel)
        window.render_view()
        dashboard = window.dashboard
        self.assertEqual(dashboard.home_position_rows(window.view, window.view['cycles'], available=True)[1][0][4], '价格保护中')
        case.clock.advance(6000)
        case.session.step()
        window.view = workbench_view(case.kernel)
        window.render_view()
        self.assertEqual(dashboard.home_position_rows(window.view, window.view['cycles'], available=True)[1][0][4], '本地自动保护待恢复')
        self.assertIn('等待同盘次有效的原生报价', dashboard.home_pending.toolTip())

    def test_exit_rejection_retries_then_projects_manual_intervention(self):
        case = test_online_dsv.OnlineDsvTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        case.entered(trade={'half_close_enabled':False})
        for index,price in enumerate((1038,1037,1036),1):
            case.quote(price)
            order=case.api.inserted[-1]
            self.assertEqual(order['offset'],'CLOSE')
            case.api.orders[order['order_id']].is_error=True
            case.api.terminal(order['order_id']);case.session.step()
            if index<3:
                responsibility=case.cycle()['exit_responsibility']
                self.assertNotEqual(responsibility['state'],'MANUAL_INTERVENTION_REQUIRED')
                case.quote(price-0.5)
        view = workbench_view(case.kernel)
        self.assertEqual(view['cycles'][0]['remaining_quantity'],5)
        self.assertEqual(view['cycles'][0]['exit_wait_reason'],'EXIT_MANUAL_INTERVENTION_REQUIRED')
        self.assertEqual(len(case.api.inserted),4)
        window = WorkbenchWindow(None)
        self.addCleanup(dispose_widget, window)
        window.timer.stop()
        window.view = view
        window.render_view()
        pending,_=window.dashboard.home_position_rows(view,view['cycles'],True)
        self.assertTrue(any('人工接管' in item for item in pending),pending)
        reconciling=copy.deepcopy(view)
        reconciling['cycles'][0]['exit_wait_reason']='EXIT_RECONCILING'
        pending,_=window.dashboard.home_position_rows(reconciling,reconciling['cycles'],True)
        self.assertTrue(any('核对原委托' in item for item in pending),pending)
        ordinary=copy.deepcopy(view)
        ordinary['cycles'][0]['exit_wait_reason']=None
        pending,_=window.dashboard.home_position_rows(ordinary,ordinary['cycles'],True)
        self.assertTrue(any('平仓剩余目标待核对' in item for item in pending),pending)

    def test_workbench_labels_retained_quote_stale_and_keeps_price(self):
        window = WorkbenchWindow(None)
        window.timer.stop()
        self.addCleanup(dispose_widget, window)
        view = test_workbench.view()
        view['configuration']['scoped_contracts'] = ['DCE.p2701']
        view['markets'] = [{'contract_id':'DCE.p2701','fresh':False,'last':'8932',
                            'source_time_utc':'2026-11-12T05:30:00Z','entry_reasons':[]}]
        window.dashboard.render(view)
        self.assertIn('行情已滞后',window.dashboard.status_labels[0].text())
        self.assertEqual(window.dashboard.instrument_grid.item(0,3).text(),'8932')
        self.assertEqual(window.dashboard.instrument_grid.item(0,4).text(),'行情已滞后')
        self.assertIn('8932',window.dashboard.manual_quote.text())

    def test_manual_controls_use_selected_id_and_quick_open_opponent(self):
        window = WorkbenchWindow(None)
        window.timer.stop()
        self.addCleanup(dispose_widget, window)
        window.close_manual_cycle = Mock()
        window.cancel_manual_children = Mock()
        window.submit_manual = Mock()
        view = test_workbench.view()
        view['entry_authority'] = 'ARMED'
        view['configuration'].update(scoped_contracts=['DCE.p2701'],manual_workbench=True)
        view['account_metrics'] = {'trading_day':'2026-11-12'}
        view['orders'] = [
            {'child_order_id':'prior-day','contract_id':'DCE.p2701','effect':'OPEN',
             'native_trading_day':'2026-11-11','potential_remaining':1},
            {'child_order_id':'current','contract_id':'DCE.p2701','effect':'OPEN',
             'native_trading_day':'2026-11-12','potential_remaining':1},
        ]
        view['cycles'] = [{'contract_id':'DCE.p2701','direction':'LONG','remaining_quantity':3,
                           'lifecycle':'HOLDING','position_cycle_id':'cycle'}]
        window.view = view
        dashboard = window.dashboard
        dashboard.render(view)
        dashboard.update_manual_controls(True)
        dashboard.manual_tables['orders'].selectRow(0)
        dashboard.manual_tables['cycles'].selectRow(0)
        dashboard.manual_cancel.click()
        dashboard.manual_close_buttons[1].click()
        dashboard.manual_close_buttons[None].click()
        dashboard.quick_sizes[1].click()
        window.cancel_manual_children.assert_called_once_with(['current'])
        self.assertEqual([call.args for call in window.close_manual_cycle.call_args_list],[('cycle',1),('cycle',None)])
        self.assertFalse(dashboard.manual_close_buttons[5].isEnabled())
        window.submit_manual.assert_called_once_with('DCE.p2701','LONG',2,'OPPONENT')

    def test_toolbar_template_updates_preview_without_changing_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            local = QSettings(str(Path(directory)/'ui.ini'),QSettings.IniFormat)
            with patch('online_trader.desktop.workbench_layout.workbench_preferences',return_value=local):
                window = WorkbenchWindow(None)
            try:
                window.timer.stop()
                dashboard = window.dashboard
                dialog = dashboard.parameter_dialog()
                binding = dashboard.profile.content_hash
                self.assertTrue(dialog.set_template_directory(directory))
                preview = dialog.profile.to_settings()
                preview['trade']['max_volume'] = 17
                self.assertTrue(dialog.apply_edited_preview(DsvProfile.from_settings(preview),expected_hash=binding))
                self.assertTrue(dialog.save_template('DSV样本'))
                dialog.reset_to_baseline()
                self.assertEqual(dashboard.template_picker.currentText(),'DSV样本')
                with patch.object(window, 'send') as command:
                    dashboard.apply_selected_template()
                command.assert_not_called()
                self.assertEqual(dashboard.parameter_fields['max_volume'].text(),'17')
                self.assertEqual(dashboard.profile.content_hash,binding)
                self.assertEqual(dashboard.parameter_state.text(),'本地参数草稿 · 用于下次启动')
            finally:
                dispose_widget(window)

    def test_equity_date_filter_and_export_use_recorded_cabinet_values(self):
        window = WorkbenchWindow(None)
        window.timer.stop()
        self.addCleanup(dispose_widget, window)
        view = test_workbench.view()
        view['equity_history'] = [
            {'trading_day':day,'balance':balance,'pre_balance':previous,
             'observed_at_utc':f'{day}T07:00:00Z'}
            for day,balance,previous in [('2026-11-10','1000','950'),('2026-11-11','1200','1000'),('2026-11-12','1300','1200')]
        ]
        dashboard = window.dashboard
        dashboard.render(view)
        dashboard.equity_from.setCurrentText('2026-11-11')
        dashboard.equity_to.setCurrentText('2026-11-12')
        dashboard.equity_mode.setCurrentText('收益曲线')
        self.assertEqual([item['balance'] for item in dashboard.equity.rows],['250','350'])
        window.dashboard.show_details(window.dashboard.monitor_tab)
        window.show()
        self.app.processEvents()
        with tempfile.TemporaryDirectory() as directory:
            png = Path(directory)/'curve.png'
            csv = Path(directory)/'curve.csv'
            with patch('online_trader.desktop.workbench_layout.QFileDialog.getSaveFileName',
                       side_effect=[(str(png),''),(str(csv),'')]):
                dashboard.export_equity_png()
                dashboard.export_equity_csv()
            self.assertTrue(png.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'))
            content = csv.read_text(encoding='utf-8-sig')
            self.assertNotIn('2026-11-10',content)
            self.assertIn('2026-11-11,1200,200,250,0.00%',content)
            self.assertIn('2026-11-12,1300,100,350,8.33%',content)

    def test_native_minute_chart_drops_padding_and_replaces_ui_sampling(self):
        case = test_online_dsv.OnlineDsvTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        case.start()
        bars = [
            {'datetime':0,'open':100.0,'high':101.0,'low':99.0,'close':100.0},
            {'datetime':1762740000000000000,'open':100.0,'high':101.0,'low':99.0,'close':105.0},
            {'datetime':1762740060000000000,'open':100.0,'high':104.0,'low':99.0,'close':102.0},
        ]
        frame = SimpleNamespace(tail=lambda count:SimpleNamespace(to_dict=lambda mode:bars[-count:]))
        case.kernel.port.minute_chart_serials[case.code] = frame
        case.api.is_serial_ready = lambda serial:True
        result = workbench_view(case.kernel)
        self.assertEqual(result['minute_bars'][case.code],[[29379001,'100','104','99','102']])
        validate_message(StatusClient._message('WorkbenchSnapshot',{'payload':result,'content_hash':content_hash(result)}))
        window = WorkbenchWindow(None)
        window.timer.stop()
        self.addCleanup(dispose_widget, window)
        window.dashboard.render(result)
        window.dashboard.candle_contract.setCurrentText(case.code)
        self.assertEqual(window.dashboard.candle_source.text(),'原生 1 分钟')

    def test_target_owner_workbench_displays_focus_under_geometry_block_and_reads_target_logs(self):
        window = WorkbenchWindow(None)
        window.timer.stop()
        self.addCleanup(dispose_widget, window)
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            account_key = 'SIM:SIMNOW:target-test'
            boot_id = 'runtime-target-boot-1'
            (run / 'run-identity.json').write_bytes(canonical_bytes({
                'schema_version': 'DSV_RUN_IDENTITY/1',
                'account_key': account_key,
                'kernel_boot_id': boot_id,
                'scope_hash': 'scope-1',
                'run_directory': str(run),
            }))
            (run / 'phase-002-bootstrap.json').write_bytes(canonical_bytes({
                'phase': 'STARTUP_PREPARED',
                'message': '交易时段已核对，正在启动所选模拟盘策略',
                'entry_authority': 'DISARMED',
                'observed_at_utc': '2026-11-23T02:55:00Z',
            }))
            (run / 'target-owner-status.json').write_bytes(canonical_bytes({
                'phase': 'READY',
                'entry_authority': 'DISARMED',
                'runtime_boot_id': boot_id,
                'account_key': account_key,
                'execution_core': 'DSV_TARGET_EXECUTION',
                'observed_at_utc': '2026-11-23T02:55:10Z',
            }))
            (run / 'target-owner-diagnostics.json').write_bytes(canonical_bytes({
                'runtime_boot_id': boot_id,
                'account_key': account_key,
                'execution_core': 'DSV_TARGET_EXECUTION',
                'authority_effect': 'NONE',
                'error_category': 'TRANSIENT_DISCONNECT',
                'diagnostic': 'E_DSV_SDK_SYNC',
                'observed_at_utc': '2026-11-23T02:55:20Z',
            }))
            (run / 'order-blocking-log.jsonl').write_text(
                canonical_bytes({
                    'at': '2026-11-23T02:55:55Z',
                    'event': 'ORDER_BLOCKED',
                    'account_key': account_key,
                    'runtime_boot_id': boot_id,
                    'contract_id': 'DCE.p2701',
                    'effect': 'OPEN',
                    'reason': 'GEOMETRY_BLOCK',
                }).decode('utf-8') + '\n',
                encoding='utf-8',
            )

            view = {
                'view_schema': 'workbench/1',
                'account_key': account_key,
                'kernel_boot_id': boot_id,
                'checkpoint_event_seq': '2',
                'entry_authority': 'ARMED',
                'execution_scope': 'ONLINE_SIMULATION',
                'configuration': {
                    'config_revision': '1',
                    'rule_set_id': 'DSV_TARGET_EXECUTION',
                    'execution_core': 'DSV_TARGET_EXECUTION',
                    'scoped_contracts': ['DCE.p2701'],
                    'strategy_symbols': [{'code': 'DCE.p2701', 'name': '棕榈油', 'open_offset': '2',
                                          'stop_offset': '16', 'profit_offset': '30', 'order_volume': 1,
                                          'half_close_ratio': '0.5', 'hysteresis_points': '0'}],
                    'run_directory': str(run),
                },
                'connection': {
                    'broker_connected': True, 'synchronized': True, 'fault': False,
                    'recovery_required': False, 'storage_failed': False, 'clock_fault': None,
                    'pending_transactions': 0,
                },
                'markets': [{
                    'contract_id': 'DCE.p2701', 'name': '棕榈油', 'trading_day': '2026-11-23',
                    'last': '8290', 'bid1': '8289', 'ask1': '8291', 'day_high': '8330', 'day_low': '8161',
                    'source_time_utc': '2026-11-23T02:55:55Z', 'fresh': True, 'enabled': True,
                    'entry_reasons': ['GEOMETRY_BLOCK'],
                    'trigger_prices': {'LONG': '8300', 'SHORT': '8200'},
                    'decision_time_utc': '2026-11-23T02:55:55Z',
                    'price_tick': '2',
                }],
                'cycles': [], 'orders': [], 'trades': [],
                'minute_bars': {'DCE.p2701': [[29396000, '8280', '8295', '8275', '8290']]},
                'blocks': [], 'commands': [], 'policies': [], 'truncated': False,
            }
            window.view = view
            window._boot = boot_id
            window._stale = False
            window.snapshot_published_ns = 1
            window.dashboard.render(view)
            self.assertEqual(window.dashboard.dashboard_markets.item(0, 2).text(), '多头触发 8300')
            self.assertEqual(window.dashboard.dashboard_markets.item(0, 4).text(), '日内振幅超出开仓上限')

            disarmed = copy.deepcopy(view)
            disarmed['entry_authority'] = 'DISARMED'
            window.view = disarmed
            window.dashboard.render(disarmed)
            self.assertEqual(window.dashboard.dashboard_markets.item(0, 4).text(), '已停止开仓')

            window.dashboard.show_details(window.dashboard.log_tab)
            window.dashboard.flush_log_worker()
            window.dashboard.update_logs()
            window.dashboard.flush_log_worker()
            self.assertFalse(window.dashboard.log_source_status.isVisible())
            joined = '\n'.join(window.dashboard.visible_log_lines)
            self.assertIn('Target Owner 已同步就绪', joined)
            self.assertIn('E_DSV_SDK_SYNC', joined)
            self.assertIn('ORDER_BLOCKED', joined)
            self.assertIn('交易时段已核对', joined)
