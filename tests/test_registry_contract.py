"""Contract tests for AST-discovered unittest IDs and the compact module registry."""

from __future__ import annotations

import ast
import json
import unittest

from qa import test_registry, test_runner


class TestRegistryContractTests(unittest.TestCase):
    def test_ast_discovery_reads_test_methods_without_importing_module(self):
        tree = ast.parse(
            "import unittest\n"
            "raise RuntimeError('test module must not execute')\n"
            "class SampleTests(unittest.TestCase):\n"
            "    def test_first(self): pass\n"
            "    def helper(self): pass\n"
            "    def test_second(self): pass\n"
        )
        modules, names = test_registry._imports(tree)
        classes = test_registry._case_methods(tree, modules, names)
        self.assertEqual(
            {"SampleTests": ["test_first", "test_second"]},
            classes,
        )

    def test_manifest_accepts_only_profiles_and_real_platform_exceptions(self):
        discovered = {"test_sample": ["test_sample.SampleTests.test_first"]}
        manifest = {
            "schema_version": test_registry.SCHEMA,
            "modules": {
                "test_sample": {
                    "profiles": ["Unit"],
                    "platform": ["Windows"],
                }
            },
        }
        self.assertEqual([], test_registry.validate_manifest(manifest, discovered))

        invalid = {
            "schema_version": test_registry.SCHEMA,
            "modules": {
                "test_sample": {
                    "profiles": ["Unit"],
                    "tier": "T1",
                    "platform": ["Windows"],
                }
            },
        }
        self.assertTrue(
            any("only profiles and optional module platform" in item
                for item in test_registry.validate_manifest(invalid, discovered))
        )

        invalid_platform = {
            "schema_version": test_registry.SCHEMA,
            "modules": {
                "test_sample": {
                    "profiles": ["Unit"],
                    "platform": ["macOS"],
                }
            },
        }
        self.assertTrue(
            any("platform must be a non-empty Windows/Linux array" in item
                for item in test_registry.validate_manifest(invalid_platform, discovered))
        )

    def test_refresh_preserves_module_platform_and_drops_stale_modules(self):
        old = {
            "schema_version": test_registry.SCHEMA,
            "modules": {
                "test_keep": {"profiles": ["Runtime"], "platform": ["Windows"]},
                "test_removed": {"profiles": ["Unit"]},
            },
        }
        discovered = {
            "test_keep": ["test_keep.SampleTests.test_first"],
            "test_added": ["test_added.SampleTests.test_first"],
        }
        policies = {
            "test_keep": {"profiles": ["Unit"], "requirements": [], "case_overrides": {}},
            "test_added": {"profiles": ["Quick"], "requirements": [], "case_overrides": {}},
        }

        refreshed, changes = test_registry.refresh_manifest(old, discovered, policies)
        self.assertEqual(
            {"profiles": ["Runtime"], "platform": ["Windows"]},
            refreshed["modules"]["test_keep"],
        )
        self.assertEqual(
            {"profiles": ["Quick"]},
            refreshed["modules"]["test_added"],
        )
        self.assertNotIn("test_removed", refreshed["modules"])
        self.assertTrue(any(item.startswith("ADDED MODULE test_added") for item in changes))
        self.assertTrue(any(item.startswith("REMOVED MODULE test_removed") for item in changes))

    def test_runner_builds_records_from_ast_ids_and_preserves_platform_guards(self):
        manifest = {
            "modules": {
                "test_sample": {
                    "profiles": ["Unit"],
                    "platform": ["Windows"],
                }
            }
        }
        discovered = {
            "test_sample": [
                "test_sample.SampleTests.test_first",
                "test_sample.SampleTests.test_second",
            ]
        }
        policies = {
            "test_sample": {
                "requirements": ["PySide6"],
                "case_overrides": {
                    "SampleTests.test_second": {
                        "platform": ["Linux"],
                        "requirements": ["custom_dependency"],
                    }
                },
            }
        }

        records = test_runner._records(
            manifest, ["test_sample"], discovered, policies
        )
        self.assertEqual(
            [
                "test_sample.SampleTests.test_first",
                "test_sample.SampleTests.test_second",
            ],
            [item["test_id"] for item in records],
        )
        self.assertEqual([["Windows"], ["Linux"]], [item["platform"] for item in records])
        self.assertEqual(["PySide6", "custom_dependency"],
                         [records[0]["requirements"][0], records[1]["requirements"][0]])

    def test_full_offline_selects_all_modules_and_unit_keeps_explicit_profile(self):
        manifest = {
            "modules": {
                "test_unit": {"profiles": ["Unit"]},
                "test_quick": {"profiles": ["Quick"]},
            }
        }
        policies = {"test_unit": {}, "test_quick": {}}
        unit, _ = test_runner._selected_modules("Unit", manifest, policies)
        full, _ = test_runner._selected_modules("FullOffline", manifest, policies)
        self.assertEqual(["test_unit"], unit)
        self.assertEqual(["test_quick", "test_unit"], full)

    def test_compact_manifest_round_trips_without_case_ids(self):
        manifest = {
            "schema_version": test_registry.SCHEMA,
            "modules": {
                "test_sample": {"profiles": ["Unit"], "platform": ["Windows"]},
                "test_other": {"profiles": ["Quick"]},
            },
        }
        serialized = test_registry.serialize_manifest(manifest)
        self.assertEqual(manifest, json.loads(serialized))
        self.assertNotIn('"cases"', serialized)
        self.assertNotIn('"risk"', serialized)


if __name__ == "__main__":
    unittest.main()
