from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ach.adapters.codex import CodexAgentAdapter
from ach.adapters.hermes import HermesAgentAdapter
from ach.cli import main
from ach.installer import InstallError


def write_skill(
    root: Path,
    skill_id: str = "safe-skill",
    compatibility: str = 'codex = true',
) -> Path:
    asset = root / "library" / "skills" / skill_id
    asset.mkdir(parents=True)
    (asset / "manifest.toml").write_text(
        "\n".join(
            [
                f'id = "{skill_id}"',
                'type = "skill"',
                f'name = "{skill_id}"',
                'description = "A safe test Skill."',
                'body = "SKILL.md"',
                'trust_level = "reviewed"',
                "",
                "[compatibility]",
                compatibility,
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (asset / "SKILL.md").write_text("# Safe Skill\n", encoding="utf-8")
    return asset


class CodexAdapterTests(unittest.TestCase):
    def test_status_is_read_only_and_reports_creatable_default_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            status = CodexAgentAdapter(home).inspect_target()

            self.assertFalse(status["skills_root_exists"])
            self.assertTrue(status["can_create"])
            self.assertTrue(status["ready"])
            self.assertFalse((home / ".codex").exists())

    def test_symlinked_codex_directory_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            outside = home / "outside"
            outside.mkdir()
            (home / ".codex").symlink_to(outside, target_is_directory=True)

            status = CodexAgentAdapter(home).inspect_target()

            self.assertFalse(status["ready"])
            self.assertTrue(status["codex_dir_is_symlink"])
            self.assertIn("symlink", status["reason"])

    def test_inspect_skill_reports_missing_without_creating_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)

            status = CodexAgentAdapter(home).inspect_skill("safe-skill")

            self.assertEqual(status["id"], "safe-skill")
            self.assertEqual(status["status"], "missing")
            self.assertFalse(status["installed"])
            self.assertFalse(status["managed"])
            self.assertFalse((home / ".codex").exists())

    def test_inspect_skill_distinguishes_managed_unmanaged_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "repo"
            home = base / "home"
            root.mkdir()
            home.mkdir()
            write_skill(root)
            adapter = CodexAgentAdapter(home)

            adapter.install(root, "safe-skill", confirmed=True)
            managed = adapter.inspect_skill("safe-skill")
            self.assertEqual(managed["status"], "installed")
            self.assertTrue(managed["installed"])
            self.assertTrue(managed["managed"])

            target = home / ".codex" / "skills" / "safe-skill"
            shutil.rmtree(target)
            target.mkdir()
            unmanaged = adapter.inspect_skill("safe-skill")
            self.assertEqual(unmanaged["status"], "present_unmanaged")
            self.assertFalse(unmanaged["installed"])
            self.assertFalse(unmanaged["managed"])

            outside = base / "outside"
            outside.mkdir()
            shutil.rmtree(target)
            target.symlink_to(outside, target_is_directory=True)
            symlinked = adapter.inspect_skill("safe-skill")
            self.assertEqual(symlinked["status"], "symlink")
            self.assertTrue(symlinked["is_symlink"])
            self.assertFalse(symlinked["installed"])

    def test_install_requires_explicit_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            home = Path(temp) / "home"
            root.mkdir()
            home.mkdir()
            write_skill(root)

            with self.assertRaisesRegex(InstallError, "explicit confirmation"):
                CodexAgentAdapter(home).install(root, "safe-skill", confirmed=False)

            self.assertFalse((home / ".codex").exists())

    def test_confirmed_install_and_uninstall_use_codex_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            home = Path(temp) / "home"
            root.mkdir()
            home.mkdir()
            write_skill(root)
            adapter = CodexAgentAdapter(home)

            result = adapter.install(root, "safe-skill", confirmed=True)
            target = home / ".codex" / "skills" / "safe-skill"

            self.assertEqual(result["agent"], "codex")
            self.assertTrue((target / "SKILL.md").is_file())
            record = json.loads((target / ".ach-install.json").read_text(encoding="utf-8"))
            self.assertEqual(record["agent"], "codex")

            removed = adapter.uninstall("safe-skill", confirmed=True)

            self.assertTrue(removed["removed"])
            self.assertFalse(target.exists())


class CodexAdapterCliTests(unittest.TestCase):
    def test_cli_status_and_confirmed_install_flow(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "repo"
            home = base / "home"
            root.mkdir()
            home.mkdir()
            write_skill(root)
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["--root", str(root), "codex", "status", "--home", str(home)]), 0)
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "codex",
                            "install",
                            "safe-skill",
                            "--home",
                            str(home),
                        ]
                    ),
                    2,
                )
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "codex",
                            "install",
                            "safe-skill",
                            "--home",
                            str(home),
                            "--confirm",
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "codex",
                            "uninstall",
                            "safe-skill",
                            "--home",
                            str(home),
                            "--confirm",
                        ]
                    ),
                    0,
                )

            self.assertIn('"agent": "codex"', output.getvalue())
            self.assertIn('"ready": true', output.getvalue())
            self.assertFalse((home / ".codex" / "skills" / "safe-skill").exists())


