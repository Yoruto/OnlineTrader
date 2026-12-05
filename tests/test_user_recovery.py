"""Offline unit tests for user self-recovery paths (history cache, overrides backup, UI hang guards)."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from online_trader.configuration.baseline import default_preview_profile
from online_trader.configuration.dsv import DsvProfile
from online_trader.configuration.repository import ParameterConfigRepository
from online_trader.desktop import workbench_instance
from online_trader.errors import TraderError
from online_trader.runtime.account_cache import BrokerHistoryWriter, initialize_cache


def _write_defaults_profile(directory: Path) -> DsvProfile:
    baseline = default_preview_profile()
    defaults_path = directory / 'OnlineTrader-parameters.json'
    defaults_path.write_text(
        json.dumps(baseline.to_settings(), ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    return baseline


def _profile_with_trade_override(baseline: DsvProfile, **trade_updates) -> DsvProfile:
    record = baseline.to_record()
    record['settings']['trade'].update(trade_updates)
    return DsvProfile.from_record(record)


class AccountHistoryCacheRecoveryTests(unittest.TestCase):
    def test_corrupt_sqlite_quarantined_and_rebuilt_on_initialize(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            wal_path = db_path.with_name('account-history.db-wal')
            db_path.write_bytes(b'not-a-valid-sqlite-database-header')
            wal_path.write_bytes(b'corrupt-wal-bytes')

            quarantined: list[Path] = []
            result = initialize_cache(db_path, 'TQKQ:recover-1', 'TQSDK_SIM', quarantine_record=quarantined)

            self.assertEqual(result, db_path.resolve())
            self.assertEqual(len(quarantined), 1)
            self.assertTrue(quarantined[0].is_file())
            self.assertIn('.corrupt-', quarantined[0].name)
            self.assertFalse(wal_path.exists())

            with closing(sqlite3.connect(db_path)) as conn:
                rows = conn.execute('SELECT account_key, provider FROM broker_history_scope').fetchall()
            self.assertEqual(rows, [('TQKQ:recover-1', 'TQSDK_SIM')])

    def test_scope_mismatch_still_fails_closed_without_quarantine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            initialize_cache(db_path, 'TQKQ:account-a', 'TQSDK_SIM')

            with self.assertRaises(TraderError) as ctx:
                initialize_cache(db_path, 'TQKQ:account-b', 'TQSDK_SIM')
            self.assertEqual(ctx.exception.code, 'E_SCOPE')
            self.assertFalse(any('.corrupt-' in p.name for p in Path(tmp).iterdir()))

    def test_broker_history_writer_notifies_on_corrupt_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'account-history.db'
            db_path.write_bytes(b'corrupted-history-file')
            errors: list[Exception] = []

            writer = BrokerHistoryWriter(db_path, 'TQKQ:recover-writer', 'TQSDK_SIM', on_error=errors.append)
            try:
                self.assertIsNotNone(writer.rebuilt_from_corrupt)
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], TraderError)
                self.assertEqual(errors[0].code, 'E_STORAGE')
            finally:
                writer.close()


class ConfigOverridesRecoveryTests(unittest.TestCase):
    def test_save_overrides_creates_backup_and_restores_after_corruption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = _write_defaults_profile(root)
            repo = ParameterConfigRepository(root)

            first_override = _profile_with_trade_override(baseline, max_daily_orders=2)
            second_override = _profile_with_trade_override(baseline, max_daily_orders=4)
            repo.save_overrides(first_override)
            self.assertFalse(repo.has_valid_backup())

            repo.save_overrides(second_override)
            self.assertTrue(repo.has_valid_backup())

            repo.overrides_path().write_text('{broken json', encoding='utf-8')
            with self.assertRaises(TraderError) as ctx:
                repo.load_effective()
            self.assertEqual(ctx.exception.code, 'E_RUNTIME_CONFIG')

            restored = repo.restore_overrides_from_backup()
            self.assertEqual(restored.content_hash, first_override.content_hash)
            self.assertEqual(repo.load_effective().content_hash, first_override.content_hash)
            self.assertTrue(any('OnlineTrader-overrides.json.corrupt-' in p.name for p in root.iterdir()))

    def test_corrupt_current_overrides_never_overwrites_good_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = _write_defaults_profile(root)
            repo = ParameterConfigRepository(root)

            first_override = _profile_with_trade_override(baseline, max_daily_orders=2)
            second_override = _profile_with_trade_override(baseline, max_daily_orders=3)
            third_override = _profile_with_trade_override(baseline, max_daily_orders=5)
            repo.save_overrides(first_override)
            repo.save_overrides(second_override)
            good_backup_bytes = repo.backup_overrides_path().read_bytes()

            repo.overrides_path().write_text('not-json', encoding='utf-8')
            repo.save_overrides(third_override)

            self.assertEqual(repo.backup_overrides_path().read_bytes(), good_backup_bytes)
            self.assertEqual(repo.load_effective().content_hash, third_override.content_hash)

    def test_reset_overrides_to_defaults_quarantines_corrupt_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = _write_defaults_profile(root)
            repo = ParameterConfigRepository(root)
            repo.overrides_path().write_text('{"schema_version": "BAD"}', encoding='utf-8')

            reset_profile = repo.reset_overrides_to_defaults()
            self.assertEqual(reset_profile.content_hash, baseline.content_hash)
            self.assertTrue(repo.overrides_path().is_file())
            self.assertFalse(repo.overrides_missing_with_backup())
            self.assertEqual(repo.load_effective().content_hash, baseline.content_hash)
            self.assertTrue(any('OnlineTrader-overrides.json.corrupt-' in p.name for p in root.iterdir()))


class WorkbenchHangRecoveryGuardTests(unittest.TestCase):
    def _write_record(self, path: Path, payload: dict) -> None:
        path.write_text(json.dumps(payload), encoding='utf-8')

    def test_terminate_unresponsive_workbench_refuses_owner_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            record_path = Path(tmp) / 'workbench-instance.json'
            self._write_record(
                record_path,
                {'role': 'WORKBENCH_UI', 'pid': 99999, 'executable': r'C:\OnlineTrader\OnlineTrader.exe'},
            )
            with (
                patch.object(workbench_instance, '_instance_record_path', return_value=record_path),
                patch.object(workbench_instance, 'read_runtime_instance', return_value={'pid': 99999}),
            ):
                self.assertFalse(workbench_instance.terminate_unresponsive_workbench())

    def test_terminate_unresponsive_workbench_refuses_cli_executable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            record_path = Path(tmp) / 'workbench-instance.json'
            self._write_record(
                record_path,
                {'role': 'WORKBENCH_UI', 'pid': 99998, 'executable': r'C:\OnlineTrader\OnlineTraderCLI.exe'},
            )
            with (
                patch.object(workbench_instance, '_instance_record_path', return_value=record_path),
                patch.object(workbench_instance, 'read_runtime_instance', return_value=None),
            ):
                self.assertFalse(workbench_instance.terminate_unresponsive_workbench())

    def test_terminate_unresponsive_workbench_refuses_self_pid_and_wrong_role(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            record_path = Path(tmp) / 'workbench-instance.json'
            self._write_record(
                record_path,
                {'role': 'WORKBENCH_UI', 'pid': os.getpid(), 'executable': r'C:\OnlineTrader\OnlineTrader.exe'},
            )
            with (
                patch.object(workbench_instance, '_instance_record_path', return_value=record_path),
                patch.object(workbench_instance, 'read_runtime_instance', return_value=None),
            ):
                self.assertFalse(workbench_instance.terminate_unresponsive_workbench())

            self._write_record(
                record_path,
                {'role': 'RUNTIME_OWNER', 'pid': 99997, 'executable': r'C:\OnlineTrader\OnlineTrader.exe'},
            )
            with (
                patch.object(workbench_instance, '_instance_record_path', return_value=record_path),
                patch.object(workbench_instance, 'read_runtime_instance', return_value=None),
            ):
                self.assertFalse(workbench_instance.terminate_unresponsive_workbench())


if __name__ == '__main__':
    unittest.main()
