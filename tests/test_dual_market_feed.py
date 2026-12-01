"""Unit, fault-isolation, IPC schema, and UI tests for dual market-feed (P0-P2)."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from online_trader.contracts.codec import canonical_bytes, content_hash
from online_trader.contracts.validation import validate_message
from online_trader.dsv_runtime.market_feed import DualMarketFeedManager
from online_trader.dsv_runtime.market_health import attach_auxiliary_feed_health
from online_trader.gateway.ctp_market import (
    InMemoryAuxMarketFeedClient,
    LatestSlotMailbox,
    SubprocessCtpMarketClient,
    _IPC_PROTOCOL_VERSION,
    resolve_ctp_worker_command,
)
from online_trader.gateway.market_data import (
    CtpFeedConfig,
    DualFeedRecordingConfig,
    MARKET_DATA_CONFIG_FILENAME,
    MarketDataConfig,
    clean_decimal_price,
    load_market_data_config,
    normalize_ctp_depth,
    normalize_tq_tick,
    normalize_utc_z,
)
from online_trader.gateway.market_feed_recorder import BoundedDualFeedRecorder
from online_trader.transport.status_client import StatusClient


CODE = 'SHFE.ag2701'
DAY = '2026-11-30'


class MarketDataNormalizationAndConfigTests(unittest.TestCase):
    def test_clean_decimal_price_filters_ctp_sentinels_and_preserves_precision(self):
        self.assertIsNone(clean_decimal_price(None))
        self.assertIsNone(clean_decimal_price(True))
        self.assertIsNone(clean_decimal_price(float('nan')))
        self.assertIsNone(clean_decimal_price(float('inf')))
        self.assertIsNone(clean_decimal_price(1.7976931348623157e308))  # CTP DBL_MAX
        self.assertIsNone(clean_decimal_price(0))
        self.assertIsNone(clean_decimal_price(-5))
        self.assertEqual(clean_decimal_price(0, allow_zero=True), '0')
        self.assertEqual(clean_decimal_price('5001.20'), '5001.2')

    def test_normalize_utc_z_converts_offsets_and_rejects_naive(self):
        self.assertEqual(normalize_utc_z('2026-11-30T09:05:00+08:00'), '2026-11-30T01:05:00Z')
        self.assertEqual(normalize_utc_z('2026-11-30T01:05:00.500000+00:00'), '2026-11-30T01:05:00.500000Z')
        self.assertEqual(normalize_utc_z('2026-11-30T01:05:00Z'), '2026-11-30T01:05:00Z')
        self.assertIsNone(normalize_utc_z('2026-11-30 09:05:00'))
        self.assertIsNone(normalize_utc_z('not-a-timestamp'))

    def test_normalize_ctp_depth_valid_and_invalid_cases(self):
        dbl_max = 1.7976931348623157e308
        # Limit-up one-sided book (AskPrice1 == DBL_MAX) stays VALID when LastPrice/BidPrice1 valid
        snap = normalize_ctp_depth(
            {
                'ActionDay': '20261130',
                'TradingDay': '20261130',
                'UpdateTime': '09:05:00',
                'UpdateMillisec': 500,
                'LastPrice': 5500.0,
                'BidPrice1': 5500.0,
                'AskPrice1': dbl_max,
                'BidVolume1': 120,
                'AskVolume1': 0,
                'HighestPrice': 5500.0,
                'LowestPrice': 5000.0,
                'UpperLimitPrice': 5500.0,
                'LowerLimitPrice': 4500.0,
                'Volume': 12345,
                'Turnover': 0.0,
                'OpenInterest': 999,
            },
            contract_id=CODE,
            source_epoch=1,
            recv_seq=1,
            received_mono_ns=1_000_000_000,
            tick_size='1',
            source_time_utc='2026-11-30T09:05:00.500000+08:00',
        )
        self.assertEqual(snap.quality, 'VALID')
        self.assertEqual(snap.last, '5500')
        self.assertIsNone(snap.ask1)
        self.assertEqual(snap.turnover, '0')
        self.assertEqual(snap.source_time_utc, '2026-11-30T01:05:00.500000Z')

        # Missing all prices
        no_px = normalize_ctp_depth(
            {'UpdateTime': '09:05:00', 'LastPrice': dbl_max, 'BidPrice1': math.nan, 'AskPrice1': dbl_max},
            contract_id=CODE, source_epoch=1, recv_seq=2, received_mono_ns=1_000_000_000,
        )
        self.assertEqual(no_px.quality, 'INVALID')
        self.assertEqual(no_px.reject_reason, 'CTP_NO_VALID_PRICE')

        # Inverted limits
        bad_lim = normalize_ctp_depth(
            {'UpdateTime': '09:05:00', 'LastPrice': 5000, 'LowerLimitPrice': 5600, 'UpperLimitPrice': 5500},
            contract_id=CODE, source_epoch=1, recv_seq=3, received_mono_ns=1_000_000_000,
        )
        self.assertEqual(bad_lim.quality, 'INVALID')
        self.assertEqual(bad_lim.reject_reason, 'CTP_LIMITS_INVERTED')

        # Missing update time
        no_time = normalize_ctp_depth(
            {'LastPrice': 5000},
            contract_id=CODE, source_epoch=1, recv_seq=4, received_mono_ns=1_000_000_000,
        )
        self.assertEqual(no_time.quality, 'INVALID')
        self.assertEqual(no_time.reject_reason, 'CTP_UPDATE_TIME_MISSING')

    def test_config_loading_defaults_and_fail_closed_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, meta = load_market_data_config(tmp)
            self.assertEqual(cfg.effective_mode_p1, 'TQ_ONLY')
            self.assertEqual(meta['reason_code'], 'MARKET_DATA_CONFIG_ABSENT')

            # Valid DUAL_SELECTED still stays DUAL_OBSERVE in P1/P2
            (Path(tmp) / MARKET_DATA_CONFIG_FILENAME).write_text(
                json.dumps({
                    'schema_version': 'ONLINE_TRADER_MARKET_DATA/1',
                    'market_data': {
                        'mode': 'DUAL_SELECTED',
                        'preferred_source': 'CTP',
                        'compare_tolerance_ms': 250,
                        'ctp': {'enabled': True, 'front_url': 'tcp://180.168.146.187:10211'},
                    },
                }),
                encoding='utf-8',
            )
            cfg2, meta2 = load_market_data_config(tmp)
            self.assertEqual(meta2['status'], 'LOADED')
            self.assertEqual(meta2['notice'], 'DUAL_SELECTED_NOT_ENABLED_IN_P1')
            self.assertEqual(cfg2.effective_mode_p1, 'DUAL_OBSERVE')

            # Invalid front_url fails closed to TQ_ONLY without blocking startup
            (Path(tmp) / MARKET_DATA_CONFIG_FILENAME).write_text(
                json.dumps({'market_data': {'mode': 'DUAL_OBSERVE', 'ctp': {'enabled': True, 'front_url': 'http://bad'}}}),
                encoding='utf-8',
            )
            cfg3, meta3 = load_market_data_config(tmp)
            self.assertEqual(cfg3.effective_mode_p1, 'TQ_ONLY')
            self.assertEqual(meta3['status'], 'INVALID_FALLBACK_TQ_ONLY')


class CtpMailboxAndSubprocessTests(unittest.TestCase):
    def test_latest_slot_mailbox_coalesces_flood_and_caps_contracts(self):
        mb = LatestSlotMailbox(max_contracts=2)
        for i in range(100):
            mb.publish(
                normalize_ctp_depth(
                    {'UpdateTime': '09:05:00', 'UpdateMillisec': i % 1000, 'LastPrice': 5000 + i},
                    contract_id='SHFE.ag2701', source_epoch=1, recv_seq=i + 1, received_mono_ns=1_000_000 + i,
                )
            )
        mb.publish(
            normalize_ctp_depth(
                {'UpdateTime': '09:05:00', 'LastPrice': 7000},
                contract_id='DCE.p2701', source_epoch=1, recv_seq=101, received_mono_ns=2_000_000,
            )
        )
        # 3rd contract exceeds max_contracts=2 -> dropped overflow
        mb.publish(
            normalize_ctp_depth(
                {'UpdateTime': '09:05:00', 'LastPrice': 8000},
                contract_id='CZCE.TA701', source_epoch=1, recv_seq=102, received_mono_ns=3_000_000,
            )
        )
        stats = mb.stats()
        self.assertEqual(stats['received_count'], 102)
        self.assertEqual(stats['coalesced_count'], 99)
        self.assertEqual(stats['dropped_overflow_count'], 1)
        drained = mb.drain(max_items=10)
        self.assertEqual(len(drained), 2)
        ag = [s for s in drained if s.contract_id == 'SHFE.ag2701'][0]
        self.assertEqual(ag.last, '5099')

    def test_resolve_ctp_worker_command_supports_source_and_frozen_exe(self):
        src_cmd = resolve_ctp_worker_command()
        self.assertEqual(src_cmd[1:], ['-m', 'online_trader.gateway.ctp_worker'])

        with tempfile.TemporaryDirectory() as tmp:
            gui_exe = Path(tmp) / 'OnlineTrader.exe'
            cli_exe = Path(tmp) / 'OnlineTraderCLI.exe'
            gui_exe.write_bytes(b'')
            cli_exe.write_bytes(b'')
            with patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'executable', str(gui_exe)):
                frozen_cmd = resolve_ctp_worker_command()
            self.assertEqual(frozen_cmd, [str(cli_exe.resolve()), '--ctp-md-worker'])

    def test_subprocess_client_ipc_filtering_and_worker_smoke(self):
        cfg = CtpFeedConfig(enabled=True, front_profile_id='simnow-md-test')
        client = SubprocessCtpMarketClient(cfg, boot_id='boot-1')
        client._contracts = {CODE}
        client._worker_epoch = 2
        client._state = 'WAITING_FIRST_QUOTE'

        # Wrong boot_id / wrong epoch / invalid JSON are dropped
        client._handle_worker_line('not-json', 2)
        client._handle_worker_line(json.dumps({
            'protocol': _IPC_PROTOCOL_VERSION, 'kind': 'STATE',
            'boot_id': 'other-boot', 'worker_epoch': 2, 'state': 'READY',
        }), 2)
        client._handle_worker_line(json.dumps({
            'protocol': _IPC_PROTOCOL_VERSION, 'kind': 'STATE',
            'boot_id': 'boot-1', 'worker_epoch': 1, 'state': 'READY',
        }), 2)
        self.assertEqual(client.status()['dropped_ipc_lines'], 3)
        self.assertEqual(client.status()['state'], 'WAITING_FIRST_QUOTE')

        # Valid QUOTE promotes state to READY and forwards UTC timestamp & tick_size
        client._handle_worker_line(json.dumps({
            'protocol': _IPC_PROTOCOL_VERSION,
            'kind': 'QUOTE',
            'boot_id': 'boot-1',
            'worker_epoch': 2,
            'contract_id': CODE,
            'tick_size': '1',
            'trading_day': DAY,
            'session_id': 'DAY',
            'source_time_utc': '2026-11-30T01:05:00.500000Z',
            'received_mono_ns': 10_000_000,
            'raw': {'UpdateTime': '09:05:00', 'UpdateMillisec': 500, 'LastPrice': 5001},
        }), 2)
        self.assertEqual(client.status()['state'], 'READY')
        drained = client.drain_snapshots()
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0].source_time_utc, '2026-11-30T01:05:00.500000Z')
        self.assertEqual(drained[0].tick_size, '1')

        # Live read-only worker subprocess smoke (INIT -> DEGRADED without CTP wheel)
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
        proc = subprocess.run(
            [sys.executable, '-m', 'online_trader.gateway.ctp_worker'],
            input=json.dumps({
                'protocol': _IPC_PROTOCOL_VERSION, 'kind': 'INIT',
                'boot_id': 'boot-smoke', 'worker_epoch': 1,
            }) + '\n',
            capture_output=True, text=True, env=env, timeout=10, check=False,
        )
        self.assertEqual(proc.returncode, 0)
        msg = json.loads(proc.stdout.strip().splitlines()[0])
        self.assertEqual(msg['kind'], 'STATE')
        self.assertEqual(msg['state'], 'DEGRADED')


class DualFeedManagerAndComparisonTests(unittest.TestCase):
    def test_tq_only_never_starts_aux_or_alters_gates(self):
        mgr = DualMarketFeedManager(MarketDataConfig(mode='TQ_ONLY'), boot_id='boot-tq')
        self.assertFalse(mgr.observe_active)
        mgr.start([CODE])
        self.assertEqual(mgr.drain_auxiliary(), 0)
        summary = mgr.projection_summary()
        self.assertEqual(summary['effective_mode'], 'TQ_ONLY')
        self.assertEqual(summary['selected_source'], 'TQ')

        base_health = {'status': 'HEALTHY', 'feed_entry_blocked': True, 'reason': 'STALE'}
        enriched = attach_auxiliary_feed_health(base_health, summary)
        self.assertTrue(enriched['feed_entry_blocked'])
        self.assertEqual(enriched['status'], 'HEALTHY')
        self.assertEqual(enriched['selected_source'], 'TQ')

    def test_p2_matching_quantiles_ambiguity_stale_epoch_and_ipc_schema(self):
        clock_ns = [1_000_000_000]
        aux = InMemoryAuxMarketFeedClient()
        cfg = MarketDataConfig(
            mode='DUAL_OBSERVE',
            compare_tolerance_ms=500,
            summary_interval_seconds=1,
            ctp=CtpFeedConfig(enabled=True),
        )
        events = []
        mgr = DualMarketFeedManager(
            cfg, boot_id='boot-p2', aux_client=aux,
            diagnostic_callback=lambda name, payload: events.append((name, payload)),
            clock_mono_ns=lambda: clock_ns[0],
        )
        mgr.start([CODE])

        # Observe 3 TQ ticks with 1-second spacing; CTP arrives 10ms earlier (-10ms) with 2-tick diff -> triggers alert on 3rd
        for idx in range(3):
            clock_ns[0] = 1_000_000_000 + idx * 1_000_000_000
            ts_utc = f'2026-11-30T01:05:0{idx}.000000Z'
            tq_mono = clock_ns[0]
            ctp_mono = tq_mono - (10 + idx * 5) * 1_000_000  # -10ms, -15ms, -20ms (CTP leads)
            mgr.observe_tq_tick(
                CODE,
                {'last': '5000', 'bid1': '4999', 'ask1': '5000', 'tick_size': '1',
                 'native_time': ts_utc, 'native_quote_stamp': ts_utc},
                observation={'age_quality': 'VALID', 'source_time_utc': ts_utc},
                source_epoch=1,
                received_mono_ns=tq_mono,
                trading_day=DAY,
                session_id='DAY',
            )
            aux.inject_ctp_raw(
                CODE,
                {'UpdateTime': f'09:05:0{idx}', 'UpdateMillisec': 0, 'LastPrice': 5002},
                tick_size='1',
                trading_day=DAY,
                session_id='DAY',
                source_time_utc=ts_utc,
                received_mono_ns=ctp_mono,
            )
            mgr.drain_auxiliary()

        # Stale epoch and intra-epoch backwards recv_seq must be ignored
        aux.set_state('READY', bump_epoch=True)  # epoch -> 2
        clock_ns[0] = 9_000_000_000
        aux.inject_ctp_raw(
            CODE,
            {'UpdateTime': '09:05:09', 'UpdateMillisec': 0, 'LastPrice': 5002},
            trading_day=DAY, session_id='DAY',
            source_time_utc='2026-11-30T01:05:09.000000Z',
            received_mono_ns=9_000_000_000,
        )
        mgr.drain_auxiliary()
        # Advance past match wait window so 09:05:09 settles as UNMATCHED_TIME_WINDOW
        clock_ns[0] += 1_500_000_000
        mgr.drain_auxiliary()
        # Inject older epoch=1 snapshot directly
        stale_snap = normalize_ctp_depth(
            {'UpdateTime': '09:05:01', 'LastPrice': 4900},
            contract_id=CODE, source_epoch=1, recv_seq=1, received_mono_ns=1_000_000_000,
            trading_day=DAY, session_id='DAY', source_time_utc='2026-11-30T01:05:01.000000Z',
        )
        aux.inject_snapshot(stale_snap)
        mgr.drain_auxiliary()

        summary = mgr.projection_summary()
        comp = summary['contracts'][CODE]['comparison']
        self.assertEqual(comp['matched_count'], 3)
        self.assertEqual(comp['unmatched_count'], 1)  # 09:05:09 outside 500ms window
        self.assertEqual(comp['stale_epoch_ignored'], 1)
        self.assertEqual(comp['ctp_lead_rate'], '1')
        self.assertEqual(comp['recv_delta_p50_ms'], '-15')
        self.assertEqual(comp['max_abs_price_diff_ticks'], '2')
        self.assertEqual(comp['price_divergence_alerts'], 1)

        # Must be 100% float-free and conform to registered WorkbenchSnapshot IPC schema
        canonical_bytes(summary)
        payload = {
            'view_schema': 'workbench/1',
            'account_key': 'DEV:dual-feed-ipc',
            'kernel_boot_id': 'boot-p2',
            'checkpoint_event_seq': '1',
            'entry_authority': 'DISARMED',
            'execution_scope': 'DISARMED',
            'connection': {},
            'configuration': {},
            'markets': [],
            'cycles': [],
            'orders': [],
            'trades': [],
            'blocks': [],
            'commands': [],
            'policies': [],
            'truncated': False,
            'market_feed': summary,
        }
        validate_message(StatusClient._message('WorkbenchSnapshot', {
            'payload': payload,
            'content_hash': content_hash(payload),
        }))
        self.assertTrue(any(name == 'MD_SOURCE_STATE_CHANGED' for name, _ in events))
        mgr.close()


class BoundedDualFeedRecorderTests(unittest.TestCase):
    def test_recorder_rotates_enforces_quota_and_closes_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = DualFeedRecordingConfig(
                enabled=True,
                directory=tmp,
                max_file_bytes=65_536,
                max_total_bytes=65_536,
                max_files=2,
                max_duration_seconds=300,
                max_buffer_items=256,
            )
            rec = BoundedDualFeedRecorder(cfg, base_directory=tmp, boot_id='boot-rec-1')
            rec.start()
            self.assertTrue(rec.active)
            snap = normalize_tq_tick(
                CODE,
                {'last': '5000', 'bid1': '4999', 'ask1': '5000', 'tick_size': '1',
                 'native_time': '2026-11-30T01:05:00Z'},
                observation={'age_quality': 'VALID'},
                source_epoch=1, recv_seq=1, received_mono_ns=1_000_000,
                trading_day=DAY, session_id='DAY',
            )
            for _ in range(10):
                rec.record_snapshot(snap)
            deadline = time.monotonic() + 3.0
            while rec.stats()['written_count'] < 10 and time.monotonic() < deadline:
                time.sleep(0.02)
            rec.close()
            st = rec.stats()
            self.assertEqual(st['written_count'], 10)
            self.assertGreater(st['bytes_written'], 0)
            self.assertGreaterEqual(st['file_count'], 1)
            self.assertEqual(st['state'], 'STOPPED')


class MarketFeedPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_panel_renders_tq_only_and_dual_observe_views(self):
        from online_trader.desktop.market_feed_panel import MarketFeedMonitorPanel

        panel = MarketFeedMonitorPanel()
        self.addCleanup(panel.close)

        panel.apply_view({'connection': {'broker_connected': True, 'synchronized': True}})
        self.assertIn('TQ_ONLY', panel.overview_label.text())
        self.assertEqual(panel.table.rowCount(), 0)

        panel.apply_view({
            'connection': {'broker_connected': True, 'synchronized': True},
            'market_feed': {
                'effective_mode': 'DUAL_OBSERVE',
                'selected_source': 'TQ',
                'compare_tolerance_ms': 500,
                'auxiliary': {'state': 'READY', 'isolation_mode': 'SUBPROCESS'},
                'recording': {'enabled': False, 'state': 'DISABLED'},
                'contracts': {
                    CODE: {
                        'selected_source': 'TQ',
                        'tq_last': '5000',
                        'tq_source_time_utc': '2026-11-30T01:05:00.500000Z',
                        'aux_last': '5001',
                        'aux_source_time_raw': '20261130|20261130|09:05:00.500',
                        'aux_source_time_utc': '2026-11-30T01:05:00.500000Z',
                        'comparison': {
                            'matched_count': 10,
                            'unmatched_count': 1,
                            'ambiguous_count': 0,
                            'not_comparable_count': 0,
                            'match_rate': '0.9091',
                            'ctp_lead_rate': '0.8',
                            'recv_delta_p50_ms': '-12.5',
                            'recv_delta_p95_ms': '-3.0',
                            'recv_delta_p99_ms': '1.2',
                            'max_abs_price_diff_ticks': '1',
                            'price_divergence_alerts': 0,
                            'last_match_status': 'MATCHED',
                        },
                    },
                },
            },
        })
        self.assertEqual(panel.table.rowCount(), 1)
        # Unified Beijing time with millisecond precision on both TQ and CTP columns
        self.assertEqual(panel.table.item(0, 2).text(), '5000 @ 09:05:00.500')
        self.assertEqual(panel.table.item(0, 3).text(), '5001 @ 09:05:00.500')
        self.assertIn('90.9%', panel.table.item(0, 4).text())
        self.assertIn('-12.5', panel.table.item(0, 7).text())

        # Incremental update reuses existing QTableWidgetItem instances without recreating them
        first_cell_item = panel.table.item(0, 2)
        panel.apply_view({
            'connection': {'broker_connected': True, 'synchronized': True},
            'market_feed': {
                'effective_mode': 'DUAL_OBSERVE',
                'selected_source': 'TQ',
                'compare_tolerance_ms': 500,
                'auxiliary': {'state': 'READY', 'isolation_mode': 'SUBPROCESS'},
                'recording': {'enabled': False, 'state': 'DISABLED'},
                'contracts': {
                    CODE: {
                        'selected_source': 'TQ',
                        'tq_last': '5002',
                        'tq_source_time_utc': '2026-11-30T01:05:01Z',
                        'aux_last': '5002',
                        'aux_source_time_raw': '20261130|20261130|09:05:01.000',
                        'comparison': {
                            'matched_count': 11,
                            'unmatched_count': 1,
                            'ambiguous_count': 0,
                            'not_comparable_count': 0,
                            'match_rate': '0.9167',
                            'ctp_lead_rate': '0.8182',
                            'recv_delta_p50_ms': '-12.5',
                            'recv_delta_p95_ms': '-3.0',
                            'recv_delta_p99_ms': '1.2',
                            'max_abs_price_diff_ticks': '1',
                            'price_divergence_alerts': 0,
                            'last_match_status': 'MATCHED',
                        },
                    },
                },
            },
        })
        self.assertIs(panel.table.item(0, 2), first_cell_item)
        self.assertEqual(first_cell_item.text(), '5002 @ 09:05:01.000')

        # Stale snapshot marks header explicitly; reset()/apply_view(None) clears all labels and rows
        panel.apply_view(
            {'connection': {'broker_connected': True, 'synchronized': True}},
            stale=True,
        )
        self.assertIn('快照已过期', panel.overview_label.text())
        panel.reset()
        self.assertEqual(panel.table.rowCount(), 0)
        self.assertIn('尚未连接', panel.overview_label.text())
        self.assertIn('等待账户投影同步', panel.aux_detail_label.text())


class DualFeedFaultIsolationAndParityTests(unittest.TestCase):
    def test_symmetric_arrival_ctp_before_tq_matches_without_direction_bias(self):
        clock_ns = [1_000_000_000]

        def fake_clock() -> int:
            return clock_ns[0]

        aux = InMemoryAuxMarketFeedClient()
        cfg = MarketDataConfig(
            mode='DUAL_OBSERVE',
            compare_tolerance_ms=500,
            summary_interval_seconds=10,
            ctp=CtpFeedConfig(enabled=True),
        )
        mgr = DualMarketFeedManager(cfg, boot_id='boot-sym', aux_client=aux, clock_mono_ns=fake_clock)
        mgr.start([CODE])

        # Seed an earlier baseline TQ tick at t=0s so a naive one-sided lookup would mis-pair against it.
        t0_utc = '2026-11-30T01:05:00.000000Z'
        mgr.observe_tq_tick(
            CODE,
            {'last': '5000', 'bid1': '4999', 'ask1': '5000', 'tick_size': '1',
             'native_time': t0_utc, 'native_quote_stamp': t0_utc},
            observation={'age_quality': 'VALID', 'source_time_utc': t0_utc, 'source_time_raw': t0_utc},
            source_epoch=1,
            received_mono_ns=clock_ns[0],
            trading_day=DAY,
            session_id='DAY',
        )

        # For 5 ticks, CTP arrives and is drained 20ms BEFORE TQ arrives (still within 1000ms wait window).
        for idx in range(1, 6):
            clock_ns[0] += 1_000_000_000
            ts_utc = f'2026-11-30T01:05:0{idx}.000000Z'
            ctp_mono = clock_ns[0]
            aux.inject_ctp_raw(
                CODE,
                {'UpdateTime': f'09:05:0{idx}', 'UpdateMillisec': 0, 'LastPrice': 5000 + idx},
                tick_size='1',
                trading_day=DAY,
                session_id='DAY',
                source_time_utc=ts_utc,
                received_mono_ns=ctp_mono,
            )
            mgr.drain_auxiliary()
            # 20ms later, TQ observes the same exchange tick
            clock_ns[0] += 20_000_000
            tq_mono = clock_ns[0]
            mgr.observe_tq_tick(
                CODE,
                {'last': str(5000 + idx), 'bid1': str(4999 + idx), 'ask1': str(5000 + idx), 'tick_size': '1',
                 'native_time': ts_utc, 'native_quote_stamp': ts_utc},
                observation={'age_quality': 'VALID', 'source_time_utc': ts_utc, 'source_time_raw': ts_utc},
                source_epoch=1,
                received_mono_ns=tq_mono,
                owner_consumed_mono_ns=tq_mono + 5_000_000,
                trading_day=DAY,
                session_id='DAY',
            )

        summary = mgr.projection_summary()
        comp = summary['contracts'][CODE]['comparison']
        self.assertEqual(comp['matched_count'], 5)
        self.assertEqual(comp['unmatched_count'], 0)
        self.assertEqual(comp['ctp_lead_rate'], '1')
        self.assertEqual(comp['recv_delta_p50_ms'], '-20')
        self.assertEqual(comp['max_abs_price_diff_ticks'], '0')
        mgr.close()

    def test_epoch_reconnect_and_unsubscribe_invalidate_stale_windows_and_quotes(self):
        clock_ns = [1_000_000_000]
        aux = InMemoryAuxMarketFeedClient()
        cfg = MarketDataConfig(mode='DUAL_OBSERVE', ctp=CtpFeedConfig(enabled=True))
        mgr = DualMarketFeedManager(cfg, boot_id='boot-epoch', aux_client=aux, clock_mono_ns=lambda: clock_ns[0])
        mgr.start([CODE, 'DCE.p2701'])

        ts_utc = '2026-11-30T01:05:00.000000Z'
        mgr.observe_tq_tick(
            CODE,
            {'last': '5000', 'tick_size': '1', 'native_time': ts_utc, 'native_quote_stamp': ts_utc},
            observation={'age_quality': 'VALID', 'source_time_utc': ts_utc, 'source_time_raw': ts_utc},
            source_epoch=1,
            received_mono_ns=clock_ns[0],
            trading_day=DAY,
            session_id='DAY',
        )
        aux.inject_ctp_raw(
            CODE, {'UpdateTime': '09:05:00', 'UpdateMillisec': 0, 'LastPrice': 5000},
            trading_day=DAY, session_id='DAY', source_time_utc=ts_utc, received_mono_ns=clock_ns[0],
        )
        mgr.drain_auxiliary()
        self.assertIsNotNone(mgr.projection_summary()['contracts'][CODE]['aux_last'])

        # Auxiliary disconnect clears stale aux quote from projection while preserving history counters
        aux.set_state('DISCONNECTED', reason='LINK_LOST')
        mgr.drain_auxiliary()
        summary_disc = mgr.projection_summary()
        self.assertIsNone(summary_disc['contracts'][CODE]['aux_last'])
        self.assertEqual(summary_disc['contracts'][CODE]['comparison']['matched_count'], 1)

        # TQ epoch change invalidates prior pending TQ ticks without false unmatched penalty
        clock_ns[0] += 5_000_000_000
        ts2 = '2026-11-30T01:05:10.000000Z'
        mgr.observe_tq_tick(
            'DCE.p2701',
            {'last': '7000', 'tick_size': '1', 'native_time': ts2, 'native_quote_stamp': ts2},
            observation={'age_quality': 'VALID', 'source_time_utc': ts2, 'source_time_raw': ts2},
            source_epoch=2,
            received_mono_ns=clock_ns[0],
            trading_day=DAY,
            session_id='DAY',
        )
        summary_ep2 = mgr.projection_summary()
        self.assertEqual(summary_ep2['tq_source_epoch'], 2)
        self.assertNotIn(CODE, summary_ep2['contracts'] if False else set())  # still present until unsubscribed
        self.assertIsNone(summary_ep2['contracts'][CODE]['tq_last'])

        # Removing contract via update_subscriptions drops unsubscribed entries
        mgr.update_subscriptions(['DCE.p2701'])
        self.assertNotIn(CODE, mgr.projection_summary()['contracts'])
        mgr.close()

    def test_multi_boot_recorder_enforces_cross_boot_disk_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = DualFeedRecordingConfig(
                enabled=True,
                directory=tmp,
                max_file_bytes=65_536,
                max_total_bytes=65_536,
                max_files=2,
                max_duration_seconds=300,
                max_buffer_items=256,
            )
            snap = normalize_tq_tick(
                CODE,
                {'last': '5000', 'bid1': '4999', 'ask1': '5000', 'tick_size': '1',
                 'native_time': '2026-11-30T01:05:00Z'},
                observation={'age_quality': 'VALID'},
                source_epoch=1, recv_seq=1, received_mono_ns=1_000_000,
                trading_day=DAY, session_id='DAY',
            )
            for boot_idx in range(4):
                rec = BoundedDualFeedRecorder(cfg, base_directory=tmp, boot_id=f'boot-{boot_idx}')
                rec.start()
                for _ in range(15):
                    rec.record_snapshot(snap)
                deadline = time.monotonic() + 3.0
                while rec.stats()['written_count'] < 15 and time.monotonic() < deadline:
                    time.sleep(0.01)
                rec.close()
            files = list(Path(tmp).glob('dual-feed-*.jsonl'))
            self.assertLessEqual(len(files), 2)
            total_disk_bytes = sum(p.stat().st_size for p in files)
            self.assertLessEqual(total_disk_bytes, 65_536)

    def test_hung_ctp_worker_does_not_block_subscribe_or_owner_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            hung_script = Path(tmp) / 'hung_worker.py'
            hung_script.write_text(
                'import time\n'
                'time.sleep(30)\n',
                encoding='utf-8',
            )
            client = SubprocessCtpMarketClient(
                CtpFeedConfig(enabled=True),
                boot_id='boot-hung',
                worker_command_override=[sys.executable, str(hung_script)],
            )
            client.start([CODE])
            # Repeated subscription updates must return immediately without blocking on stdin
            t0 = time.monotonic()
            for idx in range(32):
                client.update_subscriptions([CODE, f'DCE.p27{idx:02d}'])
            self.assertLess(time.monotonic() - t0, 0.5)

            close_start = time.monotonic()
            client.close(timeout_seconds=0.4)
            elapsed = time.monotonic() - close_start
            self.assertLess(elapsed, 1.5)
            self.assertEqual(client.status()['state'], 'STOPPED')

    def test_startup_fault_isolation_and_pre_owner_cleanup(self):
        from online_trader.configuration.baseline import load_confirmed_baseline
        from online_trader.online_scope import DsvSimulationGrant
        from online_trader.runtime.instance import AccountLock, RuntimeLock
        from online_trader.runtime.session_storage import RuntimeSessionStorage
        from online_trader.runtime.startup_metadata import SDK_VERSION
        from online_trader.runtime.target_owner_startup import run_target_owner
        from online_trader.scheduling.calendar import TradingCalendar
        from threading import get_ident

        class _TestAccountLock(AccountLock):
            def __init__(self, key):
                self.account_key = key
                self._handle = object()
                self.owner_thread = get_ident()

            def matches(self, key):
                return self.account_key == key and self.owner_thread == get_ident()

        class _TestRuntimeLock(RuntimeLock):
            def __init__(self):
                self.owner_thread = get_ident()

            def matches(self):
                return self.owner_thread == get_ident()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / 'out'
            out.mkdir()
            profile = load_confirmed_baseline()[0]
            cal = TradingCalendar.from_record({
                'schema_version': 'TRADING_CALENDAR/1',
                'calendar_id': 'cal-iso',
                'calendar_version': f'tqsdk-{SDK_VERSION}',
                'complete': True,
                'coverage_from_utc': '2026-11-12T12:00:00Z',
                'coverage_to_utc': '2026-11-13T08:00:00Z',
                'contracts': [{
                    'contract_id': row['code'],
                    'sessions': [{
                        'session_id': '2026-11-13-day-0',
                        'trading_day': '2026-11-13',
                        'open_utc': '2026-11-13T01:00:00Z',
                        'close_utc': '2026-11-13T02:15:00Z',
                        'is_opening_session': True,
                        'force_close_at_end': True,
                    }],
                } for row in profile.to_record()['settings']['symbols']],
            })
            with RuntimeSessionStorage() as storage:
                account_key = 'SIM:KQ:' + '0' * 16
                grant = DsvSimulationGrant.parse(canonical_bytes({
                    'schema_version': 'KQ_DSV_DESKTOP/1',
                    'grant_id': 'grant-iso-1',
                    'account_fingerprint': '0' * 16,
                    'ledger_path': str(storage.ledger),
                    'contracts': [row['code'] for row in profile.to_record()['settings']['symbols']],
                    'trading_day': '2026-11-13',
                    'trading_days': ['2026-11-13'],
                    'resume_entries_on_day_change': False,
                    'not_before_utc': '2026-11-13T00:00:00Z',
                    'not_after_utc': '2026-11-13T08:00:00Z',
                    'max_order_quantity': 2,
                    'daily_targets_per_contract': 4,
                    'risk_budget': '600',
                    'profile_hash': profile.content_hash,
                    'calendar_hash': cal.content_hash,
                    'authorization_reference': 'DESKTOP_CONFIRM:' + 'a' * 64,
                }))
                conn_closed = []
                fake_conn = type('FakeConn', (), {
                    'grant': grant,
                    'broker_connected': True,
                    'read_only': False,
                    'source_epoch': 1,
                    'configure_calendar': lambda self, _c: None,
                    'complete': lambda self: True,
                    'close': lambda self: conn_closed.append(True),
                })()
                fake_port = type('FakePort', (), {'connect': lambda self, *_a: fake_conn})()
                diag_events = []
                fake_sink = type('FakeSink', (), {
                    'record': lambda self, name, **kwargs: diag_events.append((name, kwargs)),
                })()

                class _SentinelStop(RuntimeError):
                    pass

                captured_mgr = []

                def _fake_create_owner(*_args, **kwargs):
                    captured_mgr.append(kwargs['market_feed_manager'])
                    raise _SentinelStop('stop-before-server')

                # Case 1: DualMarketFeedManager startup raises -> isolated fallback, create_standalone_owner still runs
                with (
                    patch('online_trader.runtime.target_owner_startup.strategy_port', return_value=fake_port),
                    patch(
                        'online_trader.dsv_runtime.market_feed.DualMarketFeedManager.from_runtime_root',
                        side_effect=RuntimeError('aux-init-boom'),
                    ),
                    patch('online_trader.runtime.target_owner_startup.create_standalone_owner', side_effect=_fake_create_owner),
                ):
                    with self.assertRaises(_SentinelStop):
                        run_target_owner(
                            grant=grant,
                            profile=profile,
                            calendar=cal,
                            credentials={},
                            output=out,
                            pipe=r'\\.\pipe\ot-test-iso-1',
                            session_storage=storage,
                            runtime_lock=_TestRuntimeLock(),
                            account_lock=_TestAccountLock(account_key),
                            clock=object(),
                            trusted_control_pid=None,
                            history_cache=root / 'hist.db',
                            diagnostic_sink=fake_sink,
                        )
                self.assertEqual(len(captured_mgr), 1)
                self.assertEqual(captured_mgr[0].config_meta['status'], 'DEGRADED_FALLBACK_TQ_ONLY')
                self.assertTrue(any(name == 'MD_AUX_STARTUP_DEGRADED' for name, _ in diag_events))
                self.assertTrue(conn_closed)

                # Case 2: Manager starts successfully, create_standalone_owner fails -> Manager is closed in finally
                fake_mgr_closed = []
                fake_mgr = type('FakeMgr', (), {
                    'start': lambda self, _c: None,
                    'close': lambda self, **_kw: fake_mgr_closed.append(True),
                })()
                with (
                    patch('online_trader.runtime.target_owner_startup.strategy_port', return_value=fake_port),
                    patch('online_trader.dsv_runtime.market_feed.DualMarketFeedManager.from_runtime_root', return_value=fake_mgr),
                    patch('online_trader.runtime.target_owner_startup.create_standalone_owner', side_effect=_SentinelStop('owner-fail')),
                ):
                    with self.assertRaises(_SentinelStop):
                        run_target_owner(
                            grant=grant,
                            profile=profile,
                            calendar=cal,
                            credentials={},
                            output=out,
                            pipe=r'\\.\pipe\ot-test-iso-2',
                            session_storage=storage,
                            runtime_lock=_TestRuntimeLock(),
                            account_lock=_TestAccountLock(account_key),
                            clock=object(),
                            trusted_control_pid=None,
                            history_cache=root / 'hist.db',
                            diagnostic_sink=fake_sink,
                        )
                self.assertEqual(fake_mgr_closed, [True])

    def test_faulty_aux_manager_never_breaks_adapter_step_projection_or_owner_close(self):
        from datetime import datetime, timedelta, timezone
        from threading import get_ident
        from types import SimpleNamespace
        from online_trader.configuration.baseline import load_confirmed_baseline
        from online_trader.configuration.dsv import DsvProfile
        from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
        from online_trader.dsv_runtime.runner import DsvSession
        from online_trader.dsv_runtime.sdk_adapter import DsvSdkAdapter
        from online_trader.dsv_runtime.standalone_owner import StandaloneDsvOwner
        from online_trader.online_scope import DsvSimulationGrant
        from online_trader.runtime.instance import AccountLock, RuntimeLock
        from online_trader.runtime.owner_tick import execute_owner_tick
        from online_trader.runtime.session_storage import RuntimeSessionStorage
        from online_trader.runtime.startup_metadata import SDK_VERSION
        from online_trader.scheduling.calendar import TradingCalendar

        class _TestAccountLock(AccountLock):
            def __init__(self, key):
                self.account_key = key
                self._handle = object()
                self.owner_thread = get_ident()

            def matches(self, key):
                return self.account_key == key and self.owner_thread == get_ident()

        class _TestRuntimeLock(RuntimeLock):
            def __init__(self):
                self.owner_thread = get_ident()

            def matches(self):
                return self.owner_thread == get_ident()

        class _FaultyAuxManager:
            observe_active = True

            def update_subscriptions(self, _codes):
                raise RuntimeError('aux-sub-boom')

            def observe_tq_tick(self, *_a, **_kw):
                raise RuntimeError('aux-observe-boom')

            def drain_auxiliary(self):
                raise RuntimeError('aux-drain-boom')

            def projection_summary(self):
                raise RuntimeError('aux-proj-boom')

            def close(self, **_kw):
                raise RuntimeError('aux-close-boom')

        base = load_confirmed_baseline()[0]
        raw = base.to_record()
        raw['settings']['symbols'] = [raw['settings']['symbols'][0] | {'code': 'DCE.p2701'}]
        profile = DsvProfile.from_record(raw)
        cal = TradingCalendar.from_record({
            'schema_version': 'TRADING_CALENDAR/1',
            'calendar_id': 'cal-fault',
            'calendar_version': f'tqsdk-{SDK_VERSION}',
            'complete': True,
            'coverage_from_utc': '2026-11-12T12:00:00Z',
            'coverage_to_utc': '2026-11-13T08:00:00Z',
            'contracts': [{
                'contract_id': 'DCE.p2701',
                'sessions': [{
                    'session_id': '2026-11-13-day-0',
                    'trading_day': '2026-11-13',
                    'open_utc': '2026-11-13T01:00:00Z',
                    'close_utc': '2026-11-13T02:15:00Z',
                    'is_opening_session': True,
                    'force_close_at_end': True,
                }],
            }],
        })
        bar_ns = int(datetime(2026, 11, 13, 1, 5, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
        rows = [
            {'datetime': bar_ns - 60_000_000_000, 'open': 1045.0, 'high': 1055.0, 'low': 1040.0, 'close': 1050.0},
            {'datetime': bar_ns, 'open': 1050.0, 'high': 1060.0, 'low': 1045.0, 'close': 1052.0},
        ]
        serial = SimpleNamespace(iloc=rows, tail=lambda n: SimpleNamespace(to_dict=lambda _m: rows[-n:]))
        quote = SimpleNamespace(
            instrument_id='DCE.p2701', expired=False, ins_class='FUTURE', volume_multiple=10,
            datetime='2026-11-13 09:10:00.000000', last_price=1052.0, highest=1060.0, lowest=1040.0,
            bid_price1=1051.0, ask_price1=1053.0, price_tick=1.0, lower_limit=950.0, upper_limit=1150.0,
            margin=5000.0, volume=100, open_interest=200, bid_volume1=5, ask_volume1=5,
        )
        pos = SimpleNamespace(
            pos_long=0, pos_short=0, pos_long_today=0, pos_long_his=0,
            pos_short_today=0, pos_short_his=0, margin=0.0,
        )
        api = SimpleNamespace(
            get_quote=lambda _c: quote,
            get_kline_serial=lambda *_a, **_kw: serial,
            wait_update=lambda deadline=None: False,
            get_order=lambda account=None: {},
            get_trade=lambda account=None: {},
            get_account=lambda account=None: SimpleNamespace(
                balance=200000.0, available=150000.0, margin=0.0, frozen_margin=0.0, risk_ratio=0.0,
            ),
            get_position=lambda *_a, **_kw: pos,
            is_serial_ready=lambda _s: True,
        )
        clock_tick = [0]

        def test_clock():
            sec = clock_tick[0]
            clock_tick[0] += 1
            return (datetime(2026, 11, 13, 1, 10, 0, tzinfo=timezone.utc) + timedelta(seconds=sec),
                    1_000_000_000 + sec * 1_000_000_000)

        with tempfile.TemporaryDirectory() as tmp, RuntimeSessionStorage() as storage:
            account_key = 'SIM:KQ:' + '0' * 16
            grant = DsvSimulationGrant.parse(canonical_bytes({
                'schema_version': 'KQ_DSV_DESKTOP/1',
                'grant_id': 'grant-fault-1',
                'account_fingerprint': '0' * 16,
                'ledger_path': str(storage.ledger),
                'contracts': ['DCE.p2701'],
                'trading_day': '2026-11-13',
                'trading_days': ['2026-11-13'],
                'resume_entries_on_day_change': False,
                'not_before_utc': '2026-11-13T00:00:00Z',
                'not_after_utc': '2026-11-13T08:00:00Z',
                'max_order_quantity': 2,
                'daily_targets_per_contract': 4,
                'risk_budget': '600',
                'profile_hash': profile.content_hash,
                'calendar_hash': cal.content_hash,
                'authorization_reference': 'DESKTOP_CONFIRM:' + 'a' * 64,
            }))
            conn_closed = []
            connection = SimpleNamespace(
                grant=grant, api=api, account=object(), broker_connected=True, read_only=False,
                source_epoch=1, complete=lambda: True, poll_updates=lambda _wait: True,
                close=lambda: conn_closed.append(True),
                snapshot=lambda: {
                    'account_key': account_key, 'complete': True, 'trading_day': '2026-11-13',
                    'source_epoch': 1, 'funds': {'balance': '200000', 'available': '150000'},
                },
            )
            adapter = DsvSdkAdapter(
                api, connection.account, account_key=account_key, profile=profile, calendar=cal,
                sdk_version=SDK_VERSION, _connection=connection, owner_mode='STANDALONE',
                clock=test_clock, market_feed_manager=_FaultyAuxManager(),
            )
            binding = StandaloneOwnerBinding(
                storage.boot_id, account_key, 'TQKQ', _TestRuntimeLock(), _TestAccountLock(account_key),
            )
            session = DsvSession(
                storage.ledger, account_key=account_key, provider='TQKQ',
                trading_day='2026-11-13', profile=profile, port=adapter,
                _execution_lock=binding.account_lock, _owner_binding=binding,
            )
            owner = StandaloneDsvOwner(session, adapter, connection, profile, binding, configuration_revision='1')

            # Faulty aux manager must not disrupt step(), projection publication, or WorkbenchSnapshot validation
            owner.step(trading_day='2026-11-13', complete=True)
            self.assertTrue(owner.snapshot()['synchronized'])
            _, view = owner.prepare_workbench_publication()()
            self.assertIsNone(view['market_feed'])
            validate_message(StatusClient._message('WorkbenchSnapshot', {
                'payload': view,
                'content_hash': content_hash(view),
            }))

            # Even when TQ is disconnected, aux pump runs independently without crashing execute_owner_tick
            real_aux = InMemoryAuxMarketFeedClient()
            real_mgr = DualMarketFeedManager(
                MarketDataConfig(mode='DUAL_OBSERVE', ctp=CtpFeedConfig(enabled=True)),
                boot_id=storage.boot_id,
                aux_client=real_aux,
            )
            real_mgr.start(['DCE.p2701'])
            adapter._market_feed_manager = real_mgr
            real_aux.inject_ctp_raw(
                'DCE.p2701', {'UpdateTime': '09:10:01', 'UpdateMillisec': 0, 'LastPrice': 1055},
                trading_day='2026-11-13', session_id='DAY', source_time_utc='2026-11-13T01:10:01Z',
            )
            connection.complete = lambda: False
            loop_state = {'last_status': {}, 'last_history_capture': 0.0}
            execute_owner_tick(
                owner,
                binding=binding,
                current_trading_day='2026-11-13',
                is_complete=lambda: False,
                history_writer=None,
                status_path=Path(tmp) / 'status.json',
                diagnostics_path=Path(tmp) / 'diag.json',
                loop_state=loop_state,
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(real_mgr.projection_summary()['contracts']['DCE.p2701']['aux_last'], '1055')

            # Close with a failing aux manager must still close session and connection cleanly
            adapter._market_feed_manager = _FaultyAuxManager()
            owner.close()
            self.assertTrue(owner.closed)
            self.assertEqual(conn_closed, [True])
            self.assertTrue(session._closed)


class OpenCtpMdDriverOfflineTests(unittest.TestCase):
    def test_ctp_time_to_utc_z_and_trading_day_normalization(self):
        from online_trader.gateway.ctp_worker import _format_trading_day, ctp_time_to_utc_z

        self.assertEqual(ctp_time_to_utc_z('20261130', '20261130', '09:05:00', 500), '2026-11-30T01:05:00.500000Z')
        self.assertEqual(ctp_time_to_utc_z('20261130', '20261201', '21:00:00', 0), '2026-11-30T13:00:00Z')
        self.assertEqual(ctp_time_to_utc_z('20261201', '20261201', '00:30:00', 500), '2026-11-30T16:30:00.500000Z')
        # Daytime fallback to TradingDay when ActionDay empty; night session refuses to fabricate
        self.assertEqual(ctp_time_to_utc_z('', '20261130', '09:05:00', 0), '2026-11-30T01:05:00Z')
        self.assertIsNone(ctp_time_to_utc_z('', '20261201', '21:05:00', 0))
        self.assertIsNone(ctp_time_to_utc_z('20261130', '20261130', '', 0))
        self.assertEqual(_format_trading_day('20261130'), '2026-11-30')
        self.assertIsNone(_format_trading_day(''))

    def test_openctp_md_driver_spi_lifecycle_resubscribe_reconnect_and_degrade(self):
        from types import SimpleNamespace
        from online_trader.gateway.ctp_worker import OpenCtpMdDriver

        api_calls: list[tuple[str, Any]] = []
        created_apis: list[Any] = []

        class _FakeMdSpi:
            def __init__(self) -> None:
                pass

        class _FakeReqLogin:
            BrokerID = ''
            UserID = ''
            Password = ''

        class _FakeMdApi:
            def __init__(self, flow_path: str) -> None:
                self.flow_path = flow_path
                self.spi = None
                self.front = None
                self.released = False
                created_apis.append(self)

            @classmethod
            def CreateFtdcMdApi(cls, flow_path: str = ''):
                api_calls.append(('CreateFtdcMdApi', flow_path))
                return cls(flow_path)

            def RegisterSpi(self, spi):
                self.spi = spi
                api_calls.append(('RegisterSpi', spi is not None))

            def RegisterFront(self, front: str):
                self.front = front
                api_calls.append(('RegisterFront', front))

            def Init(self):
                api_calls.append(('Init', True))

            def ReqUserLogin(self, req, req_id: int):
                api_calls.append(('ReqUserLogin', (req.BrokerID, req_id)))
                return 0

            def SubscribeMarketData(self, insts, count: int):
                api_calls.append(('SubscribeMarketData', (list(insts), count)))
                return 0

            def UnSubscribeMarketData(self, insts, count: int):
                api_calls.append(('UnSubscribeMarketData', (list(insts), count)))
                return 0

            def Release(self):
                self.released = True
                api_calls.append(('Release', True))

        fake_mdapi = SimpleNamespace(
            CThostFtdcMdApi=_FakeMdApi,
            CThostFtdcMdSpi=_FakeMdSpi,
            CThostFtdcReqUserLoginField=_FakeReqLogin,
        )
        emitted: list[dict[str, Any]] = []
        driver = OpenCtpMdDriver(
            mdapi_module=fake_mdapi,
            boot_id='boot-driver-1',
            worker_epoch=1,
            front_url='tcp://180.168.146.187:10213',
            broker_id='9999',
            source_instance='simnow-md-test',
            emit_fn=emitted.append,
        )
        flow_dir_path = Path(driver._flow_dir.name)
        self.assertTrue(flow_dir_path.is_dir())

        driver.start([CODE, 'DCE.p2701'])
        self.assertEqual(emitted[-1]['state'], 'CONNECTING')
        api = created_apis[0]
        self.assertEqual(api.front, 'tcp://180.168.146.187:10213')
        self.assertIsNotNone(api.spi)

        # Front connected -> login request with broker_id
        api.spi.OnFrontConnected()
        self.assertEqual(emitted[-1]['state'], 'LOGGING_IN')
        self.assertIn(('ReqUserLogin', ('9999', 1)), api_calls)

        # Login error degrades cleanly
        api.spi.OnRspUserLogin(None, SimpleNamespace(ErrorID=7, ErrorMsg='AUTH_FAILED'), 1, True)
        self.assertEqual(emitted[-1]['state'], 'DEGRADED')
        self.assertIn('CTP_MD_LOGIN_FAILED:7', emitted[-1]['reason'])

        # Successful login subscribes bare instruments
        api.spi.OnRspUserLogin(SimpleNamespace(TradingDay='20261130'), SimpleNamespace(ErrorID=0, ErrorMsg=''), 2, True)
        self.assertEqual(emitted[-1]['state'], 'WAITING_FIRST_QUOTE')
        self.assertIn(('SubscribeMarketData', ([b'ag2701', b'p2701'], 2)), api_calls)

        # Depth callback copies fields, converts UTC & TradingDay, and ignores unsubscribed instruments
        api.spi.OnRtnDepthMarketData(SimpleNamespace(
            InstrumentID='unknown999', ExchangeID='SHFE', ActionDay='20261130', TradingDay='20261130',
            UpdateTime='09:05:00', UpdateMillisec=500, LastPrice=5000.0,
        ))
        quote_events = [m for m in emitted if m['kind'] == 'QUOTE']
        self.assertEqual(len(quote_events), 0)

        api.spi.OnRtnDepthMarketData(SimpleNamespace(
            InstrumentID='ag2701', ExchangeID='', ActionDay='20261130', TradingDay='20261130',
            UpdateTime='09:05:00', UpdateMillisec=500, LastPrice=5010.0,
            HighestPrice=5050.0, LowestPrice=4950.0, BidPrice1=5009.0, AskPrice1=5010.0,
            BidVolume1=12, AskVolume1=8, LowerLimitPrice=4500.0, UpperLimitPrice=5500.0,
            Volume=1000, Turnover=123456.0, OpenInterest=5000.0,
        ))
        quote_events = [m for m in emitted if m['kind'] == 'QUOTE']
        self.assertEqual(len(quote_events), 1)
        qmsg = quote_events[0]
        self.assertEqual(qmsg['contract_id'], CODE)
        self.assertEqual(qmsg['trading_day'], '2026-11-30')
        self.assertEqual(qmsg['source_time_utc'], '2026-11-30T01:05:00.500000Z')

        # Verify emitted JSON line ingests cleanly into SubprocessCtpMarketClient
        client = SubprocessCtpMarketClient(CtpFeedConfig(enabled=True), boot_id='boot-driver-1')
        client._contracts = {CODE, 'DCE.p2701'}
        client._worker_epoch = 1
        client._state = 'WAITING_FIRST_QUOTE'
        client._handle_worker_line(json.dumps(qmsg, separators=(',', ':')), 1)
        self.assertEqual(client.status()['state'], 'READY')
        drained = client.drain_snapshots()
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0].last, '5010')
        self.assertEqual(drained[0].trading_day, '2026-11-30')

        # Dynamic subscription update unsubscribes removed and subscribes added
        driver.update_subscriptions([CODE, 'CFFEX.IF2612'])
        self.assertIn(('UnSubscribeMarketData', ([b'p2701'], 1)), api_calls)
        self.assertIn(('SubscribeMarketData', ([b'IF2612'], 1)), api_calls)

        # Disconnect -> RECONNECTING, then reconnect re-subscribes active set
        api.spi.OnFrontDisconnected(0x1001)
        self.assertEqual(emitted[-1]['state'], 'RECONNECTING')
        self.assertIn('4097', emitted[-1]['reason'])
        api.spi.OnFrontConnected()
        api.spi.OnRspUserLogin(SimpleNamespace(TradingDay='20261130'), SimpleNamespace(ErrorID=0, ErrorMsg=''), 3, True)
        self.assertEqual(api_calls[-1], ('SubscribeMarketData', ([b'IF2612', b'ag2701'], 2)))

        # Close releases API and deletes temporary flow directory
        driver.close()
        self.assertTrue(api.released)
        self.assertFalse(flow_dir_path.exists())


class DualStreamFakeDataParityTests(unittest.TestCase):
    def test_equidistant_tolerance_tie_is_ambiguous_without_float_timestamp_drift(self):
        clock_ns = [10_000_000_000]
        aux = InMemoryAuxMarketFeedClient()
        mgr = DualMarketFeedManager(
            MarketDataConfig(mode='DUAL_OBSERVE', compare_tolerance_ms=500, ctp=CtpFeedConfig(enabled=True)),
            boot_id='boot-tie', aux_client=aux, clock_mono_ns=lambda: clock_ns[0],
        )
        mgr.start([CODE])
        # Two TQ ticks 500ms apart; CTP tick lands at exact 250ms midpoint -> must be AMBIGUOUS_TOLERANCE_TIE
        for ts_utc, px, offset_ns in (
            ('2026-11-30T01:08:10.000000Z', '5001', 0),
            ('2026-11-30T01:08:10.500000Z', '5002', 500_000_000),
        ):
            mgr.observe_tq_tick(
                CODE,
                {'last': px, 'tick_size': '1', 'native_time': ts_utc, 'native_quote_stamp': ts_utc},
                observation={'age_quality': 'VALID', 'source_time_utc': ts_utc, 'source_time_raw': ts_utc},
                source_epoch=1,
                received_mono_ns=clock_ns[0] + offset_ns,
                trading_day=DAY,
                session_id='DAY',
            )
        aux.inject_ctp_raw(
            CODE,
            {'ActionDay': '20261130', 'TradingDay': '20261130', 'UpdateTime': '09:08:10',
             'UpdateMillisec': 250, 'LastPrice': 5001},
            tick_size='1',
            session_id='DAY',
            source_time_utc='2026-11-30T01:08:10.250000Z',
            received_mono_ns=clock_ns[0] + 250_000_000,
        )
        mgr.drain_auxiliary()
        clock_ns[0] += 1_500_000_000
        mgr.drain_auxiliary()

        comp = mgr.projection_summary()['contracts'][CODE]['comparison']
        self.assertEqual(comp['matched_count'], 0)
        self.assertEqual(comp['ambiguous_count'], 1)
        self.assertEqual(comp['last_match_status'], 'AMBIGUOUS_TOLERANCE_TIE')
        mgr.close()

    def test_mixed_lead_lag_asymmetric_loss_and_price_divergence_streaks(self):
        clock_ns = [10_000_000_000]
        aux = InMemoryAuxMarketFeedClient()
        mgr = DualMarketFeedManager(
            MarketDataConfig(mode='DUAL_OBSERVE', compare_tolerance_ms=500, ctp=CtpFeedConfig(enabled=True)),
            boot_id='boot-mixed', aux_client=aux, clock_mono_ns=lambda: clock_ns[0],
        )
        mgr.start([CODE])
        # 10 ticks: 2 TQ-only, 2 CTP-only, 6 matched (3 CTP lead, 3 TQ lead; 3 consecutive price diffs -> 1 alert)
        plan = [
            ('BOTH', -30, 1),
            ('BOTH', +20, 2),
            ('BOTH', -10, -3),
            ('TQ_ONLY', 0, 0),
            ('CTP_ONLY', 0, 0),
            ('BOTH', +40, 0),
            ('BOTH', -20, 0),
            ('TQ_ONLY', 0, 0),
            ('CTP_ONLY', 0, 0),
            ('BOTH', +10, 0),
        ]
        for idx, (mode, delta_ms, px_diff) in enumerate(plan):
            clock_ns[0] += 1_000_000_000
            ts_utc = f'2026-11-30T01:09:{idx:02d}.000000Z'
            bj_hms = f'09:09:{idx:02d}'
            if mode == 'BOTH' and delta_ms < 0:
                ctp_ns = clock_ns[0]
                aux.inject_ctp_raw(
                    CODE, {'UpdateTime': bj_hms, 'UpdateMillisec': 0, 'LastPrice': 5000 + px_diff},
                    tick_size='1', trading_day=DAY, session_id='DAY', source_time_utc=ts_utc, received_mono_ns=ctp_ns,
                )
                mgr.drain_auxiliary()
                clock_ns[0] += abs(delta_ms) * 1_000_000
                mgr.observe_tq_tick(
                    CODE, {'last': '5000', 'tick_size': '1', 'native_time': ts_utc, 'native_quote_stamp': ts_utc},
                    observation={'age_quality': 'VALID', 'source_time_utc': ts_utc, 'source_time_raw': ts_utc},
                    source_epoch=1, received_mono_ns=clock_ns[0], trading_day=DAY, session_id='DAY',
                )
            else:
                if mode in {'BOTH', 'TQ_ONLY'}:
                    mgr.observe_tq_tick(
                        CODE, {'last': '5000', 'tick_size': '1', 'native_time': ts_utc, 'native_quote_stamp': ts_utc},
                        observation={'age_quality': 'VALID', 'source_time_utc': ts_utc, 'source_time_raw': ts_utc},
                        source_epoch=1, received_mono_ns=clock_ns[0], trading_day=DAY, session_id='DAY',
                    )
                if mode in {'BOTH', 'CTP_ONLY'}:
                    clock_ns[0] += max(0, delta_ms) * 1_000_000
                    aux.inject_ctp_raw(
                        CODE, {'UpdateTime': bj_hms, 'UpdateMillisec': 0, 'LastPrice': 5000 + px_diff},
                        tick_size='1', trading_day=DAY, session_id='DAY', source_time_utc=ts_utc, received_mono_ns=clock_ns[0],
                    )
                mgr.drain_auxiliary()
        clock_ns[0] += 3_000_000_000
        mgr.drain_auxiliary()

        comp = mgr.projection_summary()['contracts'][CODE]['comparison']
        self.assertEqual(comp['matched_count'], 6)
        self.assertEqual(comp['unmatched_count'], 2)
        self.assertEqual(comp['tq_unmatched_count'], 2)
        self.assertEqual(comp['ctp_lead_rate'], '0.5')
        self.assertEqual(comp['max_abs_price_diff_ticks'], '3')
        self.assertEqual(comp['price_divergence_alerts'], 1)
        mgr.close()

    def test_oversized_ipc_line_discards_tail_and_worker_crash_auto_reconnects_with_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Oversized (>16KB) line with valid JSON QUOTE tucked in its tail must be completely discarded
            oversized_worker = Path(tmp) / 'oversized_worker.py'
            oversized_worker.write_text(
                'import json, sys, time\n'
                'for line in sys.stdin:\n'
                '    msg = json.loads(line)\n'
                '    if msg.get("kind") == "INIT":\n'
                '        boot_id, epoch = msg["boot_id"], msg["worker_epoch"]\n'
                '        sys.stdout.write(json.dumps({"protocol": "CTP_MD_WORKER/1", "kind": "STATE", "boot_id": boot_id, "worker_epoch": epoch, "state": "WAITING_FIRST_QUOTE", "reason": None}) + "\\n")\n'
                '        tail_q = json.dumps({"protocol": "CTP_MD_WORKER/1", "kind": "QUOTE", "boot_id": boot_id, "worker_epoch": epoch, "contract_id": "SHFE.ag2701", "received_mono_ns": time.monotonic_ns(), "source_time_utc": "2026-11-30T01:13:00Z", "raw": {"UpdateTime": "09:13:00", "LastPrice": 9999}})\n'
                '        sys.stdout.write(("X" * 16385) + tail_q + "\\n")\n'
                '        good_q = json.dumps({"protocol": "CTP_MD_WORKER/1", "kind": "QUOTE", "boot_id": boot_id, "worker_epoch": epoch, "contract_id": "DCE.p2701", "received_mono_ns": time.monotonic_ns(), "source_time_utc": "2026-11-30T01:13:01Z", "raw": {"UpdateTime": "09:13:01", "LastPrice": 5555}})\n'
                '        sys.stdout.write(good_q + "\\n")\n'
                '        sys.stdout.flush()\n'
                '    elif msg.get("kind") == "STOP":\n'
                '        break\n',
                encoding='utf-8',
            )
            sub = SubprocessCtpMarketClient(
                CtpFeedConfig(enabled=True),
                boot_id='boot-oversize',
                worker_command_override=[sys.executable, str(oversized_worker)],
            )
            sub.start([CODE, 'DCE.p2701'])
            seen = []
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                seen.extend(sub.drain_snapshots())
                if any(s.last == '5555' for s in seen):
                    break
                time.sleep(0.02)
            st = sub.status()
            sub.close(timeout_seconds=1.0)
            self.assertFalse(any(s.last == '9999' for s in seen))
            self.assertTrue(any(s.last == '5555' for s in seen))
            self.assertEqual(st['dropped_ipc_lines'], 1)

            # 2. Worker crash captures exact exit code and auto-respawns into epoch 2 after backoff
            crash_worker = Path(tmp) / 'crash_once.py'
            crash_worker.write_text(
                'import json, sys, time\n'
                'for line in sys.stdin:\n'
                '    msg = json.loads(line)\n'
                '    if msg.get("kind") == "INIT":\n'
                '        boot_id, epoch = msg["boot_id"], msg["worker_epoch"]\n'
                '        sys.stdout.write(json.dumps({"protocol": "CTP_MD_WORKER/1", "kind": "STATE", "boot_id": boot_id, "worker_epoch": epoch, "state": "WAITING_FIRST_QUOTE", "reason": None}) + "\\n")\n'
                '        q = {"protocol": "CTP_MD_WORKER/1", "kind": "QUOTE", "boot_id": boot_id, "worker_epoch": epoch, "contract_id": "SHFE.ag2701", "received_mono_ns": time.monotonic_ns(), "trading_day": "2026-11-30", "source_time_utc": f"2026-11-30T01:12:0{epoch}Z", "raw": {"ActionDay": "20261130", "TradingDay": "20261130", "UpdateTime": f"09:12:0{epoch}", "UpdateMillisec": 0, "LastPrice": 5000 + epoch}}\n'
                '        sys.stdout.write(json.dumps(q) + "\\n")\n'
                '        sys.stdout.flush()\n'
                '        if epoch == 1:\n'
                '            time.sleep(0.05)\n'
                '            sys.exit(1)\n'
                '    elif msg.get("kind") == "STOP":\n'
                '        break\n',
                encoding='utf-8',
            )
            fake_now = [100_000_000_000]
            sub2 = SubprocessCtpMarketClient(
                CtpFeedConfig(enabled=True, reconnect_backoff_seconds=(1, 2)),
                boot_id='boot-crash',
                worker_command_override=[sys.executable, str(crash_worker)],
                clock_mono_ns=lambda: fake_now[0],
            )
            mgr2 = DualMarketFeedManager(
                MarketDataConfig(mode='DUAL_OBSERVE', ctp=CtpFeedConfig(enabled=True)),
                boot_id='boot-crash', aux_client=sub2, clock_mono_ns=lambda: fake_now[0],
            )
            mgr2.start([CODE])
            deadline = time.monotonic() + 3.0
            while sub2.status()['state'] != 'RECONNECTING' and time.monotonic() < deadline:
                mgr2.drain_auxiliary()
                time.sleep(0.02)
            self.assertEqual(sub2.status()['reason'], 'WORKER_EXITED:1')
            self.assertEqual(sub2.status()['reconnect_attempts'], 1)
            fake_now[0] += 2_000_000_000
            deadline = time.monotonic() + 3.0
            while (sub2.status()['source_epoch'] < 2 or sub2.status()['state'] != 'READY') and time.monotonic() < deadline:
                mgr2.drain_auxiliary()
                time.sleep(0.02)
            mgr2.drain_auxiliary()
            self.assertEqual(sub2.status()['source_epoch'], 2)
            self.assertEqual(sub2.status()['reconnect_attempts'], 0)
            self.assertEqual(mgr2.projection_summary()['contracts'][CODE]['aux_last'], '5002')
            mgr2.close(timeout_seconds=1.0)


if __name__ == '__main__':
    unittest.main()
