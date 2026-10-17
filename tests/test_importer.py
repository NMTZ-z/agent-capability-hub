import tempfile
import unittest
from pathlib import Path

from ach.importer.workbuddy import import_archive
from ach.registry.indexer import index_library, index_repository
from ach.registry.store import CapabilityStore


class WorkBuddyImporterTests(unittest.TestCase):
    def test_expert_playbook_prefers_agent_method_over_readme(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expert = root / "archive" / "experts" / "expert-with-readme"
            (expert / "agents").mkdir(parents=True)
            (expert / "README.md").write_text("# Packaging notes\n", encoding="utf-8")
            (expert / "agents" / "expert.md").write_text(
                "# Expert method\n\nUse evidence before conclusions.\n", encoding="utf-8"
            )

            import_archive(root / "archive", root)

            body = (root / "staging" / "experts" / "expert-with-readme" / "PLAYBOOK.md").read_text(
                encoding="utf-8"
            )
            self.assertIn("Use evidence before conclusions", body)
            self.assertNotIn("Packaging notes", body)

    def test_import_stages_skill_and_expert_without_executing_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "archive"
            (source / "skills" / "safe-skill" / "scripts").mkdir(parents=True)
            (source / "skills" / "safe-skill" / "SKILL.md").write_text(
                "---\ndescription: Review a repository\n---\n# Safe skill\n",
                encoding="utf-8",
            )
            (source / "skills" / "safe-skill" / "scripts" / "run.sh").write_text(
                "#!/bin/sh\nprintf 'must never execute during import'\n", encoding="utf-8"
            )
            (source / "experts" / "research-expert" / "agents").mkdir(parents=True)
            (source / "experts" / "research-expert" / "agents" / "research.md").write_text(
                "# Research expert\n\nUse primary sources and record provenance.\n",
                encoding="utf-8",
            )
            (source / "experts" / "research-expert" / "plugin.json").write_text(
                '{"name":"research-expert"}', encoding="utf-8"
            )

            report = import_archive(source, root)

            self.assertEqual(report.staged, ["expert/research-expert", "skill/safe-skill"])
            skill_stage = root / "staging" / "skills" / "safe-skill"
            expert_stage = root / "staging" / "experts" / "research-expert"
            self.assertEqual(
                (skill_stage / "manifest.toml").read_text(encoding="utf-8").count("unreviewed"), 1
            )
            self.assertTrue((skill_stage / "SKILL.md").exists())
            self.assertTrue((skill_stage / "payload" / "scripts" / "run.sh").exists())
            self.assertTrue((expert_stage / "PLAYBOOK.md").exists())
            self.assertFalse((root / "library" / "skills" / "safe-skill").exists())

            store = CapabilityStore(root / "registry" / "capabilities.db")
            store.rebuild(index_library(root))
            self.assertEqual(store.search("safe skill"), [])
            store.rebuild(index_repository(root))
            staged_result = store.search("safe skill")[0]
            self.assertEqual(staged_result.trust_level, "unreviewed")

    def test_symlink_payload_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "archive"
            skill = source / "skills" / "linked-skill"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("# Linked skill\n", encoding="utf-8")
            outside = root / "outside.txt"
            outside.write_text("outside", encoding="utf-8")
            (skill / "outside.txt").symlink_to(outside)

            report = import_archive(source, root)

            self.assertEqual(report.staged, ["skill/linked-skill"])
            self.assertFalse((root / "staging" / "skills" / "linked-skill" / "payload" / "outside.txt").exists())


if __name__ == "__main__":
    unittest.main()