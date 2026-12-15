"""Verify AST discovery and conservative default test selection."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from qa import test_registry, test_runner


class AstRegistryDiscoveryTests(unittest.TestCase):
    def discover_source(self, source: str) -> tuple[dict[str, list[str]], dict[str, dict[str, object]]]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        test_root = Path(temporary.name)
        (test_root / 'test_new_module.py').write_text(source, encoding='utf-8')
        with patch.object(test_registry, 'TEST_ROOT', test_root):
            return test_registry.discover_case_data(test_root)

    def test_new_module_and_methods_are_discovered_without_importing_source(self):
        discovered, policies = self.discover_source(
            "raise RuntimeError('test source must not be imported')\n"
            "from unittest import TestCase\n"
            "class NewModuleTests(TestCase):\n"
            "    def test_first_case(self): pass\n"
            "    def test_second_case(self): pass\n"
        )

        module = 'test_new_module'
        self.assertEqual(discovered[module], [
            'test_new_module.NewModuleTests.test_first_case',
            'test_new_module.NewModuleTests.test_second_case',
        ])
        manifest = {'schema_version': test_registry.SCHEMA, 'modules': {}}
        self.assertEqual([], test_registry.validate_manifest(manifest, discovered))
        selected, _ = test_runner._selected_modules(
            'FullOffline', manifest, policies,
        )
        records = test_runner._records(manifest, selected, discovered, policies)
        self.assertEqual([row['test_id'] for row in records], discovered[module])

    def test_duplicate_method_ids_are_rejected(self):
        with self.assertRaisesRegex(test_registry.RegistryError, 'Duplicate test method'):
            self.discover_source(
                'from unittest import TestCase\n'
                'class DuplicateTests(TestCase):\n'
                '    def test_same(self): pass\n'
                '    def test_same(self): pass\n'
            )

    def test_dynamic_load_tests_hook_is_rejected(self):
        with self.assertRaisesRegex(test_registry.RegistryError, 'Dynamic unittest load_tests'):
            self.discover_source(
                'from unittest import TestCase\n'
                'def load_tests(loader, tests, pattern): return tests\n'
                'class DynamicTests(TestCase):\n'
                '    def test_case(self): pass\n'
            )

    def test_stale_case_override_is_rejected(self):
        discovered, _ = self.discover_source(
            'from unittest import TestCase\n'
            'class NewModuleTests(TestCase):\n'
            '    def test_current(self): pass\n'
        )
        problems = test_registry.validate_manifest({
            'schema_version': test_registry.SCHEMA,
            'modules': {
                'test_new_module': {
                    'profiles': ['Unit'],
                    'case_overrides': {'NewModuleTests.test_removed': {'platform': ['Windows']}},
                },
            },
        }, discovered)
        self.assertTrue(any('only profiles and optional module platform' in item for item in problems))

    def test_invalid_case_override_values_are_rejected(self):
        discovered, _ = self.discover_source(
            'from unittest import TestCase\n'
            'class NewModuleTests(TestCase):\n'
            '    def test_current(self): pass\n'
        )
        problems = test_registry.validate_manifest({
            'schema_version': test_registry.SCHEMA,
            'modules': {
                'test_new_module': {
                    'profiles': ['Unit'],
                    'case_overrides': {'NewModuleTests.test_current': {'platform': 'Windows'}},
                },
            },
        }, discovered)
        self.assertTrue(any('only profiles and optional module platform' in item for item in problems))


if __name__ == '__main__':
    unittest.main()
