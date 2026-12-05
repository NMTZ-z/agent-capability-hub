from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ach.planning import resolve_task_response


def write_formal_skill(
    root: Path,
    skill_id: str = "landing-page-generator",
    compatibility: str = "codex = true",
    catalog_status: str = "enabled",
) -> None:
    asset = root / "library" / "skills" / skill_id
    asset.mkdir(parents=True)
    (asset / "manifest.toml").write_text(
        "\n".join(
            [
                f'id = "{skill_id}"',
                'type = "skill"',
                f'name = "{skill_id}"',
                'description = "Generate HTML landing pages."',
                'tags = ["html", "landing-page", "介绍页"]',
                'body = "BODY.md"',
                'trust_level = "reviewed"',
                '',
                '[compatibility]',
                compatibility,
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (asset / "BODY.md").write_text("Generate HTML landing pages.\n", encoding="utf-8")
    if catalog_status != "enabled":
        catalog = root / "catalog"
        catalog.mkdir(exist_ok=True)
        (catalog / "annotations.toml").write_text(
            f'[assets."skill:{skill_id}"]\nstatus = "{catalog_status}"\n',
            encoding="utf-8",
        )


class PlanningResponseTests(unittest.TestCase):
    def test_agent_status_is_added_without_touching_codex_home(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            codex_home = Path(temp) / "codex-home"
            root.mkdir()
            codex_home.mkdir()
            write_formal_skill(root)

            response = resolve_task_response(
                root,
                "根据产品简介生成中文单文件 HTML 介绍页",
                agent="codex",
                codex_home=codex_home,
            )

            self.assertEqual([item["id"] for item in response["selected"]], ["landing-page-generator"])
            self.assertEqual(response["agent_status"]["agent"], "codex")
            self.assertTrue(response["agent_status"]["supported"])
            self.assertTrue(response["agent_status"]["status"]["ready"])
            self.assertEqual(
                response["agent_status"]["status"]["skills_root"],
                str(codex_home / ".codex" / "skills"),
            )
            self.assertFalse((codex_home / ".codex").exists())

    def test_selected_skill_status_reports_missing_skill_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            codex_home = Path(temp) / "codex-home"
            root.mkdir()
            codex_home.mkdir()
            write_formal_skill(root)

            response = resolve_task_response(
                root,
                "根据产品简介生成中文单文件 HTML 介绍页",
                agent="codex",
                codex_home=codex_home,
            )

            skill_status = response["selected_skill_status"]
            self.assertTrue(skill_status["supported"])
            self.assertEqual([item["id"] for item in skill_status["items"]], ["landing-page-generator"])
            self.assertEqual(skill_status["items"][0]["status"], "missing")
            self.assertFalse(skill_status["items"][0]["installed"])
            self.assertFalse((codex_home / ".codex").exists())

    def test_selected_skill_status_reports_ach_managed_skill(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            codex_home = Path(temp) / "codex-home"
            root.mkdir()
            codex_home.mkdir()
            write_formal_skill(root)

            from ach.adapters.codex import CodexAgentAdapter

            CodexAgentAdapter(codex_home).install(
                root,
                "landing-page-generator",
                confirmed=True,
            )
            response = resolve_task_response(
                root,
                "根据产品简介生成中文单文件 HTML 介绍页",
                agent="codex",
                codex_home=codex_home,
            )

            item = response["selected_skill_status"]["items"][0]
            self.assertEqual(item["status"], "installed")
            self.assertTrue(item["installed"])
            self.assertTrue(item["managed"])

    def test_unknown_agent_uses_read_only_mcp_without_guessing_a_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_skill(root)

            response = resolve_task_response(root, "生成 HTML landing page", agent="unknown-agent")

            self.assertTrue(response["agent_status"]["supported"])
            self.assertEqual(response["agent_status"]["adapter"], "generic_mcp")
            self.assertEqual(response["agent_status"]["status"]["mode"], "read_only")
            self.assertFalse(response["agent_status"]["status"]["writable"])
            self.assertFalse(response["agent_status"]["status"]["profile_registration_checked"])
            self.assertTrue(response["selected_skill_status"]["supported"])
            self.assertEqual(response["selected_skill_status"]["items"], [])

    def test_hermes_profile_alias_is_supported_without_a_new_filesystem_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            hermes_skills_root = Path(temp) / "hermes-skills"
            root.mkdir()
            write_formal_skill(root, compatibility="hermes = true")

            response = resolve_task_response(
                root,
                "生成 HTML landing page",
                agent=" Hermes:Demo-Profile ",
                hermes_skills_root=hermes_skills_root,
            )

            self.assertTrue(response["agent_status"]["supported"])
            self.assertEqual(response["agent"], "hermes:demo-profile")
            self.assertEqual(response["agent_status"]["agent"], "hermes:demo-profile")
            self.assertEqual(response["agent_status"]["adapter"], "hermes")
            self.assertEqual(response["agent_status"]["status"]["profile"], "hermes:demo-profile")
            self.assertFalse(hermes_skills_root.exists())

    def test_hermes_status_uses_configured_root_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            hermes_skills_root = Path(temp) / "hermes-skills"
            root.mkdir()
            write_formal_skill(root, compatibility="hermes = true")

            response = resolve_task_response(
                root,
                "生成 HTML landing page",
                agent="hermes",
                hermes_skills_root=hermes_skills_root,
            )

            self.assertTrue(response["agent_status"]["supported"])
            self.assertEqual(response["agent_status"]["adapter"], "hermes")
            self.assertEqual(
                response["agent_status"]["status"]["skills_root"],
                str(hermes_skills_root),
            )
            self.assertTrue(response["agent_status"]["status"]["ready"])
            self.assertEqual(response["selected_skill_status"]["items"][0]["status"], "missing")
            self.assertFalse(hermes_skills_root.exists())

    def test_agent_agnostic_response_has_no_target_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_skill(root)

            response = resolve_task_response(root, "生成 HTML landing page")

            self.assertIsNone(response["agent"])
            self.assertIsNone(response["agent_status"])
            self.assertIsNone(response["selected_skill_status"])
            json.dumps(response, ensure_ascii=False)

    def test_include_pilot_is_explicit_and_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            root.mkdir()
            write_formal_skill(root, catalog_status="pilot")

            default_response = resolve_task_response(root, "生成 HTML landing page")
            pilot_response = resolve_task_response(
                root,
                "生成 HTML landing page",
                include_pilot=True,
            )

            self.assertFalse(default_response["include_pilot"])
            self.assertEqual(default_response["selected"], [])
            self.assertTrue(pilot_response["include_pilot"])
            self.assertEqual([item["id"] for item in pilot_response["selected"]], ["landing-page-generator"])
            self.assertEqual(pilot_response["selected"][0]["catalog_status"], "pilot")
            self.assertFalse((root / "catalog" / "promotion-log.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