class HermesAdapterTests(unittest.TestCase):
    def test_status_uses_explicit_root_without_creating_hermes_home(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            skills_root = home / "hermes-skills"
            status = HermesAgentAdapter(home=home, skills_root=skills_root).inspect_target()

            self.assertEqual(status["agent"], "hermes")
            self.assertEqual(status["skills_root"], str(skills_root))
            self.assertTrue(status["skills_root_override"])
            self.assertTrue(status["ready"])
            self.assertFalse((home / ".hermes").exists())

    def test_default_root_honors_hermes_home_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            hermes_home = Path(temp) / "hermes-home"
            with patch.dict(os.environ, {"HERMES_HOME": str(hermes_home)}):
                status = HermesAgentAdapter().inspect_target()

            self.assertEqual(status["skills_root"], str(hermes_home / "skills"))
            self.assertTrue(status["ready"])
            self.assertFalse(hermes_home.exists())

    def test_confirmed_install_and_uninstall_use_hermes_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "repo"
            home = base / "home"
            skills_root = base / "hermes-skills"
            root.mkdir()
            home.mkdir()
            write_skill(root, compatibility="hermes = true")
            adapter = HermesAgentAdapter(home=home, skills_root=skills_root)

            result = adapter.install(root, "safe-skill", confirmed=True)
            target = skills_root / "safe-skill"

            self.assertEqual(result["agent"], "hermes")
            self.assertTrue((target / "SKILL.md").is_file())
            record = json.loads((target / ".ach-install.json").read_text(encoding="utf-8"))
            self.assertEqual(record["agent"], "hermes")

            removed = adapter.uninstall("safe-skill", confirmed=True)

            self.assertTrue(removed["removed"])
            self.assertFalse(target.exists())

    def test_cli_status_and_confirmed_install_flow(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "repo"
            skills_root = base / "hermes-skills"
            root.mkdir()
            write_skill(root, compatibility="hermes = true")
            output = io.StringIO()

            with contextlib.redirect_stdout(output):
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "hermes",
                            "status",
                            "--skills-root",
                            str(skills_root),
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "hermes",
                            "install",
                            "safe-skill",
                            "--skills-root",
                            str(skills_root),
                        ]
                    ),
                    2,
                )
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "hermes",
                            "install",
                            "safe-skill",
                            "--skills-root",
                            str(skills_root),
                            "--confirm",
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    main(
                        [
                            "--root",
                            str(root),
                            "hermes",
                            "uninstall",
                            "safe-skill",
                            "--skills-root",
                            str(skills_root),
                            "--confirm",
                        ]
                    ),
                    0,
                )

            self.assertIn('"agent": "hermes"', output.getvalue())
            self.assertFalse((skills_root / "safe-skill").exists())


if __name__ == "__main__":
    unittest.main()
