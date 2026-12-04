from datetime import date, datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from online_trader.configuration.contract_catalog_cache import (
    CATALOG_CACHE_SCHEMA,
    catalog_cache_path,
    load_catalog_cache,
    save_catalog_cache,
)


def _future_contract(product: str, *, years_ahead: int = 1) -> str:
    return f'SHFE.{product}{(date.today().year + years_ahead) % 100:02d}06'


class ContractCatalogCacheTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.path = catalog_cache_path(Path(self._temporary.name))

    def test_round_trip_keeps_only_active_sorted_contracts_and_saved_time(self):
        stamp = datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc)
        active = [_future_contract('cu'), _future_contract('ag')]
        self.assertTrue(save_catalog_cache(self.path, [*active, 'SHFE.cu2001', 'not-a-contract', 7], saved_at_utc=stamp))
        loaded = load_catalog_cache(self.path)
        self.assertIsNotNone(loaded)
        contracts, saved_at = loaded
        self.assertEqual(list(contracts), sorted(active))
        self.assertEqual(saved_at, stamp)
        self.assertEqual(list(self.path.parent.glob('.contract-catalog-*.tmp')), [])

    def test_empty_or_all_expired_catalog_is_not_saved(self):
        self.assertFalse(save_catalog_cache(self.path, []))
        self.assertFalse(save_catalog_cache(self.path, ['SHFE.cu2001']))
        self.assertFalse(self.path.exists())

    def test_expired_contracts_are_dropped_on_load(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({
            'schema': CATALOG_CACHE_SCHEMA,
            'saved_at_utc': '2020-01-01T00:00:00+00:00',
            'contracts': ['SHFE.cu2001'],
        }), encoding='utf-8')
        self.assertIsNone(load_catalog_cache(self.path))

    def test_missing_damaged_or_foreign_cache_is_treated_as_absent(self):
        self.assertIsNone(load_catalog_cache(self.path))
        self.path.parent.mkdir(parents=True)
        for text in ('{broken', '[]', json.dumps({'schema': 'OTHER/1', 'contracts': [], 'saved_at_utc': 'x'}),
                     json.dumps({'schema': CATALOG_CACHE_SCHEMA, 'contracts': 'x', 'saved_at_utc': 'x'}),
                     json.dumps({'schema': CATALOG_CACHE_SCHEMA, 'contracts': [_future_contract('cu')],
                                 'saved_at_utc': '2026-12-04T05:00:00'})):
            self.path.write_text(text, encoding='utf-8')
            self.assertIsNone(load_catalog_cache(self.path), text)

    def test_second_save_atomically_replaces_first(self):
        save_catalog_cache(self.path, [_future_contract('cu')])
        save_catalog_cache(self.path, [_future_contract('ag')])
        contracts, _ = load_catalog_cache(self.path)
        self.assertEqual(list(contracts), [_future_contract('ag')])


if __name__ == '__main__':
    unittest.main()
