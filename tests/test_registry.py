import json
import tempfile
import unittest
from pathlib import Path

from ach.registry.indexer import index_library, index_repository
from ach.registry.store import AmbiguousCapabilityError, CapabilityStore


def write_asset(root: Path, kind: str, asset_id: str, manifest: str, body: str) -> None:
    asset_dir = root / "library" / kind / asset_id
    asset_dir.mkdir(parents=True)
    (asset_dir / "manifest.toml").write_text(manifest, encoding="utf-8")
    body_name = {
        "workflows": "WORKFLOW.md",
        "experts": "PLAYBOOK.md",
        "skills": "SKILL.md",
        "recipes": "RECIPE.md",
    }[kind]
    (asset_dir / body_name).write_text(body, encoding="utf-8")


class RegistryBehaviorTests(unittest.TestCase):
    def test_catalog_sidecar_builds_body_free_card_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_asset(
                root,
                "skills",
                "catalog-skill",
                'id = "catalog-skill"\n'
                'type = "skill"\n'
                'name = "Catalog skill"\n'
                'description = "Generate a web page"\n'
                'body = "SKILL.md"\n'
                'trust_level = "reviewed"\n',
                "# Catalog skill\n",
            )
            (root / "catalog").mkdir()
            (root / "catalog" / "annotations.toml").write_text(
                '[assets."skill:catalog-skill"]\n'
                'domains = ["web"]\n'
                'functions = ["generation"]\n'
                'status = "pilot"\n'
                'readiness = "setup_required"\n'
                'execution_mode = "local_write"\n'
                'risk_flags = ["filesystem_write"]\n',
                encoding="utf-8",
            )

            capabilities = index_library(root)
            self.assertEqual(len(capabilities), 1)
            card = capabilities[0].to_catalog_dict()
            self.assertEqual(card["catalog_status"], "pilot")
            self.assertEqual(card["readiness"], "setup_required")
            self.assertEqual(card["domains"], ["web"])
            self.assertEqual(card["functions"], ["generation"])
            self.assertNotIn("body", card)
            self.assertEqual(card["catalog_origin"], "sidecar")

            store = CapabilityStore(root / "registry" / "capabilities.db")
            store.rebuild(capabilities)
            self.assertEqual([item.id for item in store.search("page", domains=["web"])], ["catalog-skill"])
            self.assertEqual(store.search("page", statuses=["enabled"]), [])
            self.assertEqual(
                store.search("page", statuses=["pilot"], readiness=["setup_required"])[0].id,
                "catalog-skill",
            )

    def test_staging_gets_shallow_heuristic_card_without_becoming_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            staged = root / "staging" / "skills" / "research-skill"
            staged.mkdir(parents=True)
            (staged / "manifest.toml").write_text(
                'id = "research-skill"\n'
                'type = "skill"\n'
                'name = "Research skill"\n'
                'description = "Research patent papers and analyze prior art"\n'
                'body = "SKILL.md"\n'
                'tags = ["imported"]\n'
                'trust_level = "unreviewed"\n'
                '\n[permissions]\n'
                'network = "unknown"\n'
                'shell = "unknown"\n',
                encoding="utf-8",
            )
            (staged / "SKILL.md").write_text("# Research\n", encoding="utf-8")

            item = index_repository(root)[0]
            self.assertEqual(item.catalog_status, "indexed")
            self.assertEqual(item.readiness, "unknown")
            self.assertEqual(item.execution_mode, "unknown")
            self.assertIn("unknown_permissions", item.risk_flags)
            self.assertIn("research", item.domains)
            self.assertIn("analysis", item.functions)

    def test_rebuild_and_search_returns_capability_metadata_and_body(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_asset(
                root,
                "workflows",
                "patent-landscape",
                """
id = "patent-landscape"
type = "workflow"
name = "Patent landscape research"
description = "Map prior art and technology routes before invention mining."
body = "WORKFLOW.md"
tags = ["patent", "research"]
domains = ["intellectual-property", "engineering"]
source = "local-starter"
source_id = "starter/patent-landscape"
trust_level = "reviewed"
version = "0.1.0"

[permissions]
filesystem_read = true
network = false

[compatibility]
codex = true
generic_mcp = true
""",
                "# Patent landscape\n\nSearch broadly, cluster prior art, then identify gaps.\n",
            )
            write_asset(
                root,
                "experts",
                "patent-strategist",
                """
id = "patent-strategist"
type = "expert"
name = "Patent strategist"
description = "Use feature matrices and claim-oriented reasoning for patent work."
body = "PLAYBOOK.md"
tags = ["patent", "strategy"]
source = "local-starter"
trust_level = "reviewed"
version = "0.1.0"
""",
                "# Patent strategist\n\nSeparate evidence, inference, and drafting hypotheses.\n",
            )

            capabilities = index_library(root)
            store = CapabilityStore(root / "registry" / "capabilities.db")
            store.rebuild(capabilities)

            results = store.search("patent", limit=10)
            self.assertEqual({item.id for item in results}, {"patent-landscape", "patent-strategist"})
            workflow = next(item for item in results if item.type == "workflow")
            self.assertEqual(workflow.trust_level, "reviewed")
            self.assertEqual(workflow.source_id, "starter/patent-landscape")
            self.assertIn("cluster prior art", workflow.body)
            self.assertEqual(store.search("patent", types=["expert"])[0].id, "patent-strategist")

            inspected = store.get("patent-landscape")
            self.assertIsNotNone(inspected)
            assert inspected is not None
            self.assertEqual(inspected.permissions["filesystem_read"], True)
            self.assertEqual(inspected.compatibility["generic_mcp"], True)

    def test_rebuild_removes_deleted_assets(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_asset(
                root,
                "skills",
                "one-skill",
                'id = "one-skill"\ntype = "skill"\nname = "One skill"\nbody = "SKILL.md"\n',
                "# One skill\n",
            )
            (root / "library" / "skills" / "one-skill" / "SKILL.md").write_text(
                "# One skill\n", encoding="utf-8"
            )
            store = CapabilityStore(root / "registry" / "capabilities.db")
            store.rebuild(index_library(root))
            self.assertIsNotNone(store.get("one-skill"))

            import shutil

            shutil.rmtree(root / "library" / "skills" / "one-skill")
            store.rebuild(index_library(root))
            self.assertIsNone(store.get("one-skill"))

    def test_search_result_is_json_serializable(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_asset(
                root,
                "skills",
                "json-skill",
                'id = "json-skill"\ntype = "skill"\nname = "JSON skill"\nbody = "SKILL.md"\n',
                "# JSON skill\n",
            )
            store = CapabilityStore(root / "registry" / "capabilities.db")
            store.rebuild(index_library(root))
            payload = store.search("JSON")[0].to_dict()
            json.dumps(payload, ensure_ascii=False)

    def test_same_id_can_exist_for_different_capability_types(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_asset(
                root,
                "workflows",
                "shared-name",
                'id = "shared-name"\ntype = "workflow"\nname = "Workflow shared name"\nbody = "WORKFLOW.md"\n',
                "# Workflow\n",
            )
            write_asset(
                root,
                "skills",
                "shared-name",
                'id = "shared-name"\ntype = "skill"\nname = "Skill shared name"\nbody = "SKILL.md"\n',
                "# Skill\n",
            )
            store = CapabilityStore(root / "registry" / "capabilities.db")
            store.rebuild(index_library(root))

            self.assertEqual(store.get("shared-name", "workflow").type, "workflow")
            self.assertEqual(store.get("shared-name", "skill").type, "skill")
            with self.assertRaises(AmbiguousCapabilityError):
                store.get("shared-name")


if __name__ == "__main__":
    unittest.main()
