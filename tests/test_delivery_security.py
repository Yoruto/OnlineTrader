"""Offline M08 delivery security tests for update payloads and portable bundle scanning."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from online_trader.updates import PAYLOAD_MARKER, PAYLOAD_SCHEMA, UpdateError, extract_bundle

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_portable_delivery():
    spec = importlib.util.spec_from_file_location(
        'portable_delivery_under_test', REPO_ROOT / 'scripts' / 'portable_delivery.py',
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _write_minimal_payload_bundle(root: Path, approval_name: str, *, version: str = '0.1.0.dev99') -> None:
    (root / 'OnlineTrader.exe').write_bytes(b'MZ')
    (root / 'OnlineTraderCLI.exe').write_bytes(b'MZ')
    resources = root / '_internal' / 'online_trader' / 'resources'
    resources.mkdir(parents=True, exist_ok=True)
    (resources / approval_name).write_text('{"ok": true}\n', encoding='utf-8')
    (root / PAYLOAD_MARKER).write_text(
        json.dumps({
            'schema_version': PAYLOAD_SCHEMA,
            'version': version,
            'standalone': False,
            'requires_managed_root': True,
        }),
        encoding='utf-8',
    )


class UpdatePayloadForbiddenMembersTests(unittest.TestCase):
    def _build_payload_zip(self, destination: Path, extra_members: dict[str, bytes]) -> Path:
        archive = destination / 'OnlineTrader-0.1.0.dev99-UpdatePayload.zip'
        marker = json.dumps({
            'schema_version': PAYLOAD_SCHEMA,
            'version': '0.1.0.dev99',
            'standalone': False,
            'requires_managed_root': True,
        }).encode('utf-8')
        with zipfile.ZipFile(archive, 'w') as zf:
            zf.writestr('OnlineTrader.exe', b'MZ')
            zf.writestr('OnlineTraderCLI.exe', b'MZ')
            zf.writestr('_internal/placeholder.txt', b'ok')
            zf.writestr(PAYLOAD_MARKER, marker)
            for name, raw in extra_members.items():
                zf.writestr(name, raw)
        return archive

    def test_extract_bundle_rejects_algo_market_and_local_members(self):
        forbidden_cases = (
            'algo-execution.json',
            'market-data.json',
            'sub/algo-execution.json',
            '.local/jihulab-release.token',
            '.git/HEAD',
            '.venv/pyvenv.cfg',
        )
        for member in forbidden_cases:
            with self.subTest(member=member), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                archive = self._build_payload_zip(base, {member: b'{}'})
                with self.assertRaises(UpdateError):
                    extract_bundle(archive, base / 'extracted', expected_version='0.1.0.dev99')


class PortableDeliverySecurityScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.delivery = _load_portable_delivery()

    def test_prepare_update_payload_strips_optional_user_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / 'bundle'
            bundle.mkdir()
            _write_minimal_payload_bundle(bundle, self.delivery.APPROVAL_RESOURCE)
            (bundle / 'algo-execution.json').write_text('{"enabled": true}', encoding='utf-8')
            (bundle / 'market-data.json').write_text('{"mode": "DUAL_OBSERVE"}', encoding='utf-8')
            self.delivery.prepare_update_payload(bundle, '0.1.0.dev99')
            self.assertFalse((bundle / 'algo-execution.json').exists())
            self.assertFalse((bundle / 'market-data.json').exists())

    def test_scan_rejects_forbidden_directories_and_secret_files(self):
        cases = (
            '.local/jihulab-release.json',
            '.git/config',
            '.venv/pyvenv.cfg',
            '.agents/skills/demo/SKILL.md',
            'jihulab-release.token',
            'nested/custom.token',
            'sim-futures-accounts.txt',
            '.env',
            '.env.production',
        )
        for rel in cases:
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as tmp:
                bundle = Path(tmp) / 'bundle'
                target = bundle / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('dummy', encoding='utf-8')
                with self.assertRaises(ValueError):
                    self.delivery.scan_bundle_security(bundle, repo_root=None)

    def test_scan_blocks_privileged_write_token_in_update_source_and_allows_read_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_dir = root / '.local'
            local_dir.mkdir()
            (local_dir / 'jihulab-release.token').write_text('glpat-WRITE-SECRET-123\n', encoding='utf-8')
            (local_dir / 'jihulab-owner.token').write_text('glpat-OWNER-SECRET-456\n', encoding='utf-8')

            bundle = root / 'bundle'
            bundle.mkdir()
            (bundle / 'update-source.json').write_text(
                json.dumps({'read_token': 'glpat-WRITE-SECRET-123'}), encoding='utf-8',
            )
            with self.assertRaises(ValueError) as raised:
                self.delivery.scan_bundle_security(bundle, repo_root=root)
            self.assertNotIn('glpat-WRITE-SECRET-123', str(raised.exception))

            (bundle / 'update-source.json').write_text(
                json.dumps({'read_token': 'glpat-OWNER-SECRET-456'}), encoding='utf-8',
            )
            with self.assertRaises(ValueError) as raised_owner:
                self.delivery.scan_bundle_security(bundle, repo_root=root)
            self.assertNotIn('glpat-OWNER-SECRET-456', str(raised_owner.exception))

            (bundle / 'update-source.json').write_text(
                json.dumps({'read_token': 'glpat-READ-ONLY-789'}), encoding='utf-8',
            )
            self.delivery.scan_bundle_security(bundle, repo_root=root)


if __name__ == '__main__':
    unittest.main()
