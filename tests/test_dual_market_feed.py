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
        )
        mgr.start([CODE])

        # Observe 3 TQ ticks with 1-second spacing; CTP arrives 10ms earlier (-10ms) with 2-tick diff -> triggers alert on 3rd
        for idx in range(3):
            ts_utc = f'2026-11-30T01:05:0{idx}.000000Z'
            tq_mono = 1_000_000_000 + idx * 1_000_000_000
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
        aux.inject_ctp_raw(
            CODE,
            {'UpdateTime': '09:05:09', 'UpdateMillisec': 0, 'LastPrice': 5002},
            trading_day=DAY, session_id='DAY',
            source_time_utc='2026-11-30T01:05:09.000000Z',
            received_mono_ns=9_000_000_000,
        )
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
                        'tq_source_time_utc': '2026-11-30T01:05:00Z',
                        'aux_last': '5001',
                        'aux_source_time_raw': '20261130|20261130|09:05:00.000',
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
        self.assertIn('90.9%', panel.table.item(0, 4).text())
        self.assertIn('-12.5', panel.table.item(0, 7).text())


if __name__ == '__main__':
    unittest.main()
