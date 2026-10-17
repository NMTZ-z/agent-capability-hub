import json
import tempfile
import unittest
from pathlib import Path

from ach.installer import InstallError, install_skill, uninstall_skill


def write_skill(root: Path, skill_id: str, *, trust_level: str = "reviewed", compatibility: str = "") -> Path:
    asset = root / "library" / "skills" / skill_id
    asset.mkdir(parents=True)
    manifest = [
        f'id = "{skill_id}"',
        'type = "skill"',
        f'name = "{skill_id}"',
        'description = "A test skill"',
        'body = "SKILL.md"',
        f'trust_level = "{trust_level}"',
    ]
    if compatibility:
        manifest.extend(["", "[compatibility]", compatibility])
    (asset / "manifest.toml").write_text("\n".join(manifest) + "\n", encoding="utf-8")
    (asset / "SKILL.md").write_text("# Safe skill\n", encoding="utf-8")
    return asset


class InstallerBehaviorTests(unittest.TestCase):
    def test_install_copies_reviewed_skill_and_uninstall_removes_only_managed_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = write_skill(root, "safe-skill", compatibility="codex = true")
            (asset / "payload").mkdir()
            (asset / "payload" / "README.md").write_text("payload\n", encoding="utf-8")
            destination = root / "agent-skills"

            result = install_skill(root, "safe-skill", destination, agent="codex")

            target = destination / "safe-skill"
            self.assertEqual(result["id"], "safe-skill")
            self.assertTrue((target / "SKILL.md").exists())
            self.assertEqual((target / "payload" / "README.md").read_text(encoding="utf-8"), "payload\n")
            record = json.loads((target / ".ach-install.json").read_text(encoding="utf-8"))
            self.assertEqual(record["manager"], "ach")
            self.assertEqual(record["agent"], "codex")

            removed = uninstall_skill(destination, "safe-skill")

            self.assertEqual(removed["id"], "safe-skill")
            self.assertFalse(target.exists())

    def test_install_rejects_unreviewed_and_incompatible_skills(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_skill(root, "unreviewed-skill", trust_level="unreviewed")
            write_skill(root, "hermes-only", compatibility="hermes = true")

            with self.assertRaises(InstallError):
                install_skill(root, "unreviewed-skill", root / "agent-skills", agent="codex")
            with self.assertRaises(InstallError):
                install_skill(root, "hermes-only", root / "agent-skills", agent="codex")

    def test_install_refuses_unmanaged_existing_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_skill(root, "safe-skill", compatibility="codex = true")
            destination = root / "agent-skills"
            target = destination / "safe-skill"
            target.mkdir(parents=True)
            (target / "user-file.txt").write_text("keep me\n", encoding="utf-8")

            with self.assertRaises(InstallError):
                install_skill(root, "safe-skill", destination, agent="codex")

            self.assertEqual((target / "user-file.txt").read_text(encoding="utf-8"), "keep me\n")

    def test_install_rejects_symlinked_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = write_skill(root, "linked-skill", compatibility="codex = true")
            outside = root / "outside.txt"
            outside.write_text("outside\n", encoding="utf-8")
            (asset / "payload.txt").symlink_to(outside)

            with self.assertRaises(InstallError):
                install_skill(root, "linked-skill", root / "agent-skills", agent="codex")

            self.assertFalse((root / "agent-skills" / "linked-skill").exists())


if __name__ == "__main__":
    unittest.main()
